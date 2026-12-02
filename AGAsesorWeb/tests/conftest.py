import os
import re
import sys
from pathlib import Path

import pyotp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agweb import security, store  # noqa: E402
from agweb.app import create_app  # noqa: E402
from agweb.config import Config  # noqa: E402
from agweb.db import Database  # noqa: E402
from agweb.mailer import SimulatedMailer  # noqa: E402
from agweb.models import Base, User  # noqa: E402
from agweb.worker import Worker  # noqa: E402

PASSWORD = "Contraseña-segura-1"


@pytest.fixture
def config(tmp_path):
    # AGW_TEST_DATABASE_URL=postgresql+psycopg://... ejecuta las pruebas contra PostgreSQL.
    url = os.environ.get("AGW_TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.db"
    return Config(secret_key="x" * 40, data_key=security.Cipher.generate_key(),
                  database_url=url, simulate=True, secure_cookies=False)


@pytest.fixture
def db(config):
    d = Database(config.database_url)
    if not d.is_sqlite:
        Base.metadata.drop_all(d.engine)
    d.create_all()
    yield d
    d.engine.dispose()


@pytest.fixture
def mailer():
    return SimulatedMailer()


@pytest.fixture
def cipher(config):
    return security.Cipher(config.data_key)


@pytest.fixture
def app(config, db, mailer, cipher):
    a = create_app(config, db, mailer, cipher)
    a.config["TESTING"] = True
    return a


@pytest.fixture
def worker(db, mailer, cipher):
    return Worker(db, mailer, cipher, send_per_minute=60, sleep=lambda s: None)


def make_user(db, email, name="Usuario", role="worker", password=PASSWORD, totp=True, mailbox=None, cipher=None):
    """Crea un usuario listo para entrar (contraseña definitiva y 2FA activado)."""
    secret = security.new_totp_secret()
    with db.session() as s:
        u = User(email=email, name=name, role=role, password_hash=security.hash_password(password),
                 must_change_password=False, totp_enabled=totp,
                 totp_secret_enc=cipher.encrypt(secret) if (totp and cipher) else None)
        if mailbox and cipher:
            u.mailbox_password_enc = cipher.encrypt(mailbox)
        s.add(u)
        s.flush()
        store.seed_default_template(s, u.id)
        uid = u.id
    return uid, secret


class Browser:
    """Cliente de pruebas que mantiene la cookie de sesión y el token CSRF."""

    def __init__(self, app):
        self.c = app.test_client()
        self.csrf = None

    def open_login(self):
        html = self.c.get("/acceso").get_data(as_text=True)
        self.csrf = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)

    def post(self, url, json=None, csrf=True):
        headers = {"X-CSRF-Token": self.csrf} if csrf and self.csrf else {}
        return self.c.post(url, json=json if json is not None else {}, headers=headers)

    def put(self, url, json):
        return self.c.put(url, json=json, headers={"X-CSRF-Token": self.csrf})

    def delete(self, url):
        return self.c.delete(url, json={}, headers={"X-CSRF-Token": self.csrf})

    def get(self, url):
        return self.c.get(url)

    def login(self, email, password=PASSWORD, secret=None):
        self.open_login()
        r = self.post("/auth/login", {"email": email, "password": password})
        assert r.status_code == 200, r.get_json()
        self.csrf = r.get_json()["csrf"]
        if r.get_json()["stage"] == "totp":
            r = self.post("/auth/totp", {"code": pyotp.TOTP(secret).now()})
            assert r.get_json()["stage"] == "ok", r.get_json()
        return r


@pytest.fixture
def browser(app):
    return lambda: Browser(app)


@pytest.fixture
def ana(db, cipher, browser):
    """Trabajadora con buzón conectado y sesión iniciada."""
    uid, secret = make_user(db, "ana@agasesor.com", "Ana López", mailbox="buzon-ana", cipher=cipher)
    b = browser()
    b.login("ana@agasesor.com", secret=secret)
    b.uid = uid
    return b


@pytest.fixture
def boss(db, cipher, browser):
    uid, secret = make_user(db, "joaquin@agasesor.com", "Joaquín Moreno", role="admin", mailbox="buzon-jm",
                            cipher=cipher)
    b = browser()
    b.login("joaquin@agasesor.com", secret=secret)
    b.uid = uid
    return b


def send_payload(b, people, template="Cuota mensual", month=11, year=2026, **extra):
    """people: [{name, email, amount|campos}] -> crea clientes si hace falta y arma la petición."""
    tpls = b.get("/api/templates").get_json()["templates"]
    tid = next(t["id"] for t in tpls if t["name"] == template)
    saved = {c["email"]: c["id"] for c in b.get("/api/clients").get_json()["clients"]}
    recipients = []
    for p in people:
        cid = saved.get(p["email"])
        if cid is None:
            r = b.post("/api/clients", {"name": p["name"], "email": p["email"]})
            assert r.status_code == 201, r.get_json()
            cid = r.get_json()["client"]["id"]
        fields = {k: v for k, v in p.items() if k not in ("name", "email", "amount")}
        if "amount" in p:
            fields["importe"] = p["amount"]
        recipients.append({"client_id": cid, "fields": fields})
    return {"month": month, "year": year, "template_id": tid, "recipients": recipients, **extra}


def send(b, people, confirm=True, **kw):
    body = send_payload(b, people, **kw)
    prev = b.post("/api/preview", body).get_json()
    if confirm:
        body["confirm"] = True
    body.setdefault("template_updated_at", prev.get("summary", {}).get("template_updated_at"))
    return b.post("/api/send", body)
