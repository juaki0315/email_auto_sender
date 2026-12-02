"""Operaciones sobre los datos, siempre acotadas al propietario.

Todas las funciones de clientes, plantillas y tandas reciben owner_id y
filtran por él: un trabajador nunca puede leer ni modificar datos de otro.
Las de supervisión (prefijo admin_) solo las usan rutas de administrador.
"""

import json
import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from . import core
from .models import (BLOCKING_STATUSES, RESENDABLE_STATUSES, AuditEntry, Batch, Client, Recipient, Template,
                     User, now)


class ConflictError(Exception):
    """Operación rechazada por el estado de los datos (mensaje apto para el usuario)."""


class NotFound(Exception):
    pass


class DuplicateError(Exception):
    def __init__(self, conflicts):
        super().__init__("Hay destinatarios con envíos registrados de esta plantilla en este periodo.")
        self.conflicts = conflicts


def audit(s, user_id, action, detail=None, ip=None):
    s.add(AuditEntry(user_id=user_id, action=action, detail=detail, ip=ip))


# --- Clientes ------------------------------------------------------------------------

def client_dict(c):
    return {"id": c.id, "name": c.name, "email": c.email}


def list_clients(s, owner_id):
    rows = s.scalars(select(Client).where(Client.owner_id == owner_id)
                     .order_by(func.lower(Client.name), Client.id))
    return [client_dict(c) for c in rows]


def save_client(s, owner_id, client_id, name, email):
    key = core.email_key(email)
    clash = s.scalar(select(Client).where(Client.owner_id == owner_id, Client.email_key == key,
                                          Client.id != (client_id or 0)))
    if clash:
        raise ConflictError(f"Ya tiene un cliente con el correo {email} ({clash.name}).")
    if client_id is None:
        c = Client(owner_id=owner_id, name=name, email=email, email_key=key)
        s.add(c)
    else:
        c = s.scalar(select(Client).where(Client.id == client_id, Client.owner_id == owner_id))
        if not c:
            raise ConflictError("El cliente no existe o se ha eliminado.")
        c.name, c.email, c.email_key, c.updated_at = name, email, key, now()
    try:
        s.flush()
    except IntegrityError:
        raise ConflictError(f"Ya tiene un cliente con el correo {email}.")
    return client_dict(c)


def delete_client(s, owner_id, client_id):
    c = s.scalar(select(Client).where(Client.id == client_id, Client.owner_id == owner_id))
    if not c:
        raise NotFound()
    s.delete(c)


def get_clients(s, owner_id, ids):
    if not ids:
        return {}
    rows = s.scalars(select(Client).where(Client.owner_id == owner_id, Client.id.in_(list(set(ids)))))
    return {c.id: c for c in rows}


# --- Plantillas ------------------------------------------------------------------------

def template_version(t):
    return t.updated_at.isoformat(timespec="microseconds")


def template_dict(t):
    fields = core.template_fields(t.subject, t.body)
    return {"id": t.id, "name": t.name, "subject": t.subject, "body": t.body,
            "fields": [{"name": f, "label": core.field_label(f), "amount": f == core.AMOUNT_FIELD} for f in fields],
            "updated_at": template_version(t)}


def list_templates(s, owner_id):
    rows = s.scalars(select(Template).where(Template.owner_id == owner_id, Template.archived.is_(False))
                     .order_by(Template.name_key))
    return [template_dict(t) for t in rows]


def get_template(s, owner_id, template_id):
    if not isinstance(template_id, int) or isinstance(template_id, bool):
        return None
    return s.scalar(select(Template).where(Template.id == template_id, Template.owner_id == owner_id,
                                           Template.archived.is_(False)))


def save_template(s, owner_id, template_id, name, subject, body):
    key = name.lower()
    clash = s.scalar(select(Template).where(Template.owner_id == owner_id, Template.name_key == key,
                                            Template.archived.is_(False), Template.id != (template_id or 0)))
    if clash:
        raise ConflictError(f"Ya tiene una plantilla llamada «{name}».")
    if template_id is None:
        t = Template(owner_id=owner_id, comm_type=f"tpl-{uuid.uuid4()}", name=name, name_key=key,
                     subject=subject, body=body, updated_at=datetime.now())
        s.add(t)
    else:
        t = get_template(s, owner_id, template_id)
        if not t:
            raise ConflictError("La plantilla no existe o se ha eliminado.")
        t.name, t.name_key, t.subject, t.body, t.updated_at = name, key, subject, body, datetime.now()
    s.flush()
    return template_dict(t)


def delete_template(s, owner_id, template_id):
    t = get_template(s, owner_id, template_id)
    if not t:
        raise NotFound()
    t.archived = True  # el historial conserva su nombre


def seed_default_template(s, owner_id):
    """Cada usuario nuevo empieza con la plantilla de cuotas."""
    s.add(Template(owner_id=owner_id, comm_type=f"tpl-{uuid.uuid4()}", name=core.DEFAULT_TEMPLATE_NAME,
                   name_key=core.DEFAULT_TEMPLATE_NAME.lower(), subject=core.SUBJECT_TEMPLATE,
                   body=core.BODY_TEMPLATE.replace("AG Asesor\n", "AG Asesores\n"), updated_at=datetime.now()))


# --- Duplicados y tandas -------------------------------------------------------------

def find_conflicts(s, owner_id, period_key, comm_type, email_keys):
    keys = sorted(set(email_keys))
    out = []
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        rows = s.execute(
            select(Recipient, Batch.id.label("bid")).join(Batch, Batch.id == Recipient.batch_id)
            .where(Recipient.owner_id == owner_id, Recipient.period == period_key,
                   Recipient.comm_type == comm_type, Recipient.email_key.in_(chunk),
                   Recipient.status.in_(("pending", "sending", "uncertain", "accepted")))
            .order_by(Recipient.id)).all()
        for r, bid in rows:
            out.append({"uid": r.uid, "email": r.email, "email_key": r.email_key, "name": r.name,
                        "status": r.status, "attempted_at": r.attempted_at, "amount_cents": r.amount_cents,
                        "batch_id": bid})
    return out


def create_batch(s, user, period_key, template, recipients, resend_ack=(), mailer_name="smtp"):
    """Crea la tanda en cola. Lanza DuplicateError si algún destinatario ya tiene un envío
    en curso, incierto, o aceptado sin confirmación explícita de reenvío."""
    ack = {k.strip().lower() for k in resend_ack}
    # Bloquea la fila del usuario (PostgreSQL) para que dos peticiones simultáneas
    # del mismo trabajador no pasen a la vez el control de duplicados.
    s.execute(select(User.id).where(User.id == user.id).with_for_update())
    conflicts = find_conflicts(s, user.id, period_key, template.comm_type, [r.email_key for r in recipients])
    blocking = [c for c in conflicts if c["status"] in BLOCKING_STATUSES
                or (c["status"] in RESENDABLE_STATUSES and c["email_key"] not in ack)]
    if blocking:
        raise DuplicateError(blocking)
    b = Batch(uid=str(uuid.uuid4()), owner_id=user.id, period=period_key, comm_type=template.comm_type,
              template_id=template.id, template_name=template.name, subject_tpl=template.subject,
              body_tpl=template.body, sender=user.email, sender_name=user.name, mailer=mailer_name,
              status="queued")
    s.add(b)
    s.flush()
    for i, r in enumerate(recipients):
        s.add(Recipient(uid=str(uuid.uuid4()), batch_id=b.id, owner_id=user.id, position=i, client_id=r.client_id,
                        name=r.name, email=r.email, email_key=r.email_key, amount_cents=r.amount_cents,
                        fields=json.dumps(r.fields, ensure_ascii=False), period=period_key,
                        comm_type=template.comm_type, status="pending"))
    s.flush()
    return b


def active_batch_id(s, owner_id):
    return s.scalar(select(Batch.id).where(Batch.owner_id == owner_id,
                                           Batch.status.in_(("queued", "in_progress")))
                    .order_by(Batch.id.desc()).limit(1))


def get_batch(s, batch_id, owner_id=None):
    q = select(Batch).where(Batch.id == batch_id)
    if owner_id is not None:
        q = q.where(Batch.owner_id == owner_id)
    b = s.scalar(q)
    if not b:
        return None
    recips = s.scalars(select(Recipient).where(Recipient.batch_id == b.id).order_by(Recipient.position)).all()
    return b, recips


# --- Historial ----------------------------------------------------------------------------

def history(s, owner_id=None, period_key=None, status=None, limit=500):
    """owner_id=None solo para el administrador (todo el despacho)."""
    q = (select(Recipient, Batch, User.name.label("owner_name"))
         .join(Batch, Batch.id == Recipient.batch_id).join(User, User.id == Recipient.owner_id))
    if owner_id is not None:
        q = q.where(Recipient.owner_id == owner_id)
    if period_key:
        q = q.where(Recipient.period == period_key)
    if status:
        q = q.where(Recipient.status == status)
    rows = s.execute(q.order_by(Recipient.id.desc()).limit(int(limit))).all()
    return rows


def count_uncertain(s, owner_id):
    return s.scalar(select(func.count()).select_from(Recipient)
                    .where(Recipient.owner_id == owner_id, Recipient.status == "uncertain"))


def resolve_uncertain(s, owner_id, uid, sent):
    note = (f"Revisado manualmente el {now().isoformat(sep=' ')}: "
            + ("constaba como enviado." if sent else "no constaba como enviado."))
    n = s.execute(update(Recipient).where(Recipient.uid == uid, Recipient.owner_id == owner_id,
                                          Recipient.status == "uncertain")
                  .values(status="accepted" if sent else "error", resolution=note, updated_at=now())).rowcount
    return n == 1
