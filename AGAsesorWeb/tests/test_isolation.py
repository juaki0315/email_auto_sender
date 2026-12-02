"""Cada trabajador solo ve y modifica lo suyo; el administrador lo ve todo."""

from conftest import make_user, send


def test_workers_do_not_see_each_other(db, cipher, browser, ana, worker):
    _, secret = make_user(db, "inma@agasesor.com", "Inma", mailbox="buzon-inma", cipher=cipher)
    inma = browser()
    inma.login("inma@agasesor.com", secret=secret)

    cid = ana.post("/api/clients", {"name": "Cliente de Ana", "email": "c@ejemplo.com"}).get_json()["client"]["id"]
    tid = ana.post("/api/templates", {"name": "Privada", "subject": "Hola", "body": "Hola {nombre}"}).get_json()["template"]["id"]
    assert send(ana, [{"name": "Cliente de Ana", "email": "c@ejemplo.com", "amount": "10"}]).status_code == 202
    worker.run_once()

    # Inma no ve nada de Ana...
    assert inma.get("/api/clients").get_json()["clients"] == []
    assert [t["name"] for t in inma.get("/api/templates").get_json()["templates"]] == ["Cuota mensual"]
    assert inma.get("/api/history").get_json()["rows"] == []
    # ...ni puede tocarlo aunque conozca los identificadores.
    assert inma.put(f"/api/clients/{cid}", {"name": "X", "email": "x@ejemplo.com"}).status_code == 409
    assert inma.delete(f"/api/clients/{cid}").status_code == 404
    assert inma.delete(f"/api/templates/{tid}").status_code == 404
    batch_id = ana.get("/api/history").get_json()["rows"][0]["batch_id"]
    assert inma.get(f"/api/batches/{batch_id}").status_code == 404
    uid = ana.get("/api/history").get_json()["rows"][0]["uid"]
    assert inma.post(f"/api/recipients/{uid}/resolve", {"sent": True}).status_code == 409
    # Ni puede usar el cliente o la plantilla de Ana para enviar.
    body = {"month": 11, "year": 2026, "template_id": tid, "recipients": [{"client_id": cid}]}
    r = inma.post("/api/preview", body)
    assert r.status_code == 400 and "plantilla" in r.get_json()["error"]
    inma_tid = inma.get("/api/templates").get_json()["templates"][0]["id"]
    r = inma.post("/api/preview", {**body, "template_id": inma_tid,
                                   "recipients": [{"client_id": cid, "fields": {"importe": "1"}}]}).get_json()
    assert r["valid"] is False and "_" in r["errors"][str(cid)]


def test_same_client_email_in_two_workers(db, cipher, browser, ana):
    _, secret = make_user(db, "inma@agasesor.com", "Inma", cipher=cipher)
    inma = browser()
    inma.login("inma@agasesor.com", secret=secret)
    assert ana.post("/api/clients", {"name": "A", "email": "comun@ejemplo.com"}).status_code == 201
    assert inma.post("/api/clients", {"name": "B", "email": "comun@ejemplo.com"}).status_code == 201
    assert ana.post("/api/clients", {"name": "A2", "email": "COMUN@ejemplo.com"}).status_code == 409


def test_worker_cannot_use_admin_api(ana):
    for url in ("/api/admin/users", "/api/admin/history", "/api/admin/clients", "/api/admin/audit"):
        assert ana.get(url).status_code == 403
    assert ana.post("/api/admin/users", {"name": "X", "email": "x@agasesor.com"}).status_code == 403


def test_admin_sees_everything(ana, boss, worker):
    ana.post("/api/clients", {"name": "Cliente de Ana", "email": "c@ejemplo.com"})
    send(ana, [{"name": "Cliente de Ana", "email": "c@ejemplo.com", "amount": "10"}])
    worker.run_once()
    hist = boss.get("/api/admin/history").get_json()["rows"]
    assert hist[0]["owner_name"] == "Ana López" and hist[0]["sender"] == "ana@agasesor.com"
    assert boss.get(f"/api/admin/history?user_id={ana.uid}").get_json()["rows"] == hist
    assert boss.get(f"/api/admin/history?user_id={boss.uid}").get_json()["rows"] == []
    clients = boss.get("/api/admin/clients").get_json()["clients"]
    assert clients[0]["owner_name"] == "Ana López"
    names = {t["owner_name"] for t in boss.get("/api/admin/templates").get_json()["templates"]}
    assert names == {"Ana López", "Joaquín Moreno"}
    # Su propio historial (pestaña Historial) sigue siendo solo suyo.
    assert boss.get("/api/history").get_json()["rows"] == []
    # Puede seguir el progreso de cualquier tanda.
    assert boss.get(f"/api/batches/{hist[0]['batch_id']}").status_code == 200
