"""El envío por SMTP real, con un servidor simulado en memoria."""

import smtplib

import pytest

from agweb.mailer import (MailboxError, SendFailed, SmtpMailer, TemporaryFailure, _SmtpSession, build_message,
                          detect_sent_folder)


class FakeSmtp:
    def __init__(self, exc=None, refused=None):
        self.exc, self.refused, self.sent = exc, refused or {}, []

    def send_message(self, msg, from_addr, to_addrs):
        if self.exc:
            raise self.exc
        self.sent.append((from_addr, to_addrs, msg))
        return self.refused


class FakeMailer:
    def __init__(self, copy_fails=False):
        self.copy_fails, self.copies = copy_fails, []

    def save_copy(self, address, password, folder, msg):
        if self.copy_fails:
            raise MailboxError("sin imap")
        self.copies.append(msg["To"])
        return "Sent"


def session(exc=None, copy_fails=False, refused=None):
    smtp = FakeSmtp(exc, refused)
    return _SmtpSession(FakeMailer(copy_fails), smtp, "inma@agasesor.com", "x", None), smtp


def test_message_headers():
    msg = build_message("inma@agasesor.com", "Inma Ruiz", "c@ejemplo.com", "Cuota de octubre", "Hola, ñ €")
    assert msg["From"] == "Inma Ruiz <inma@agasesor.com>"
    assert msg["Message-ID"].endswith("@agasesor.com>")
    assert "Hola, ñ €" in msg.get_content()


def test_successful_send_saves_copy():
    s, smtp = session()
    out = s.send("Inma", "c@ejemplo.com", "Asunto", "Cuerpo")
    assert out["note"] is None and out["message_id"]
    assert smtp.sent[0][0] == "inma@agasesor.com" and smtp.sent[0][1] == ["c@ejemplo.com"]
    assert s.mailer.copies == ["c@ejemplo.com"]


def test_copy_failure_does_not_fail_send():
    s, _ = session(copy_fails=True)
    out = s.send("Inma", "c@ejemplo.com", "A", "B")
    assert "Enviados" in out["note"]


@pytest.mark.parametrize("exc, kind", [
    (smtplib.SMTPRecipientsRefused({"c@ejemplo.com": (550, b"no such user")}), "error"),
    (smtplib.SMTPRecipientsRefused({"c@ejemplo.com": (450, b"try later")}), "temporary"),
    (smtplib.SMTPDataError(554, b"rejected"), "error"),
    (smtplib.SMTPDataError(421, b"too many messages"), "temporary"),
    (smtplib.SMTPSenderRefused(550, b"not allowed", "inma@agasesor.com"), "error"),
    (smtplib.SMTPServerDisconnected("gone"), "uncertain"),
    (TimeoutError(), "uncertain"),
])
def test_error_classification(exc, kind):
    s, _ = session(exc=exc)
    if kind == "temporary":
        with pytest.raises(TemporaryFailure):
            s.send("Inma", "c@ejemplo.com", "A", "B")
        return
    with pytest.raises(SendFailed) as e:
        s.send("Inma", "c@ejemplo.com", "A", "B")
    assert e.value.uncertain is (kind == "uncertain")


def test_refused_recipient_in_result():
    s, _ = session(refused={"c@ejemplo.com": (550, b"no")})
    with pytest.raises(SendFailed) as e:
        s.send("Inma", "c@ejemplo.com", "A", "B")
    assert not e.value.uncertain


class FakeImap:
    def __init__(self, lines):
        self.lines = lines

    def list(self):
        return "OK", self.lines


def test_detect_sent_folder():
    by_flag = [b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren \\Sent) "." "INBOX.Enviados"']
    assert detect_sent_folder(FakeImap(by_flag)) == "INBOX.Enviados"
    by_name = [b'(\\HasNoChildren) "." "INBOX"', b'(\\HasNoChildren) "." "INBOX.Sent"']
    assert detect_sent_folder(FakeImap(by_name)) == "INBOX.Sent"
    assert detect_sent_folder(FakeImap([b'(\\HasNoChildren) "." "INBOX"'])) is None


def test_auth_error_on_connect(monkeypatch):
    class BadLogin:
        def __init__(self, *a, **kw):
            pass

        def login(self, *a):
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    monkeypatch.setattr(smtplib, "SMTP_SSL", BadLogin)
    m = SmtpMailer("smtp.example", 465, "imap.example", 993)
    with pytest.raises(MailboxError) as e:
        with m.session("inma@agasesor.com", "mala"):
            pass
    assert e.value.auth is True


def test_connection_error_on_connect(monkeypatch):
    def boom(*a, **kw):
        raise OSError("unreachable")

    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    m = SmtpMailer("smtp.example", 465, "imap.example", 993)
    with pytest.raises(MailboxError) as e:
        with m.session("inma@agasesor.com", "x"):
            pass
    assert e.value.auth is False
