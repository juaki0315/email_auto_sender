"""Configuración leída de variables de entorno.

En producción todas las claves se definen en el entorno del servidor (nunca en
el repositorio). En desarrollo y pruebas se generan valores temporales.
"""

import os
from dataclasses import dataclass, field


def _env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _bool(name, default=False):
    value = _env(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "si", "sí", "on")


@dataclass
class Config:
    # Clave para firmar las cookies de sesión.
    secret_key: str = ""
    # Clave Fernet (base64 de 32 bytes) para cifrar contraseñas de buzón y secretos 2FA.
    data_key: str = ""
    database_url: str = "sqlite:///instance/agweb.db"
    # Solo se admiten usuarios con correo de este dominio.
    mail_domain: str = "agasesor.com"
    smtp_host: str = "agasesor-com.correoseguro.dinaserver.com"
    smtp_port: int = 465
    imap_host: str = "agasesor-com.correoseguro.dinaserver.com"
    imap_port: int = 993
    # Ritmo de envío por buzón (correos por minuto) para no superar los límites del proveedor.
    send_per_minute: int = 20
    # Modo simulado: no se conecta a ningún servidor de correo.
    simulate: bool = False
    # Cookies solo por HTTPS (desactivar únicamente en desarrollo local).
    secure_cookies: bool = True
    # Tiempo de inactividad tras el que se cierra la sesión.
    session_minutes: int = 8 * 60
    app_name: str = "AG Asesores — Envío de correos"
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls):
        return cls(
            secret_key=_env("AGW_SECRET_KEY", ""),
            data_key=_env("AGW_DATA_KEY", ""),
            database_url=_env("AGW_DATABASE_URL", cls.database_url),
            mail_domain=_env("AGW_MAIL_DOMAIN", cls.mail_domain).lower(),
            smtp_host=_env("AGW_SMTP_HOST", cls.smtp_host),
            smtp_port=int(_env("AGW_SMTP_PORT", cls.smtp_port)),
            imap_host=_env("AGW_IMAP_HOST", cls.imap_host),
            imap_port=int(_env("AGW_IMAP_PORT", cls.imap_port)),
            send_per_minute=int(_env("AGW_SEND_PER_MINUTE", cls.send_per_minute)),
            simulate=_bool("AGW_SIMULATE", False),
            secure_cookies=_bool("AGW_SECURE_COOKIES", True),
            session_minutes=int(_env("AGW_SESSION_MINUTES", cls.session_minutes)),
        )

    def validate(self):
        problems = []
        if len(self.secret_key) < 32:
            problems.append("AGW_SECRET_KEY debe tener al menos 32 caracteres.")
        if not self.data_key:
            problems.append("Falta AGW_DATA_KEY (clave de cifrado).")
        if problems:
            raise RuntimeError("Configuración incompleta: " + " ".join(problems))
