"""Envío de correo por SMTP (Dinahosting) y copia en «Enviados» por IMAP.

Cada mensaje sale desde el buzón del trabajador, autenticado con su propia
contraseña. Se distinguen tres resultados:
  - aceptado: el servidor aceptó el mensaje;
  - error confirmado (SendFailed, uncertain=False): seguro que no salió;
  - incierto (SendFailed, uncertain=True): pudo salir; hay que revisarlo.
Los problemas del buzón en sí (contraseña incorrecta, servidor caído) lanzan
MailboxError y detienen la tanda sin marcar como enviado nada.
"""

import imaplib
import logging
import re
import smtplib
import socket
import ssl
import time
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

log = logging.getLogger(__name__)

TIMEOUT = 30
SENT_FOLDER_CANDIDATES = ("Sent", "INBOX.Sent", "Enviados", "INBOX.Enviados", "Sent Items",
                          "INBOX.Sent Items", "Elementos enviados", "INBOX.Elementos enviados")


class MailboxError(Exception):
    """No se puede usar el buzón (credenciales, conexión). Mensaje apto para el usuario.

    auth=True cuando el servidor rechazó usuario o contraseña.
    """

    def __init__(self, message, auth=False):
        super().__init__(message)
        self.message = message
        self.auth = auth


class TemporaryFailure(Exception):
    """El servidor pide esperar (límite de envío, saturación). Se reintenta más tarde."""


class SendFailed(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.message = message
        self.uncertain = uncertain


def build_message(sender, sender_name, to, subject, body):
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@", 1)[1])
    msg.set_content(body, charset="utf-8")
    return msg


class SmtpMailer:
    name = "smtp"
    is_simulation = False

    def __init__(self, smtp_host, smtp_port, imap_host, imap_port):
        self.smtp_host, self.smtp_port = smtp_host, smtp_port
        self.imap_host, self.imap_port = imap_host, imap_port

    # --- Comprobación del buzón ------------------------------------------------

    def verify(self, address, password):
        """Prueba SMTP e IMAP. Devuelve la carpeta de enviados detectada (o None)."""
        with self._smtp(address, password):
            pass
        try:
            with self._imap(address, password) as imap:
                return detect_sent_folder(imap)
        except MailboxError as e:
            if e.auth:
                raise
            log.warning("IMAP no disponible al verificar el buzón: %s", e)
            return None

    # --- Envío -----------------------------------------------------------------

    @contextmanager
    def session(self, address, password, sent_folder=None):
        with self._smtp(address, password) as smtp:
            yield _SmtpSession(self, smtp, address, password, sent_folder)

    @contextmanager
    def _smtp(self, address, password):
        ctx = ssl.create_default_context()
        try:
            if self.smtp_port == 465:
                smtp = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=TIMEOUT, context=ctx)
            else:
                smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=TIMEOUT)
                smtp.starttls(context=ctx)
            smtp.login(address, password)
        except smtplib.SMTPAuthenticationError:
            raise MailboxError("El servidor de correo no acepta la contraseña del buzón. "
                               "Actualícela en «Mi cuenta».", auth=True)
        except (OSError, smtplib.SMTPException) as e:
            log.warning("Fallo al conectar por SMTP: %s", type(e).__name__)
            raise MailboxError("No se pudo conectar con el servidor de correo. Inténtelo más tarde.")
        try:
            yield smtp
        finally:
            try:
                smtp.quit()
            except (OSError, smtplib.SMTPException):
                pass

    @contextmanager
    def _imap(self, address, password):
        try:
            imap = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=TIMEOUT,
                                     ssl_context=ssl.create_default_context())
        except OSError:
            raise MailboxError("No se pudo conectar con el servidor IMAP.")
        try:
            imap.login(address, password)
        except imaplib.IMAP4.error:
            raise MailboxError("El servidor de correo no acepta la contraseña del buzón.", auth=True)
        try:
            yield imap
        finally:
            try:
                imap.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def save_copy(self, address, password, folder, msg):
        """Guarda una copia en «Enviados». Un fallo aquí no cambia el resultado del envío."""
        with self._imap(address, password) as imap:
            folder = folder or detect_sent_folder(imap)
            if not folder:
                raise MailboxError("No se encontró la carpeta de enviados.")
            typ, _ = imap.append(_quote(folder), r"(\Seen)", imaplib.Time2Internaldate(time.time()),
                                 msg.as_bytes())
            if typ != "OK":
                raise MailboxError("El servidor no guardó la copia en enviados.")
            return folder


class _SmtpSession:
    def __init__(self, mailer, smtp, address, password, sent_folder):
        self.mailer, self.smtp = mailer, smtp
        self.address, self.password = address, password
        self.sent_folder = sent_folder

    def send(self, sender_name, to, subject, body):
        msg = build_message(self.address, sender_name, to, subject, body)
        try:
            refused = self.smtp.send_message(msg, from_addr=self.address, to_addrs=[to])
        except smtplib.SMTPRecipientsRefused as e:
            code = _first_code(e.recipients)
            if 400 <= code < 500:
                raise TemporaryFailure(f"Destinatario rechazado temporalmente ({code}).")
            raise SendFailed("El servidor rechazó la dirección del destinatario.")
        except smtplib.SMTPSenderRefused as e:
            if 400 <= e.smtp_code < 500:
                raise TemporaryFailure(f"Remitente rechazado temporalmente ({e.smtp_code}).")
            raise SendFailed("El servidor no permite enviar desde esta dirección.")
        except smtplib.SMTPDataError as e:
            if 400 <= e.smtp_code < 500:
                raise TemporaryFailure(f"El servidor pidió esperar ({e.smtp_code}).")
            raise SendFailed(f"El servidor rechazó el mensaje ({e.smtp_code}).")
        except (smtplib.SMTPServerDisconnected, socket.timeout, TimeoutError, OSError):
            # La conexión cayó durante la entrega: pudo llegar a salir.
            raise SendFailed("Se perdió la conexión durante el envío. Compruebe «Enviados» antes de reenviar.",
                             uncertain=True)
        except smtplib.SMTPException as e:
            raise SendFailed(f"Error del servidor de correo: {type(e).__name__}.", uncertain=True)
        if refused:
            raise SendFailed("El servidor rechazó la dirección del destinatario.")
        copy_note = None
        try:
            self.sent_folder = self.mailer.save_copy(self.address, self.password, self.sent_folder, msg)
        except MailboxError as e:
            log.warning("No se guardó la copia en enviados: %s", e.message)
            copy_note = "Enviado, pero no se pudo guardar la copia en «Enviados»."
        return {"message_id": msg["Message-ID"], "note": copy_note}


def _first_code(recipients):
    for value in (recipients or {}).values():
        if isinstance(value, tuple) and value:
            return int(value[0])
    return 550


def _quote(folder):
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_RE = re.compile(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)')


def detect_sent_folder(imap):
    typ, data = imap.list()
    if typ != "OK":
        return None
    names = []
    for raw in data or []:
        if not raw:
            continue
        line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        m = _LIST_RE.match(line)
        if not m:
            continue
        name = m.group("name").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if "\\sent" in m.group("flags").lower():
            return name
        names.append(name)
    lower = {n.lower(): n for n in names}
    for candidate in SENT_FOLDER_CANDIDATES:
        if candidate.lower() in lower:
            return lower[candidate.lower()]
    return None


# --- Modo simulado ------------------------------------------------------------------

class SimulatedMailer:
    """No envía nada. La parte local de la dirección del destinatario decide el resultado:
      ...+error@...    -> error confirmado
      ...+incierto@... -> resultado incierto
      ...+caido@...    -> el buzón deja de estar disponible a mitad de tanda
      ...+espera@...   -> el servidor pide esperar (límite de envío)
    La contraseña de buzón «incorrecta» simula credenciales rechazadas.
    """
    name = "simulado"
    is_simulation = True

    def __init__(self):
        self.sent = []  # [(remitente, para, asunto, cuerpo)]
        self.copies = []

    def verify(self, address, password):
        if password == "incorrecta":
            raise MailboxError("El servidor de correo no acepta la contraseña del buzón.", auth=True)
        return "Sent"

    @contextmanager
    def session(self, address, password, sent_folder=None):
        if password == "incorrecta":
            raise MailboxError("El servidor de correo no acepta la contraseña del buzón. "
                               "Actualícela en «Mi cuenta».", auth=True)
        yield _SimSession(self, address)


class _SimSession:
    def __init__(self, mailer, address):
        self.mailer, self.address = mailer, address

    def send(self, sender_name, to, subject, body):
        local = to.split("@", 1)[0].lower()
        if local.endswith("+error"):
            raise SendFailed("Error simulado: el servidor rechazó el destinatario.")
        if local.endswith("+caido"):
            raise MailboxError("Servidor simulado no disponible.")
        if local.endswith("+espera") and not getattr(self.mailer, "_waited", False):
            self.mailer._waited = True
            raise TemporaryFailure("Límite simulado.")
        self.mailer.sent.append((self.address, to, subject, body))
        self.mailer.copies.append(to)
        if local.endswith("+incierto"):
            raise SendFailed("Resultado simulado incierto.", uncertain=True)
        return {"message_id": f"<sim-{len(self.mailer.sent)}@{self.address.split('@')[1]}>", "note": None}


def create_mailer(config):
    if config.simulate:
        return SimulatedMailer()
    return SmtpMailer(config.smtp_host, config.smtp_port, config.imap_host, config.imap_port)
