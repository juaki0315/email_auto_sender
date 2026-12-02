import pyotp

from agweb import security
from agweb.models import AuditEntry, User
from conftest import PASSWORD, make_user


def test_pages_require_login(browser):
    b = browser()
    r = b.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/acceso")
    assert b.get("/api/clients").status_code == 401


def test_full_first_login_flow(db, browser, cipher):
    """Alta con contraseña provisional -> cambio obligatorio -> alta de 2FA -> dentro."""
    with db.session() as s:
        s.add(User(email="inma@agasesor.com", name="Inma", password_hash=security.hash_password("Prov-1234-xyz"),
                   must_change_password=True))
    b = browser()
    b.open_login()
    r = b.post("/auth/login", {"email": "INMA@agasesor.com", "password": "Prov-1234-xyz"})
    assert r.get_json()["stage"] == "change_password"
    b.csrf = r.get_json()["csrf"]
    # Todavía no puede usar la aplicación.
    assert b.get("/api/clients").status_code == 401
    assert b.post("/auth/change-password", {"new_password": "corta"}).status_code == 400
    assert b.post("/auth/change-password", {"new_password": "Prov-1234-xyz"}).status_code == 400
    r = b.post("/auth/change-password", {"new_password": "Nueva-clave-segura"})
    assert r.get_json()["stage"] == "setup_totp"
    setup = b.get("/auth/totp/setup").get_json()
    assert setup["qr"].startswith("data:image/svg+xml")
    assert b.post("/auth/totp/confirm", {"code": "000000"}).status_code == 400
    r = b.post("/auth/totp/confirm", {"code": pyotp.TOTP(setup["secret"]).now()})
    assert r.get_json()["stage"] == "ok"
    assert b.get("/api/clients").status_code == 200
    assert b.get("/").status_code == 200


def test_wrong_password_and_lockout(db, browser, cipher):
    make_user(db, "cristobal@agasesor.com", cipher=cipher)
    b = browser()
    b.open_login()
    for _ in range(5):
        r = b.post("/auth/login", {"email": "cristobal@agasesor.com", "password": "mala"})
        assert r.status_code == 401
        assert r.get_json()["error"] == "Correo o contraseña incorrectos."
    # Bloqueado aunque ahora acierte.
    r = b.post("/auth/login", {"email": "cristobal@agasesor.com", "password": PASSWORD})
    assert r.status_code == 429
    # Un correo inexistente responde igual que una contraseña mala.
    r = b.post("/auth/login", {"email": "nadie@agasesor.com", "password": "mala"})
    assert r.status_code == 401 and r.get_json()["error"] == "Correo o contraseña incorrectos."
    with db.session() as s:
        assert s.query(AuditEntry).filter_by(action="login_fallido").count() == 5


def test_totp_required(db, browser, cipher):
    _, secret = make_user(db, "inma@agasesor.com", cipher=cipher)
    b = browser()
    b.open_login()
    r = b.post("/auth/login", {"email": "inma@agasesor.com", "password": PASSWORD})
    assert r.get_json()["stage"] == "totp"
    b.csrf = r.get_json()["csrf"]
    assert b.get("/api/clients").status_code == 401
    assert b.post("/auth/totp", {"code": "123456"}).status_code == 401
    assert b.post("/auth/totp", {"code": pyotp.TOTP(secret).now()}).get_json()["stage"] == "ok"
    assert b.get("/api/clients").status_code == 200


def test_csrf_and_origin(ana):
    assert ana.post("/api/clients", {"name": "X", "email": "x@ejemplo.com"}, csrf=False).status_code == 403
    r = ana.c.post("/api/clients", json={"name": "X", "email": "x@ejemplo.com"},
                   headers={"X-CSRF-Token": ana.csrf, "Origin": "https://malicioso.example"})
    assert r.status_code == 403
    r = ana.c.post("/api/clients", data={"name": "X"}, headers={"X-CSRF-Token": ana.csrf})
    assert r.status_code == 415


def test_logout_and_session_invalidation(db, ana, boss):
    assert ana.get("/api/clients").status_code == 200
    # El administrador restablece su contraseña: la sesión abierta de Ana se cierra.
    assert boss.post(f"/api/admin/users/{ana.uid}/reset-password").status_code == 200
    assert ana.get("/api/clients").status_code == 401
    boss.post("/auth/logout")
    assert boss.get("/api/clients").status_code == 401


def test_security_headers(browser):
    r = browser().get("/acceso")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    cookie = r.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_change_own_password(ana):
    r = ana.post("/api/account/password", {"current_password": "mala", "new_password": "Otra-clave-larga"})
    assert r.status_code == 400
    r = ana.post("/api/account/password", {"current_password": PASSWORD, "new_password": "Otra-clave-larga"})
    assert r.status_code == 200
    assert ana.get("/api/clients").status_code == 200  # esta sesión sigue abierta


def test_password_rules():
    import pytest
    from agweb.core import ValidationError
    for bad in ["corta", "aaaaaaaaaaaa", " con-espacio-inicial", "inma-clave-123"]:
        with pytest.raises(ValidationError):
            security.check_new_password(bad, "inma@agasesor.com")
    security.check_new_password("Buena-clave-2026", "inma@agasesor.com")


def test_totp_code_cannot_be_reused(db, browser, cipher):
    _, secret = make_user(db, "inma@agasesor.com", cipher=cipher)
    code = pyotp.TOTP(secret).now()
    first = browser()
    first.open_login()
    first.csrf = first.post("/auth/login", {"email": "inma@agasesor.com", "password": PASSWORD}).get_json()["csrf"]
    assert first.post("/auth/totp", {"code": code}).get_json()["stage"] == "ok"
    # Alguien que vea el mismo código no puede usarlo otra vez.
    second = browser()
    second.open_login()
    second.csrf = second.post("/auth/login", {"email": "inma@agasesor.com", "password": PASSWORD}).get_json()["csrf"]
    assert second.post("/auth/totp", {"code": code}).status_code == 401
