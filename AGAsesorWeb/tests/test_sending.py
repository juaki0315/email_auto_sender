from datetime import timedelta

from agweb.models import Batch, Recipient, User, now
from conftest import send

ANA_C = {"name": "Cliente Uno", "email": "uno@ejemplo.com", "amount": "45,50"}
BEN_C = {"name": "Cliente Dos", "email": "dos@ejemplo.com", "amount": "1.234,5"}


def statuses(b, batch_id):
    return [r["status"] for r in b.get(f"/api/batches/{batch_id}").get_json()["recipients"]]


def test_send_from_own_mailbox(ana, worker, mailer):
    r = send(ana, [ANA_C, BEN_C])
    assert r.status_code == 202
    bid = r.get_json()["batch_id"]
    # En cola hasta que el proceso de envío la toma.
    assert ana.get(f"/api/batches/{bid}").get_json()["finished"] is False
    assert ana.get("/api/status").get_json()["active_batch"] == bid
    assert worker.run_once() is True
    b = ana.get(f"/api/batches/{bid}").get_json()
    assert b["finished"] and b["status"] == "completed" and statuses(ana, bid) == ["accepted", "accepted"]
    (frm1, to1, subj1, body1), (_, to2, _, body2) = mailer.sent
    assert frm1 == "ana@agasesor.com" and to1 == "uno@ejemplo.com"
    assert subj1 == "Cuota correspondiente a noviembre de 2026"
    assert "45,50 €" in body1 and "1.234,50 €" in body2 and "Cliente Dos" not in body1
    assert body1.rstrip().endswith("AG Asesores")
    assert mailer.copies == ["uno@ejemplo.com", "dos@ejemplo.com"]
    assert worker.run_once() is False


def test_needs_connected_mailbox(db, browser, cipher):
    from conftest import make_user
    _, secret = make_user(db, "inma@agasesor.com", "Inma", cipher=cipher)  # sin buzón
    b = browser()
    b.login("inma@agasesor.com", secret=secret)
    assert b.get("/api/status").get_json()["mailbox"]["state"] == "missing"
    r = send(b, [ANA_C])
    assert r.status_code == 409 and "Mi cuenta" in r.get_json()["error"]
    assert b.post("/api/account/mailbox", {"password": "incorrecta"}).status_code == 400
    r = b.post("/api/account/mailbox", {"password": "la-buena"})
    assert r.status_code == 200 and r.get_json()["mailbox"]["state"] == "ok"
    assert send(b, [ANA_C]).status_code == 202


def test_mailbox_password_is_encrypted(db, ana):
    ana.post("/api/account/mailbox", {"password": "secreto-del-buzon"})
    with db.session() as s:
        stored = s.get(User, ana.uid).mailbox_password_enc
    assert "secreto-del-buzon" not in stored
    assert "secreto" not in str(ana.get("/api/status").get_json())


def test_results_error_and_uncertain(ana, worker):
    people = [{"name": "E", "email": "e+error@ejemplo.com", "amount": "1"},
              {"name": "I", "email": "i+incierto@ejemplo.com", "amount": "1"}, ANA_C]
    bid = send(ana, people).get_json()["batch_id"]
    worker.run_once()
    assert statuses(ana, bid) == ["error", "uncertain", "accepted"]
    assert ana.get(f"/api/batches/{bid}").get_json()["status"] == "completed_with_errors"
    assert ana.get("/api/status").get_json()["uncertain"] == 1
    # Error confirmado: se puede reenviar. Incierto: bloqueado hasta revisarlo.
    assert send(ana, [people[0]]).status_code == 202
    worker.run_once()
    assert send(ana, [people[1]], resend_ack=["i+incierto@ejemplo.com"]).status_code == 409
    uid = ana.get("/api/history?status=uncertain").get_json()["rows"][0]["uid"]
    assert ana.post(f"/api/recipients/{uid}/resolve", {"sent": False}).status_code == 200
    assert ana.post(f"/api/recipients/{uid}/resolve", {"sent": True}).status_code == 409


def test_duplicates_and_explicit_resend(ana, worker, mailer):
    send(ana, [ANA_C])
    worker.run_once()
    r = send(ana, [ANA_C])
    assert r.status_code == 409 and r.get_json()["conflicts"][0]["resendable"] is True
    assert send(ana, [ANA_C], month=12).status_code == 202  # otro periodo
    worker.run_once()
    assert send(ana, [ANA_C], resend_ack=["uno@ejemplo.com"]).status_code == 202
    worker.run_once()
    assert len(mailer.sent) == 3


def test_one_batch_at_a_time(ana, worker):
    assert send(ana, [ANA_C]).status_code == 202
    r = send(ana, [BEN_C])
    assert r.status_code == 409 and "enviándose" in r.get_json()["error"]
    worker.run_once()
    assert send(ana, [BEN_C]).status_code == 202


def test_wrong_mailbox_password_stops_and_flags(db, ana, worker, cipher):
    with db.session() as s:
        s.get(User, ana.uid).mailbox_password_enc = cipher.encrypt("incorrecta")
    bid = send(ana, [ANA_C, BEN_C]).get_json()["batch_id"]
    worker.run_once()
    b = ana.get(f"/api/batches/{bid}").get_json()
    assert statuses(ana, bid) == ["error", "error"] and "contraseña" in b["recipients"][0]["error"]
    st = ana.get("/api/status").get_json()["mailbox"]
    assert st["state"] == "error"
    # Bloqueado hasta que actualice la contraseña; los errores se pueden reenviar.
    assert send(ana, [ANA_C]).status_code == 409
    assert ana.post("/api/account/mailbox", {"password": "la-buena"}).status_code == 200
    assert send(ana, [ANA_C]).status_code == 202


def test_server_down_midway_pauses_and_resumes(db, ana, worker, mailer):
    people = [ANA_C, {"name": "C", "email": "c+caido@ejemplo.com", "amount": "1"}, BEN_C]
    bid = send(ana, people).get_json()["batch_id"]
    worker.run_once()
    b = ana.get(f"/api/batches/{bid}").get_json()
    assert statuses(ana, bid) == ["accepted", "pending", "pending"] and "pausa" in b["note"]
    assert worker.run_once() is False  # espera antes de reintentar
    with db.session() as s:
        s.get(Batch, bid).not_before = now() - timedelta(seconds=1)
        # El servidor vuelve: el destinatario ya no provoca la caída.
        r = s.query(Recipient).filter_by(email="c+caido@ejemplo.com").one()
        r.email = "c@ejemplo.com"
    assert worker.run_once() is True
    assert statuses(ana, bid) == ["accepted", "accepted", "accepted"]
    assert len(mailer.sent) == 3


def test_rate_limit_pause(db, ana, worker, mailer):
    bid = send(ana, [{"name": "W", "email": "w+espera@ejemplo.com", "amount": "1"}, ANA_C]).get_json()["batch_id"]
    worker.run_once()
    assert statuses(ana, bid) == ["pending", "pending"]
    with db.session() as s:
        s.get(Batch, bid).not_before = now() - timedelta(seconds=1)
    worker.run_once()
    assert statuses(ana, bid) == ["accepted", "accepted"]


def test_crash_recovery(db, ana, worker, mailer):
    bid = send(ana, [ANA_C, BEN_C, {"name": "T", "email": "tres@ejemplo.com", "amount": "3"}]).get_json()["batch_id"]
    # Simula que el proceso murió con el primero «enviándose».
    assert worker.claim() == bid
    with db.session() as s:
        first = s.query(Recipient).filter_by(batch_id=bid, position=0).one()
        first.status = "sending"
        s.get(Batch, bid).heartbeat_at = now() - timedelta(minutes=10)
    assert worker.run_once() is True
    assert statuses(ana, bid) == ["uncertain", "accepted", "accepted"]
    assert [m[1] for m in mailer.sent] == ["dos@ejemplo.com", "tres@ejemplo.com"]


def test_template_snapshot_and_edit_after_review(ana, worker, mailer):
    tid = ana.post("/api/templates", {"name": "Aviso", "subject": "Aviso {doc}", "body": "Falta {doc}."}).get_json()["template"]["id"]
    body = {"month": 11, "year": 2026, "template_id": tid,
            "recipients": [{"client_id": ana.post("/api/clients", {"name": "X", "email": "x@ejemplo.com"}).get_json()["client"]["id"],
                            "fields": {"doc": "el 303"}}]}
    reviewed = ana.post("/api/preview", body).get_json()["summary"]["template_updated_at"]
    ana.put(f"/api/templates/{tid}", {"name": "Aviso", "subject": "Otro {doc}", "body": "Otro {doc}."})
    r = ana.post("/api/send", {**body, "confirm": True, "template_updated_at": reviewed})
    assert r.status_code == 409 and "modificado" in r.get_json()["error"]
    fresh = ana.post("/api/preview", body).get_json()["summary"]["template_updated_at"]
    assert ana.post("/api/send", {**body, "confirm": True, "template_updated_at": fresh}).status_code == 202
    # Editar la plantilla con la tanda en cola no cambia lo que se envía.
    ana.put(f"/api/templates/{tid}", {"name": "Aviso", "subject": "Tercero {doc}", "body": "Tercero."})
    worker.run_once()
    assert mailer.sent[0][2] == "Otro el 303"


def test_inactive_user_batch_not_sent(db, ana, boss, worker, mailer):
    send(ana, [ANA_C])
    boss.put(f"/api/admin/users/{ana.uid}", {"name": "Ana López", "role": "worker", "active": False})
    worker.run_once()
    rows = boss.get("/api/admin/history").get_json()["rows"]
    assert rows[0]["status"] == "error" and mailer.sent == []
