"""Tareas de administración desde la línea de comandos.

  python -m agweb.manage generar-claves
      Muestra valores nuevos para AGW_SECRET_KEY y AGW_DATA_KEY.
  python -m agweb.manage crear-admin --email joaquin@agasesor.com --nombre "Joaquín Moreno"
      Crea un administrador y muestra su contraseña provisional.
  python -m agweb.manage restablecer --email inma@agasesor.com
      Contraseña provisional nueva y verificación en dos pasos desde cero (por si se pierde el móvil).
  python -m agweb.manage probar-buzon --email joaquin@agasesor.com --para mi.correo@gmail.com
      Prueba real contra el servidor de correo: conexión, carpeta «Enviados» y un correo de prueba.
      No necesita base de datos ni claves; la contraseña se pide y no se guarda.
"""

import argparse
import getpass
import secrets
import sys

from sqlalchemy import func, select

from . import core, security, store
from .models import User


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m agweb.manage")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("generar-claves")
    p = sub.add_parser("crear-admin")
    p.add_argument("--email", required=True)
    p.add_argument("--nombre", required=True)
    p = sub.add_parser("restablecer")
    p.add_argument("--email", required=True)
    p = sub.add_parser("probar-buzon")
    p.add_argument("--email", required=True, help="Buzón desde el que se envía")
    p.add_argument("--para", required=True, help="Dirección propia que recibirá la prueba")
    p.add_argument("--nombre", default="AG Asesores", help="Nombre del remitente")
    p.add_argument("--servidor", default=None, help="Servidor de correo (por defecto, el de Dinahosting)")
    p.add_argument("--puerto", type=int, default=None, help="465 (SSL, por defecto) o 587 (STARTTLS)")
    args = parser.parse_args(argv)

    if args.cmd == "probar-buzon":
        return probar_buzon(args)

    if args.cmd == "generar-claves":
        print(f"AGW_SECRET_KEY={secrets.token_urlsafe(48)}")
        print(f"AGW_DATA_KEY={security.Cipher.generate_key()}")
        return 0

    from .app import build_services
    config, db, _, _ = build_services()
    email = core.normalize_email(args.email).lower()
    temp = security.temporary_password()
    with db.session() as s:
        user = s.scalar(select(User).where(func.lower(User.email) == email))
        if args.cmd == "crear-admin":
            if user:
                print(f"Ya existe un usuario con el correo {email}.", file=sys.stderr)
                return 1
            if not email.endswith("@" + config.mail_domain):
                print(f"El correo debe ser de @{config.mail_domain}.", file=sys.stderr)
                return 1
            user = User(name=core.normalize_name(args.nombre), email=email, role="admin",
                        password_hash=security.hash_password(temp), must_change_password=True)
            s.add(user)
            s.flush()
            store.seed_default_template(s, user.id)
            store.audit(s, user.id, "usuario_creado", "desde la línea de comandos")
        else:
            if not user:
                print(f"No existe ningún usuario con el correo {email}.", file=sys.stderr)
                return 1
            user.password_hash, user.must_change_password = security.hash_password(temp), True
            user.totp_secret_enc, user.totp_enabled = None, False
            user.failed_logins, user.locked_until = 0, None
            user.session_version += 1
            store.audit(s, user.id, "acceso_restablecido", "desde la línea de comandos")
    print(f"Usuario: {email}")
    print(f"Contraseña provisional: {temp}")
    print("Al entrar tendrá que cambiarla y activar la verificación en dos pasos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())


def probar_buzon(args):
    """Prueba paso a paso el envío real, igual que lo hará la aplicación."""
    from .config import Config
    from .mailer import MailboxError, SendFailed, SmtpMailer, TemporaryFailure, detect_sent_folder

    cfg = Config.from_env()
    host = args.servidor or cfg.smtp_host
    port = args.puerto or cfg.smtp_port
    try:
        email = core.normalize_email(args.email).lower()
        to = core.normalize_email(args.para)
    except core.ValidationError as e:
        print(f"Dirección no válida: {e}", file=sys.stderr)
        return 1
    password = getpass.getpass(f"Contraseña del buzón {email} (no se guarda): ")
    mailer = SmtpMailer(host, port, args.servidor or cfg.imap_host, cfg.imap_port)
    print(f"\nServidor: {host} · envío por el puerto {port}, buzón por el {cfg.imap_port}\n")

    def fail(step, e):
        print(f"  ✗ {step}: {getattr(e, 'message', e)}")
        if isinstance(e, MailboxError) and e.auth:
            print("    → Revise la dirección y la contraseña (la misma que usa en Outlook o en el webmail).")
        elif isinstance(e, MailboxError):
            print("    → No se pudo conectar. Si está en una red que bloquea el puerto, pruebe con --puerto 587.")
        return 1

    print("1. Conexión con el servidor de envío (SMTP)…")
    try:
        with mailer._smtp(email, password):
            pass
    except MailboxError as e:
        return fail("Envío", e)
    print("  ✓ El servidor acepta la dirección y la contraseña.")

    print("2. Conexión con el buzón (IMAP) y carpeta de enviados…")
    folder = None
    try:
        with mailer._imap(email, password) as imap:
            folder = detect_sent_folder(imap)
    except MailboxError as e:
        fail("Buzón", e)
        print("    (El envío puede funcionar igualmente, pero sin copia en «Enviados».)")
    else:
        print(f"  ✓ Carpeta de enviados: {folder}" if folder else "  ! No se encontró la carpeta de enviados.")

    print(f"3. Envío de un correo de prueba a {to}…")
    body = ("Este es un correo de prueba de la aplicación de envío de correos de AG Asesores.\n\n"
            "Si lo ha recibido, el envío desde este buzón funciona correctamente.\n")
    try:
        with mailer.session(email, password, folder) as session:
            result = session.send(args.nombre, to, "Prueba de envío — AG Asesores", body)
    except (MailboxError, SendFailed, TemporaryFailure) as e:
        return fail("Envío", e)
    print(f"  ✓ El servidor aceptó el correo ({result['message_id']}).")
    if result.get("note"):
        print(f"  ! {result['note']}")
    elif folder:
        print(f"  ✓ Copia guardada en «{folder}».")
    print(f"""
Siguiente comprobación (manual):
  - Que el correo ha llegado a {to} y NO está en spam.
  - Que aparece en «Enviados» de {email} (Outlook o webmail).
  - Si {to} es de Gmail: abra el correo → ⋮ → «Mostrar original» y mire SPF, DKIM y DMARC.""")
    return 0

