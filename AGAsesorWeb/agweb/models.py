"""Modelo de datos (SQLAlchemy). Funciona con SQLite (desarrollo) y PostgreSQL (producción).

Todo lo que pertenece a un trabajador (clientes, plantillas, tandas,
destinatarios) lleva owner_id: las consultas de la aplicación se filtran
siempre por él, salvo las de supervisión del administrador.

Estados de un destinatario:
  pending   -> registrado, todavía no se ha intentado
  sending   -> se está entregando al servidor de correo en este momento
  accepted  -> el servidor de correo aceptó el mensaje (no implica entrega)
  error     -> error confirmado: el mensaje NO salió
  uncertain -> no se sabe si salió; requiere revisión manual
"""

from datetime import datetime

from sqlalchemy import (Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ROLES = ("admin", "worker")
RECIPIENT_STATUSES = ("pending", "sending", "accepted", "error", "uncertain")
BLOCKING_STATUSES = ("pending", "sending", "uncertain")
RESENDABLE_STATUSES = ("accepted",)
# queued: esperando al proceso de envío · in_progress: enviándose
BATCH_STATUSES = ("queued", "in_progress", "completed", "completed_with_errors")


def now():
    return datetime.now().replace(microsecond=0)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)  # acceso y buzón de envío
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(10), default="worker")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Último intervalo de 30 s usado: un mismo código no sirve dos veces.
    totp_last_step: Mapped[int] = mapped_column(Integer, default=0)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Cambia al restablecer la contraseña o desactivar: invalida las sesiones abiertas.
    session_version: Mapped[int] = mapped_column(Integer, default=1)
    mailbox_password_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    mailbox_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    mailbox_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_folder: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (CheckConstraint("role IN ('admin', 'worker')", name="ck_users_role"),)

    @property
    def is_admin(self):
        return self.role == "admin"

    @property
    def mailbox_ready(self):
        return bool(self.mailbox_password_enc) and not self.mailbox_error


class Client(Base):
    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254))
    email_key: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    __table_args__ = (UniqueConstraint("owner_id", "email_key", name="uq_clients_owner_email"),)


class Template(Base):
    __tablename__ = "templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    # Identificador estable para el control de duplicados (no cambia al renombrar).
    comm_type: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100))
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # Microsegundos: sirve de versión para detectar ediciones entre la revisión y el envío.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), default=datetime.now)

    __table_args__ = (
        Index("uq_templates_owner_name", "owner_id", "name_key", unique=True,
              sqlite_where=text("archived = 0"), postgresql_where=text("archived = false")),
    )


class Batch(Base):
    __tablename__ = "batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[str] = mapped_column(String(36), unique=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    period: Mapped[str] = mapped_column(String(7))
    comm_type: Mapped[str] = mapped_column(String(64))
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    template_name: Mapped[str] = mapped_column(String(100))
    subject_tpl: Mapped[str] = mapped_column(String(255))
    body_tpl: Mapped[str] = mapped_column(Text)
    sender: Mapped[str] = mapped_column(String(254))
    sender_name: Mapped[str] = mapped_column(String(200))
    mailer: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(25), default="queued")
    # Momento a partir del cual el proceso de envío puede (re)tomar la tanda.
    not_before: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Reintentos por fallos temporales (servidor caído, límite de envío alcanzado).
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('queued', 'in_progress', 'completed', 'completed_with_errors')",
                        name="ck_batches_status"),
        Index("ix_batches_status", "status"),
    )


class Recipient(Base):
    __tablename__ = "recipients"
    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[str] = mapped_column(String(36), unique=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("batches.id"), index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    position: Mapped[int] = mapped_column(Integer)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254))
    email_key: Mapped[str] = mapped_column(String(254))
    amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fields: Mapped[str] = mapped_column(Text, default="{}")
    period: Mapped[str] = mapped_column(String(7))
    comm_type: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(10), default="pending")
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolution: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'sending', 'accepted', 'error', 'uncertain')",
                        name="ck_recipients_status"),
        CheckConstraint("amount_cents IS NULL OR amount_cents >= 0", name="ck_recipients_amount"),
        Index("ix_recipients_dup", "owner_id", "email_key", "period", "comm_type"),
    )


class AuditEntry(Base):
    """Registro de actividad: quién hizo qué y cuándo. Sin datos de clientes."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(50))
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
