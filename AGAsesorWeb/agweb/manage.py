"""Tareas de administración desde la línea de comandos.

  python -m agweb.manage generar-claves
      Muestra valores nuevos para AGW_SECRET_KEY y AGW_DATA_KEY.
  python -m agweb.manage crear-admin --email joaquin@agasesor.com --nombre "Joaquín Moreno"
      Crea un administrador y muestra su contraseña provisional.
  python -m agweb.manage restablecer --email inma@agasesor.com
      Contraseña provisional nueva y verificación en dos pasos desde cero (por si se pierde el móvil).
"""

import argparse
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
    args = parser.parse_args(argv)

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
