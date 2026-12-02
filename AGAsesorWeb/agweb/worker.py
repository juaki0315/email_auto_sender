"""Proceso de envío en segundo plano.

Toma las tandas en cola y envía sus correos uno a uno, a ritmo prudente, desde
el buzón del trabajador. Es independiente de la web: si el navegador se cierra,
la tanda sigue. Si el proceso se reinicia a mitad de una tanda:
  - el destinatario que estaba «enviándose» pasa a «No confirmado» (pudo salir);
  - los pendientes siguen en cola y se envían al volver.

Uso:  python -m agweb.worker
"""

import json
import logging
import time
from datetime import timedelta

from sqlalchemy import select, update

from . import core
from .mailer import MailboxError, SendFailed, TemporaryFailure
from .models import Batch, Recipient, User, now

log = logging.getLogger("agweb.worker")

STALE_AFTER = timedelta(minutes=3)   # sin latido: el proceso que la enviaba murió
RETRY_DELAY = timedelta(minutes=10)  # espera tras un fallo temporal
MAX_ATTEMPTS = 6


class Worker:
    def __init__(self, db, mailer, cipher, send_per_minute=20, sleep=time.sleep, clock=now):
        self.db, self.mailer, self.cipher = db, mailer, cipher
        self.interval = 60.0 / max(1, send_per_minute)
        self.sleep, self.clock = sleep, clock

    # --- Ciclo -------------------------------------------------------------------

    def run_forever(self, poll=3.0):
        log.info("Proceso de envío iniciado (%s)", self.mailer.name)
        while True:
            try:
                if not self.run_once():
                    time.sleep(poll)
            except Exception:
                log.exception("Fallo en el ciclo de envío")
                time.sleep(poll * 5)

    def run_once(self):
        """Recupera tandas abandonadas y procesa una tanda. Devuelve True si había trabajo."""
        self.recover_stale()
        batch_id = self.claim()
        if batch_id is None:
            return False
        self.process(batch_id)
        return True

    def recover_stale(self):
        limit = self.clock() - STALE_AFTER
        with self.db.session() as s:
            stale = s.scalars(select(Batch.id).where(Batch.status == "in_progress",
                                                     (Batch.heartbeat_at.is_(None)) | (Batch.heartbeat_at < limit))).all()
            for bid in stale:
                s.execute(update(Recipient).where(Recipient.batch_id == bid, Recipient.status == "sending")
                          .values(status="uncertain", updated_at=self.clock(),
                                  error="El envío se interrumpió mientras salía este mensaje. "
                                        "Compruebe «Enviados» antes de volver a enviarlo."))
                s.execute(update(Batch).where(Batch.id == bid, Batch.status == "in_progress")
                          .values(status="queued", heartbeat_at=None))
                log.warning("Tanda %s recuperada tras una interrupción", bid)

    def claim(self):
        with self.db.session() as s:
            t = self.clock()
            candidates = s.scalars(select(Batch.id).where(Batch.status == "queued",
                                                          (Batch.not_before.is_(None)) | (Batch.not_before <= t))
                                   .order_by(Batch.id).limit(5)).all()
            for bid in candidates:
                n = s.execute(update(Batch).where(Batch.id == bid, Batch.status == "queued")
                              .values(status="in_progress", heartbeat_at=t)).rowcount
                if n == 1:
                    return bid
        return None

    # --- Una tanda -------------------------------------------------------------------

    def process(self, batch_id):
        with self.db.session() as s:
            b = s.get(Batch, batch_id)
            user = s.get(User, b.owner_id)
            sender_name, address = b.sender_name, b.sender
            password_enc, sent_folder = user.mailbox_password_enc, user.sent_folder
            problem = None
            if not user.active:
                problem = "No enviado: el usuario está desactivado."
            elif user.email.lower() != address.lower():
                problem = "No enviado: la dirección del usuario ha cambiado desde que se creó la tanda."
            elif not password_enc:
                problem = "No enviado: falta conectar el buzón de correo en «Mi cuenta»."
        if problem:
            self._abort(batch_id, problem)
            return
        try:
            password = self.cipher.decrypt(password_enc)
        except ValueError as e:
            self._abort(batch_id, f"No enviado: {e}")
            return

        try:
            with self.mailer.session(address, password, sent_folder) as session:
                outcome = self._send_all(batch_id, session, sender_name)
        except MailboxError as e:
            if e.auth:
                self._mark_mailbox_error(address, e.message)
                self._abort(batch_id, f"No enviado: {e.message}")
            else:
                self._retry_later(batch_id, e.message)
            return
        if outcome == "retry":
            return
        self._finish(batch_id)

    def _send_all(self, batch_id, session, sender_name):
        first = True
        while True:
            with self.db.session() as s:
                r = s.scalar(select(Recipient).where(Recipient.batch_id == batch_id, Recipient.status == "pending")
                             .order_by(Recipient.position).limit(1))
                if r is None:
                    return "done"
                b = s.get(Batch, batch_id)
                period = core.Period.from_key(r.period)
                values = {**json.loads(r.fields or "{}"), "nombre": r.name, "periodo": period.label}
                subject, body = core.render_template(b.subject_tpl, b.body_tpl, values)
                rid, to = r.id, r.email
            if not first:
                self.sleep(self.interval)
            first = False
            # Se registra «enviándose» ANTES de hablar con el servidor.
            with self.db.session() as s:
                n = s.execute(update(Recipient).where(Recipient.id == rid, Recipient.status == "pending")
                              .values(status="sending", attempted_at=self.clock(), updated_at=self.clock())).rowcount
                s.execute(update(Batch).where(Batch.id == batch_id).values(heartbeat_at=self.clock()))
            if n != 1:
                continue
            try:
                result = session.send(sender_name, to, subject, body)
            except SendFailed as e:
                self._result(rid, "uncertain" if e.uncertain else "error", e.message)
                continue
            except TemporaryFailure as e:
                self._result(rid, "pending", None)
                self._retry_later(batch_id, f"El servidor de correo pidió esperar ({e}).")
                return "retry"
            except MailboxError as e:
                # No llegó a entregarse: vuelve a pendiente y se reintenta más tarde.
                self._result(rid, "pending", None)
                raise e
            except Exception:
                log.exception("Error inesperado enviando (destinatario %s)", rid)
                self._result(rid, "uncertain", "Error inesperado durante el envío. Compruebe «Enviados».")
                continue
            self._result(rid, "accepted", result.get("note"), message_id=result.get("message_id"))

    # --- Estados ------------------------------------------------------------------------

    def _result(self, rid, status, error, message_id=None):
        values = {"status": status, "error": error, "updated_at": self.clock()}
        if message_id:
            values["message_id"] = message_id
        with self.db.session() as s:
            s.execute(update(Recipient).where(Recipient.id == rid, Recipient.status == "sending").values(**values))

    def _abort(self, batch_id, reason):
        with self.db.session() as s:
            s.execute(update(Recipient).where(Recipient.batch_id == batch_id, Recipient.status == "pending")
                      .values(status="error", error=reason, updated_at=self.clock()))
        self._finish(batch_id)

    def _retry_later(self, batch_id, reason):
        with self.db.session() as s:
            b = s.get(Batch, batch_id)
            b.attempts += 1
            if b.attempts >= MAX_ATTEMPTS:
                give_up = True
            else:
                give_up = False
                b.status, b.heartbeat_at = "queued", None
                b.not_before = self.clock() + RETRY_DELAY
                b.note = f"En pausa: {reason} Se reintentará automáticamente."
        if give_up:
            self._abort(batch_id, f"No enviado tras varios intentos: {reason}")
        log.info("Tanda %s en pausa: %s", batch_id, reason)

    def _finish(self, batch_id):
        with self.db.session() as s:
            pending = s.scalar(select(Recipient.id).where(Recipient.batch_id == batch_id,
                                                          Recipient.status.in_(("pending", "sending"))).limit(1))
            if pending is not None:
                return
            bad = s.scalar(select(Recipient.id).where(Recipient.batch_id == batch_id,
                                                      Recipient.status != "accepted").limit(1))
            s.execute(update(Batch).where(Batch.id == batch_id)
                      .values(status="completed_with_errors" if bad is not None else "completed",
                              finished_at=self.clock(), heartbeat_at=None, note=None))
        log.info("Tanda %s finalizada", batch_id)

    def _mark_mailbox_error(self, address, message):
        with self.db.session() as s:
            s.execute(update(User).where(User.email == address).values(mailbox_error=message))


def main():
    from .app import build_services
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config, db, mailer, cipher = build_services()
    Worker(db, mailer, cipher, config.send_per_minute).run_forever()


if __name__ == "__main__":
    main()
