"""Contraseñas, verificación en dos pasos (TOTP) y cifrado de secretos."""

import hmac
import secrets
import string
from datetime import datetime

import pyotp
import segno
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

from . import core

_hasher = PasswordHasher()
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 128
# Hash de una contraseña al azar: se verifica contra él cuando el usuario no
# existe, para que el tiempo de respuesta no revele qué correos tienen cuenta.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def hash_password(password):
    return _hasher.hash(password)


def verify_password(stored_hash, password):
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password) and bool(stored_hash)
    except (VerificationError, InvalidHashError):
        return False


def check_new_password(password, email=""):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise core.ValidationError(f"La contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres.")
    if len(password) > MAX_PASSWORD_LEN:
        raise core.ValidationError("La contraseña es demasiado larga.")
    if password.strip() != password:
        raise core.ValidationError("La contraseña no puede empezar ni terminar con espacios.")
    if email and email.split("@")[0].lower() in password.lower():
        raise core.ValidationError("La contraseña no puede contener su nombre de usuario.")
    if len(set(password)) < 5:
        raise core.ValidationError("La contraseña es demasiado sencilla.")


def temporary_password():
    """Contraseña provisional legible (sin caracteres ambiguos) para altas y restablecimientos."""
    alphabet = "".join(c for c in string.ascii_letters + string.digits if c not in "0O1lI")
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


class Cipher:
    """Cifra secretos (contraseñas de buzón, semillas 2FA) con una clave fuera de la base de datos."""

    def __init__(self, key):
        self._fernet = Fernet(key.encode() if isinstance(key, str) else key)

    @staticmethod
    def generate_key():
        return Fernet.generate_key().decode()

    def encrypt(self, value):
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, token):
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except (InvalidToken, AttributeError):
            raise ValueError("No se pudo descifrar el dato (¿ha cambiado la clave AGW_DATA_KEY?).")


# --- Verificación en dos pasos --------------------------------------------------

def new_totp_secret():
    return pyotp.random_base32()


def totp_uri(secret, email, issuer="AG Asesores"):
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=issuer)


def totp_qr_data_uri(uri):
    """Código QR como imagen SVG incrustable (data URI)."""
    # svg_data_uri incluye el espacio de nombres SVG, necesario para mostrarlo como imagen.
    return segno.make(uri, error="m").svg_data_uri(scale=5, dark="#0b1120", light="#ffffff")


def verify_totp(secret, code, last_step=0):
    """Devuelve el intervalo (paso de 30 s) del código si es válido y no se ha usado; si no, None.

    Admite el intervalo anterior y el siguiente por desfases de reloj del móvil.
    """
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != 6:
        return None
    totp = pyotp.TOTP(secret)
    now_step = totp.timecode(datetime.now())
    for step in (now_step - 1, now_step, now_step + 1):
        if step > (last_step or 0) and hmac.compare_digest(totp.generate_otp(step), code):
            return step
    return None
