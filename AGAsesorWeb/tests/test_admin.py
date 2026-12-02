from agweb.models import User
from conftest import make_user


def test_create_user_with_temporary_password(boss, browser):
    r = boss.post("/api/admin/users", {"name": "Inma Ruiz", "email": "Inma@agasesor.com", "role": "worker"})
    assert r.status_code == 201
    data = r.get_json()
    temp = data["temporary_password"]
    assert data["user"]["email"] == "inma@agasesor.com" and data["user"]["must_change_password"]
    b = browser()
    b.open_login()
    r = b.post("/auth/login", {"email": "inma@agasesor.com", "password": temp})
    assert r.get_json()["stage"] == "change_password"
    # Empieza con la plantilla de cuotas.
    assert boss.get(f"/api/admin/templates?user_id={data['user']['id']}").get_json()["templates"][0]["name"] == "Cuota mensual"


def test_user_validation(boss):
    assert boss.post("/api/admin/users", {"name": "X", "email": "x@gmail.com"}).status_code == 400
    assert boss.post("/api/admin/users", {"name": "", "email": "x@agasesor.com"}).status_code == 400
    assert boss.post("/api/admin/users", {"name": "X", "email": "x@agasesor.com", "role": "jefe"}).status_code == 400
    assert boss.post("/api/admin/users", {"name": "Otra", "email": "joaquin@agasesor.com"}).status_code == 409


def test_deactivate_user(db, boss, ana):
    r = boss.put(f"/api/admin/users/{ana.uid}", {"name": "Ana López", "role": "worker", "active": False})
    assert r.status_code == 200 and r.get_json()["user"]["active"] is False
    assert ana.get("/api/clients").status_code == 401  # sesión cerrada
    with db.session() as s:
        assert s.get(User, ana.uid).mailbox_password_enc is None  # contraseña del buzón borrada
    b = ana
    b.open_login()
    assert b.post("/auth/login", {"email": "ana@agasesor.com", "password": "Contraseña-segura-1"}).status_code == 401


def test_last_admin_is_protected(boss):
    r = boss.put(f"/api/admin/users/{boss.uid}", {"name": "Joaquín", "role": "worker", "active": True})
    assert r.status_code == 409
    r = boss.put(f"/api/admin/users/{boss.uid}", {"name": "Joaquín", "role": "admin", "active": False})
    assert r.status_code == 409


def test_reset_2fa(db, boss, cipher, browser):
    uid, _ = make_user(db, "inma@agasesor.com", "Inma", cipher=cipher)
    assert boss.post(f"/api/admin/users/{uid}/reset-2fa").status_code == 200
    b = browser()
    b.open_login()
    r = b.post("/auth/login", {"email": "inma@agasesor.com", "password": "Contraseña-segura-1"})
    assert r.get_json()["stage"] == "setup_totp"


def test_audit_log(boss, ana):
    entries = boss.get("/api/admin/audit").get_json()["entries"]
    actions = {e["action"] for e in entries}
    assert {"login"} <= actions
    assert all("Contraseña" not in (e["detail"] or "") for e in entries)


def test_user_list(boss, ana):
    users = boss.get("/api/admin/users").get_json()["users"]
    assert [u["email"] for u in users] == ["ana@agasesor.com", "joaquin@agasesor.com"]
    assert users[0]["mailbox"] == "ok" and users[0]["totp_enabled"] is True
