"""Aplicación web: sesiones, control de acceso y API."""

import hmac
import json
import logging
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, abort, g, jsonify, redirect, render_template, request, session
from sqlalchemy import func, select
from werkzeug.middleware.proxy_fix import ProxyFix

from . import core, security, store
from .config import Config
from .db import Database
from .mailer import MailboxError, create_mailer
from .models import AuditEntry, Client, Template, User, now

log = logging.getLogger("agweb")
VERSION = "2.0.0"

STATUS_LABELS = {
    "pending": "Pendiente",
    "sending": "Enviándose",
    "accepted": "Enviado",
    "error": "Error",
    "uncertain": "No confirmado",
}
MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15


def build_services(config=None):
    config = config or Config.from_env()
    config.validate()
    db = Database(config.database_url)
    db.create_all()
    db.engine.dispose()  # no heredar conexiones abiertas entre procesos
    return config, db, create_mailer(config), security.Cipher(config.data_key)


def create_app(config, db, mailer, cipher, require_2fa=True):
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.update(
        SECRET_KEY=config.secret_key,
        SESSION_COOKIE_NAME="agw_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=config.secure_cookies,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=config.session_minutes),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        JSON_AS_ASCII=False,
    )
    app.extensions["agweb"] = {"config": config, "db": db, "mailer": mailer, "cipher": cipher}

    # --- Sesión y seguridad -----------------------------------------------------------

    def client_ip():
        return (request.remote_addr or "")[:64]

    def start_session(user, stage):
        session.clear()
        session.permanent = True
        session.update(uid=user.id, ver=user.session_version, stage=stage,
                       csrf=secrets.token_urlsafe(32), seen=now().isoformat())

    def next_stage(user):
        if user.must_change_password:
            return "change_password"
        if require_2fa and not user.totp_enabled:
            return "setup_totp"
        return "ok"

    def load_user():
        """Usuario de la sesión, comprobando que sigue activo y que la sesión no ha caducado."""
        uid = session.get("uid")
        if not uid:
            return None
        seen = session.get("seen")
        if seen and now() - datetime.fromisoformat(seen) > timedelta(minutes=config.session_minutes):
            session.clear()
            return None
        with db.session() as s:
            user = s.get(User, uid)
        if not user or not user.active or user.session_version != session.get("ver"):
            session.clear()
            return None
        session["seen"] = now().isoformat()
        return user

    @app.before_request
    def protect():
        g.user = None
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
                abort(403)
            if not request.is_json:
                abort(415)
            sent = request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf", "")
            # El inicio de sesión todavía no tiene sesión: usa el token de la página de acceso.
            if request.path == "/auth/login":
                expected = session.get("login_csrf", "")
            if not expected or not hmac.compare_digest(sent.encode(), expected.encode()):
                abort(403)

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if config.secure_cookies:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.path.startswith(("/api/", "/auth/")) or request.path == "/":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_required(admin=False):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                user = load_user()
                if not user or session.get("stage") != "ok":
                    return jsonify(error="Su sesión ha caducado. Vuelva a entrar.", login=True), 401
                if admin and not user.is_admin:
                    return jsonify(error="Solo el administrador puede hacer esto."), 403
                g.user = user
                return fn(*a, **kw)
            return wrapper
        return deco

    def json_body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise core.ValidationError("Datos no válidos.")
        return data

    @app.errorhandler(core.ValidationError)
    def invalid(e):
        return jsonify(error=str(e)), 400

    @app.errorhandler(store.ConflictError)
    def conflict(e):
        return jsonify(error=str(e)), 409

    @app.errorhandler(store.NotFound)
    def not_found(e):
        return jsonify(error="No existe o no tiene acceso."), 404

    for code in (400, 403, 404, 405, 413, 415):
        app.register_error_handler(code, lambda e: (jsonify(error="Solicitud no permitida."), e.code))

    @app.errorhandler(Exception)
    def unexpected(e):
        log.exception("Error no controlado")
        return jsonify(error="Se produjo un error interno."), 500

    # --- Páginas ----------------------------------------------------------------------

    @app.get("/")
    def index():
        user = load_user()
        if not user or session.get("stage") != "ok":
            return redirect("/acceso")
        today = datetime.now()
        return render_template("app.html", csrf_token=session["csrf"], user=user, months=core.MONTHS,
                               year=today.year, month=today.month, app_name=config.app_name, version=VERSION,
                               simulation=mailer.is_simulation, domain=config.mail_domain)

    @app.get("/acceso")
    def login_page():
        user = load_user()
        if user and session.get("stage") == "ok":
            return redirect("/")
        if not user:
            session.clear()
            session["login_csrf"] = secrets.token_urlsafe(32)
            token = session["login_csrf"]
        else:
            token = session["csrf"]
        return render_template("login.html", csrf_token=token, app_name=config.app_name, version=VERSION,
                               simulation=mailer.is_simulation)

    @app.get("/salud")
    def health():
        with db.session() as s:
            s.execute(select(1))
        return jsonify(ok=True)

    # --- Acceso ---------------------------------------------------------------------------

    @app.post("/auth/login")
    def login():
        data = json_body()
        email = str(data.get("email") or "").strip().lower()
        password = str(data.get("password") or "")
        generic = "Correo o contraseña incorrectos."
        with db.session() as s:
            user = s.scalar(select(User).where(func.lower(User.email) == email))
            if user and user.locked_until and user.locked_until > now():
                security.verify_password(None, password)
                store.audit(s, user.id, "login_bloqueado", ip=client_ip())
                return jsonify(error=f"Demasiados intentos fallidos. Espere {LOCK_MINUTES} minutos."), 429
            ok = security.verify_password(user.password_hash if user else None, password)
            if not ok or not user.active:
                if user:
                    user.failed_logins += 1
                    if user.failed_logins >= MAX_FAILED_LOGINS:
                        user.locked_until = now() + timedelta(minutes=LOCK_MINUTES)
                        user.failed_logins = 0
                    store.audit(s, user.id, "login_fallido", ip=client_ip())
                return jsonify(error=generic), 401
            user.failed_logins, user.locked_until = 0, None
            stage = "totp" if (user.totp_enabled and require_2fa) else next_stage(user)
            if stage == "ok":
                user.last_login_at = now()
                store.audit(s, user.id, "login", ip=client_ip())
        start_session(user, stage)
        return jsonify(stage=stage, csrf=session["csrf"])

    def staged_user(*stages):
        user = load_user()
        if not user or session.get("stage") not in stages:
            abort(403)
        return user

    @app.post("/auth/totp")
    def login_totp():
        user = staged_user("totp")
        code = json_body().get("code")
        with db.session() as s:
            u = s.get(User, user.id)
            if u.locked_until and u.locked_until > now():
                return jsonify(error=f"Demasiados intentos fallidos. Espere {LOCK_MINUTES} minutos."), 429
            step = security.verify_totp(cipher.decrypt(u.totp_secret_enc), code, u.totp_last_step)
            if step is None:
                u.failed_logins += 1
                if u.failed_logins >= MAX_FAILED_LOGINS:
                    u.locked_until, u.failed_logins = now() + timedelta(minutes=LOCK_MINUTES), 0
                    session.clear()
                store.audit(s, u.id, "2fa_fallido", ip=client_ip())
                return jsonify(error="Código incorrecto."), 401
            u.failed_logins, u.totp_last_step = 0, step
            stage = next_stage(u)
            if stage == "ok":
                u.last_login_at = now()
                store.audit(s, u.id, "login", ip=client_ip())
        session["stage"] = stage
        return jsonify(stage=stage)

    @app.post("/auth/change-password")
    def change_password_first():
        user = staged_user("change_password")
        new = json_body().get("new_password")
        security.check_new_password(new, user.email)
        with db.session() as s:
            u = s.get(User, user.id)
            if security.verify_password(u.password_hash, new):
                raise core.ValidationError("La nueva contraseña debe ser distinta de la provisional.")
            u.password_hash, u.must_change_password = security.hash_password(new), False
            u.session_version += 1
            store.audit(s, u.id, "cambio_contrasena", ip=client_ip())
            stage = next_stage(u)
            if stage == "ok":
                u.last_login_at = now()
                store.audit(s, u.id, "login", ip=client_ip())
        session["ver"], session["stage"] = user.session_version + 1, stage
        return jsonify(stage=stage)

    @app.get("/auth/totp/setup")
    def totp_setup():
        user = staged_user("setup_totp")
        secret = security.new_totp_secret()
        with db.session() as s:
            u = s.get(User, user.id)
            u.totp_secret_enc, u.totp_enabled = cipher.encrypt(secret), False
        uri = security.totp_uri(secret, user.email)
        return jsonify(qr=security.totp_qr_data_uri(uri), secret=secret)

    @app.post("/auth/totp/confirm")
    def totp_confirm():
        user = staged_user("setup_totp")
        code = json_body().get("code")
        with db.session() as s:
            u = s.get(User, user.id)
            step = security.verify_totp(cipher.decrypt(u.totp_secret_enc), code) if u.totp_secret_enc else None
            if step is None:
                return jsonify(error="El código no coincide. Revise la hora del móvil y vuelva a intentarlo."), 400
            u.totp_enabled, u.totp_last_step, u.last_login_at = True, step, now()
            store.audit(s, u.id, "2fa_activado", ip=client_ip())
            store.audit(s, u.id, "login", ip=client_ip())
        session["stage"] = "ok"
        return jsonify(stage="ok")

    @app.get("/auth/state")
    def auth_state():
        user = load_user()
        if not user:
            return jsonify(stage=None)
        return jsonify(stage=session.get("stage"), name=user.name, email=user.email)

    @app.post("/auth/logout")
    def logout():
        user = load_user()
        if user:
            with db.session() as s:
                store.audit(s, user.id, "logout", ip=client_ip())
        session.clear()
        return jsonify(ok=True)

    # --- Estado y cuenta ------------------------------------------------------------------

    def mailbox_info(u):
        if u.mailbox_error:
            state, text = "error", u.mailbox_error
        elif u.mailbox_password_enc:
            state, text = "ok", f"Buzón conectado: {u.email}"
        else:
            state, text = "missing", "Conecte su buzón de correo en «Mi cuenta» para poder enviar."
        return {"state": state, "message": text, "email": u.email,
                "verified_at": u.mailbox_verified_at.isoformat(sep=" ") if u.mailbox_verified_at else None}

    @app.get("/api/status")
    @login_required()
    def status():
        with db.session() as s:
            u = s.get(User, g.user.id)
            return jsonify(user={"name": u.name, "email": u.email, "admin": u.is_admin},
                           mailbox=mailbox_info(u), simulation=mailer.is_simulation,
                           active_batch=store.active_batch_id(s, u.id), uncertain=store.count_uncertain(s, u.id))

    @app.post("/api/account/mailbox")
    @login_required()
    def connect_mailbox():
        password = json_body().get("password")
        if not isinstance(password, str) or not password or len(password) > 256:
            raise core.ValidationError("Escriba la contraseña de su buzón de correo.")
        try:
            folder = mailer.verify(g.user.email, password)
        except MailboxError as e:
            with db.session() as s:
                store.audit(s, g.user.id, "buzon_fallido", ip=client_ip())
            return jsonify(error=e.message), 400
        with db.session() as s:
            u = s.get(User, g.user.id)
            u.mailbox_password_enc = cipher.encrypt(password)
            u.mailbox_verified_at, u.mailbox_error, u.sent_folder = now(), None, folder
            store.audit(s, u.id, "buzon_conectado", ip=client_ip())
            info = mailbox_info(u)
        return jsonify(ok=True, mailbox=info, sent_folder=folder)

    @app.delete("/api/account/mailbox")
    @login_required()
    def disconnect_mailbox():
        with db.session() as s:
            u = s.get(User, g.user.id)
            u.mailbox_password_enc, u.mailbox_verified_at, u.mailbox_error = None, None, None
            store.audit(s, u.id, "buzon_desconectado", ip=client_ip())
        return jsonify(ok=True)

    @app.post("/api/account/password")
    @login_required()
    def change_password():
        data = json_body()
        with db.session() as s:
            u = s.get(User, g.user.id)
            if not security.verify_password(u.password_hash, str(data.get("current_password") or "")):
                return jsonify(error="La contraseña actual no es correcta."), 400
            new = data.get("new_password")
            security.check_new_password(new, u.email)
            u.password_hash = security.hash_password(new)
            u.session_version += 1
            store.audit(s, u.id, "cambio_contrasena", ip=client_ip())
            ver = u.session_version
        session["ver"] = ver  # esta sesión sigue; las demás se cierran
        return jsonify(ok=True)

    # --- Clientes -------------------------------------------------------------------------------

    def client_from_request():
        data = json_body()
        return core.normalize_name(data.get("name")), core.normalize_email(data.get("email"))

    @app.get("/api/clients")
    @login_required()
    def clients():
        with db.session() as s:
            return jsonify(clients=store.list_clients(s, g.user.id))

    @app.post("/api/clients")
    @login_required()
    def create_client():
        name, email = client_from_request()
        with db.session() as s:
            return jsonify(client=store.save_client(s, g.user.id, None, name, email)), 201

    @app.put("/api/clients/<int:client_id>")
    @login_required()
    def update_client(client_id):
        name, email = client_from_request()
        with db.session() as s:
            return jsonify(client=store.save_client(s, g.user.id, client_id, name, email))

    @app.delete("/api/clients/<int:client_id>")
    @login_required()
    def delete_client(client_id):
        with db.session() as s:
            store.delete_client(s, g.user.id, client_id)
        return jsonify(ok=True)

    # --- Plantillas ------------------------------------------------------------------------------

    @app.get("/api/templates")
    @login_required()
    def templates():
        with db.session() as s:
            return jsonify(templates=store.list_templates(s, g.user.id), builtin=list(core.BUILTIN_FIELDS),
                           amount_field=core.AMOUNT_FIELD)

    @app.post("/api/templates")
    @login_required()
    def create_template():
        t = core.validate_template(json_body())
        with db.session() as s:
            return jsonify(template=store.save_template(s, g.user.id, None, t["name"], t["subject"], t["body"])), 201

    @app.put("/api/templates/<int:template_id>")
    @login_required()
    def update_template(template_id):
        t = core.validate_template(json_body())
        with db.session() as s:
            return jsonify(template=store.save_template(s, g.user.id, template_id, t["name"], t["subject"], t["body"]))

    @app.delete("/api/templates/<int:template_id>")
    @login_required()
    def delete_template(template_id):
        with db.session() as s:
            store.delete_template(s, g.user.id, template_id)
        return jsonify(ok=True)

    # --- Envío -----------------------------------------------------------------------------------

    def amount_text(cents):
        return None if cents is None else core.format_amount(cents)

    def parse_request(s):
        data = json_body()
        period = core.parse_period(data.get("month"), data.get("year"))
        template = store.get_template(s, g.user.id, data.get("template_id"))
        if not template:
            raise core.ValidationError("Elija una plantilla. La seleccionada no existe o se ha eliminado.")
        items = data.get("recipients")
        if not isinstance(items, list) or not items:
            raise core.ValidationError("Seleccione al menos un cliente.")
        if len(items) > core.MAX_CLIENTS:
            raise core.ValidationError(f"No se pueden enviar más de {core.MAX_CLIENTS} correos en una tanda.")
        ids = [it.get("client_id") if isinstance(it, dict) else None for it in items]
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids) or len(set(ids)) != len(ids):
            raise core.ValidationError("Selección de clientes no válida.")
        saved = store.get_clients(s, g.user.id, ids)
        fields = core.template_fields(template.subject, template.body)
        recipients, errors = [], {}
        for cid, item in zip(ids, items):
            c = saved.get(cid)
            if not c:
                errors[cid] = {"_": "Este cliente ya no existe. Actualice la lista."}
                continue
            values, amount, errs = core.validate_fields(fields, item.get("fields"))
            if errs:
                errors[cid] = errs
            else:
                recipients.append(core.Client(c.name, c.email, amount, values, cid))
        return data, period, template, recipients, errors

    def describe_conflicts(conflicts):
        return [{"email": c["email"], "name": c["name"], "status": c["status"],
                 "status_label": STATUS_LABELS[c["status"]],
                 "attempted_at": c["attempted_at"].isoformat(sep=" ") if c["attempted_at"] else None,
                 "batch_id": c["batch_id"], "amount": amount_text(c["amount_cents"]),
                 "resendable": c["status"] == "accepted"} for c in conflicts]

    @app.post("/api/preview")
    @login_required()
    def preview():
        with db.session() as s:
            _, period, template, recipients, errors = parse_request(s)
            has_amount = core.AMOUNT_FIELD in core.template_fields(template.subject, template.body)
            total = sum(r.amount_cents or 0 for r in recipients)
            resp = {"valid": not errors, "errors": {str(k): v for k, v in errors.items()},
                    "summary": {"rows": len(recipients) + len(errors), "valid_count": len(recipients),
                                "error_count": len(errors), "has_amount": has_amount,
                                "total": core.format_amount(total) if has_amount else None,
                                "period_label": period.label, "period_key": period.key,
                                "template_name": template.name,
                                "template_updated_at": store.template_version(template)}}
            if not errors:
                resp["conflicts"] = describe_conflicts(
                    store.find_conflicts(s, g.user.id, period.key, template.comm_type, [r.email_key for r in recipients]))
                resp["recipients"] = [{"name": r.name, "email": r.email, "amount": amount_text(r.amount_cents)}
                                      for r in recipients]
                first = recipients[0]
                values = {"nombre": first.name, "periodo": period.label, **first.fields}
                subject, body = core.render_template(template.subject, template.body, values)
                resp["sample"] = {"to": first.email, "from": f"{g.user.name} <{g.user.email}>",
                                  "subject": subject, "body": body}
        return jsonify(resp)

    @app.post("/api/send")
    @login_required()
    def send():
        with db.session() as s:
            data, period, template, recipients, errors = parse_request(s)
            if errors:
                return jsonify(error="Corrija los errores de los clientes seleccionados antes de enviar."), 400
            if data.get("confirm") is not True:
                return jsonify(error="Falta la confirmación del envío."), 400
            if data.get("template_updated_at") != store.template_version(template):
                return jsonify(error="La plantilla se ha modificado desde la revisión. Vuelva a revisar el envío."), 409
            resend_ack = data.get("resend_ack") or []
            if not isinstance(resend_ack, list) or not all(isinstance(x, str) for x in resend_ack):
                return jsonify(error="Datos no válidos."), 400
            u = s.get(User, g.user.id)
            if not u.mailbox_password_enc:
                return jsonify(error="Conecte primero su buzón de correo en «Mi cuenta»."), 409
            if u.mailbox_error:
                return jsonify(error=u.mailbox_error), 409
            if store.active_batch_id(s, u.id):
                return jsonify(error="Ya tiene una tanda enviándose. Espere a que termine."), 409
            try:
                b = store.create_batch(s, u, period.key, template, recipients, resend_ack, mailer.name)
            except store.DuplicateError as e:
                return jsonify(error=str(e), conflicts=describe_conflicts(e.conflicts)), 409
            store.audit(s, u.id, "tanda_creada", json.dumps({"tanda": b.id, "correos": len(recipients)}),
                        ip=client_ip())
            return jsonify(batch_id=b.id), 202

    def batch_json(b, recips):
        counts = {k: 0 for k in STATUS_LABELS}
        out = []
        for r in recips:
            counts[r.status] += 1
            out.append({"uid": r.uid, "name": r.name, "email": r.email, "amount": amount_text(r.amount_cents),
                        "status": r.status, "status_label": STATUS_LABELS[r.status],
                        "attempted_at": r.attempted_at.isoformat(sep=" ") if r.attempted_at else None,
                        "error": r.error})
        return {"id": b.id, "status": b.status, "period_label": core.Period.from_key(b.period).label,
                "finished": b.status in ("completed", "completed_with_errors"), "counts": counts,
                "total": len(recips), "recipients": out, "sender": b.sender, "template_name": b.template_name,
                "note": b.note}

    @app.get("/api/batches/<int:batch_id>")
    @login_required()
    def batch(batch_id):
        with db.session() as s:
            found = store.get_batch(s, batch_id, None if g.user.is_admin else g.user.id)
            if not found:
                raise store.NotFound()
            return jsonify(batch_json(*found))

    # --- Historial ------------------------------------------------------------------------------------

    def history_rows(owner_id):
        period_key = None
        if request.args.get("year") and request.args.get("month"):
            period_key = core.parse_period(request.args["month"], request.args["year"]).key
        st = request.args.get("status") or None
        if st and st not in STATUS_LABELS:
            raise core.ValidationError("Estado no válido.")
        with db.session() as s:
            rows = store.history(s, owner_id, period_key, st)
            return [{"uid": r.uid, "batch_id": b.id, "name": r.name, "email": r.email,
                     "amount": amount_text(r.amount_cents), "period_label": core.Period.from_key(r.period).label,
                     "status": r.status, "status_label": STATUS_LABELS[r.status],
                     "attempted_at": r.attempted_at.isoformat(sep=" ") if r.attempted_at else None,
                     "batch_created_at": b.created_at.isoformat(sep=" "), "error": r.error,
                     "resolution": r.resolution, "sender": b.sender, "template_name": b.template_name,
                     "owner_name": owner_name, "own": r.owner_id == g.user.id}
                    for r, b, owner_name in rows]

    @app.get("/api/history")
    @login_required()
    def history():
        return jsonify(rows=history_rows(g.user.id))

    @app.post("/api/recipients/<uid>/resolve")
    @login_required()
    def resolve(uid):
        data = json_body()
        if not isinstance(data.get("sent"), bool):
            raise core.ValidationError("Indique si el mensaje se envió o no.")
        with db.session() as s:
            if not store.resolve_uncertain(s, g.user.id, uid, data["sent"]):
                return jsonify(error="El registro no existe o ya no está pendiente de revisión."), 409
        return jsonify(ok=True)

    # --- Administración ------------------------------------------------------------------------------

    def user_json(u):
        return {"id": u.id, "name": u.name, "email": u.email, "role": u.role, "active": u.active,
                "totp_enabled": u.totp_enabled, "must_change_password": u.must_change_password,
                "mailbox": "error" if u.mailbox_error else ("ok" if u.mailbox_password_enc else "missing"),
                "locked": bool(u.locked_until and u.locked_until > now()),
                "last_login_at": u.last_login_at.isoformat(sep=" ") if u.last_login_at else None}

    @app.get("/api/admin/users")
    @login_required(admin=True)
    def admin_users():
        with db.session() as s:
            users = s.scalars(select(User).order_by(func.lower(User.name))).all()
            return jsonify(users=[user_json(u) for u in users])

    def validate_user_fields(data, creating):
        name = core.normalize_name(data.get("name"))
        role = data.get("role", "worker")
        if role not in ("admin", "worker"):
            raise core.ValidationError("Rol no válido.")
        email = None
        if creating:
            email = core.normalize_email(data.get("email")).lower()
            if not email.endswith("@" + config.mail_domain):
                raise core.ValidationError(f"El correo debe ser de @{config.mail_domain}.")
        return name, email, role

    @app.post("/api/admin/users")
    @login_required(admin=True)
    def admin_create_user():
        name, email, role = validate_user_fields(json_body(), True)
        temp = security.temporary_password()
        with db.session() as s:
            if s.scalar(select(User.id).where(func.lower(User.email) == email)):
                raise store.ConflictError(f"Ya existe un usuario con el correo {email}.")
            u = User(name=name, email=email, role=role, password_hash=security.hash_password(temp),
                     must_change_password=True)
            s.add(u)
            s.flush()
            store.seed_default_template(s, u.id)
            store.audit(s, g.user.id, "usuario_creado", json.dumps({"usuario": u.id}), ip=client_ip())
            return jsonify(user=user_json(u), temporary_password=temp), 201

    def other_admins(s, user_id):
        return s.scalar(select(func.count()).select_from(User)
                        .where(User.role == "admin", User.active.is_(True), User.id != user_id))

    @app.put("/api/admin/users/<int:user_id>")
    @login_required(admin=True)
    def admin_update_user(user_id):
        data = json_body()
        name, _, role = validate_user_fields(data, False)
        active = data.get("active", True)
        if not isinstance(active, bool):
            raise core.ValidationError("Datos no válidos.")
        with db.session() as s:
            u = s.get(User, user_id)
            if not u:
                raise store.NotFound()
            losing_admin = u.role == "admin" and u.active and (role != "admin" or not active)
            if losing_admin and not other_admins(s, u.id):
                raise store.ConflictError("Debe quedar al menos un administrador activo.")
            if not active and u.active:
                # Al desactivar: se cierran sus sesiones y se borra la contraseña de su buzón.
                u.session_version += 1
                u.mailbox_password_enc, u.mailbox_verified_at = None, None
            u.name, u.role, u.active = name, role, active
            store.audit(s, g.user.id, "usuario_modificado",
                        json.dumps({"usuario": u.id, "rol": role, "activo": active}), ip=client_ip())
            return jsonify(user=user_json(u))

    @app.post("/api/admin/users/<int:user_id>/reset-password")
    @login_required(admin=True)
    def admin_reset_password(user_id):
        temp = security.temporary_password()
        with db.session() as s:
            u = s.get(User, user_id)
            if not u:
                raise store.NotFound()
            u.password_hash, u.must_change_password = security.hash_password(temp), True
            u.session_version += 1
            u.failed_logins, u.locked_until = 0, None
            store.audit(s, g.user.id, "contrasena_restablecida", json.dumps({"usuario": u.id}), ip=client_ip())
        return jsonify(temporary_password=temp)

    @app.post("/api/admin/users/<int:user_id>/reset-2fa")
    @login_required(admin=True)
    def admin_reset_2fa(user_id):
        with db.session() as s:
            u = s.get(User, user_id)
            if not u:
                raise store.NotFound()
            u.totp_secret_enc, u.totp_enabled = None, False
            u.session_version += 1
            store.audit(s, g.user.id, "2fa_restablecido", json.dumps({"usuario": u.id}), ip=client_ip())
        return jsonify(ok=True)

    def admin_owner_filter():
        raw = request.args.get("user_id")
        if not raw:
            return None
        if not raw.isdigit():
            raise core.ValidationError("Usuario no válido.")
        return int(raw)

    @app.get("/api/admin/history")
    @login_required(admin=True)
    def admin_history():
        return jsonify(rows=history_rows(admin_owner_filter()))

    @app.get("/api/admin/clients")
    @login_required(admin=True)
    def admin_clients():
        owner = admin_owner_filter()
        with db.session() as s:
            q = select(Client, User.name).join(User, User.id == Client.owner_id)
            if owner:
                q = q.where(Client.owner_id == owner)
            rows = s.execute(q.order_by(func.lower(User.name), func.lower(Client.name))).all()
            return jsonify(clients=[{**store.client_dict(c), "owner_name": n} for c, n in rows])

    @app.get("/api/admin/templates")
    @login_required(admin=True)
    def admin_templates():
        owner = admin_owner_filter()
        with db.session() as s:
            q = select(Template, User.name).join(User, User.id == Template.owner_id).where(Template.archived.is_(False))
            if owner:
                q = q.where(Template.owner_id == owner)
            rows = s.execute(q.order_by(func.lower(User.name), Template.name_key)).all()
            return jsonify(templates=[{**store.template_dict(t), "owner_name": n} for t, n in rows])

    @app.get("/api/admin/audit")
    @login_required(admin=True)
    def admin_audit():
        with db.session() as s:
            rows = s.execute(select(AuditEntry, User.name).outerjoin(User, User.id == AuditEntry.user_id)
                             .order_by(AuditEntry.id.desc()).limit(300)).all()
            return jsonify(entries=[{"at": e.created_at.isoformat(sep=" "), "user": n, "action": e.action,
                                     "detail": e.detail, "ip": e.ip} for e, n in rows])

    return app


def wsgi():
    """Punto de entrada para gunicorn: `gunicorn 'agweb.app:wsgi()'`."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app(*build_services())
