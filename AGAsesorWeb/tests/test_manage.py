"""La prueba de buzón (probar-buzon) con servidores de correo simulados."""

import imaplib
import smtplib

from agweb import manage


class FakeSMTP:
    accepted_password = "buena"
    sent = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port

    def login(self, user, password):
        if password != self.accepted_password:
            raise smtplib.SMTPAuthenticationError(535, b"auth failed")

    def send_message(self, msg, from_addr, to_addrs):
        FakeSMTP.sent.append((from_addr, to_addrs, msg["Subject"]))
        return {}

    def quit(self):
        pass


class FakeIMAP:
    appended = []

    def __init__(self, host, port, timeout=None, ssl_context=None):
        pass

    def login(self, user, password):
        if password != FakeSMTP.accepted_password:
            raise imaplib.IMAP4.error("auth")

    def list(self):
        return "OK", [b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren \\Sent) "." "INBOX.Sent"']

    def append(self, folder, flags, date, data):
        FakeIMAP.appended.append(folder)
        return "OK", [b""]

    def logout(self):
        pass


def setup(monkeypatch, password):
    FakeSMTP.sent, FakeIMAP.appended = [], []
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt: password)


def test_probar_buzon_ok(monkeypatch, capsys):
    setup(monkeypatch, "buena")
    code = manage.main(["probar-buzon", "--email", "Joaquin@agasesor.com", "--para", "yo@gmail.com"])
    out = capsys.readouterr().out
    assert code == 0
    assert "✓ El servidor acepta" in out and "INBOX.Sent" in out and "✓ El servidor aceptó el correo" in out
    assert FakeSMTP.sent == [("joaquin@agasesor.com", ["yo@gmail.com"], "Prueba de envío — AG Asesores")]
    assert FakeIMAP.appended == ['"INBOX.Sent"']


def test_probar_buzon_wrong_password(monkeypatch, capsys):
    setup(monkeypatch, "mala")
    code = manage.main(["probar-buzon", "--email", "joaquin@agasesor.com", "--para", "yo@gmail.com"])
    out = capsys.readouterr().out
    assert code == 1 and "Revise la dirección y la contraseña" in out
    assert FakeSMTP.sent == []
