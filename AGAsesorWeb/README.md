# AG Asesores — Envío de correos a clientes (versión web)

Aplicación web privada para que cada trabajador de AG Asesores envíe correos personalizados a sus
clientes desde **su propio buzón** de agasesor.com (Dinahosting), con plantillas, control de
duplicados e historial. El administrador gestiona los usuarios y supervisa todo el despacho.

La versión de escritorio (`../AGAsesorCuotas/`, con Outlook clásico) sigue siendo independiente.

## Cómo funciona

| Pieza | Qué hace |
|---|---|
| `agweb/app.py` | Web (Flask): acceso, sesiones, API de clientes, plantillas, envíos, cuenta y administración |
| `agweb/worker.py` | Proceso de envío en segundo plano: toma las tandas en cola y las envía a ritmo prudente |
| `agweb/mailer.py` | Envío por SMTP (puerto 465, SSL) y copia en «Enviados» por IMAP (993) |
| `agweb/store.py` | Acceso a datos, **siempre filtrado por el trabajador** propietario |
| `agweb/core.py` | Lógica compartida con la versión de escritorio: importes, periodos, plantillas con campos |
| `agweb/security.py` | Contraseñas (Argon2), verificación en dos pasos (TOTP) y cifrado de secretos (Fernet) |
| `agweb/models.py` | Modelo de datos (SQLAlchemy): PostgreSQL en producción, SQLite en desarrollo |

### Usuarios y datos
- **Trabajador:** sus clientes, sus plantillas, su historial. Envía desde su buzón.
- **Administrador:** lo mismo para sí, más la pestaña *Administración*: alta y baja de usuarios,
  contraseñas provisionales, restablecer la verificación en dos pasos, y supervisión de envíos,
  clientes y plantillas de todos, y registro de actividad.

### Acceso
1. El administrador da de alta al trabajador y le entrega en persona una **contraseña provisional**.
2. En el primer acceso el trabajador la cambia y activa la **verificación en dos pasos** con una app
   del móvil (Google o Microsoft Authenticator).
3. En «Mi cuenta» conecta su **buzón** con la contraseña de su correo; la aplicación la prueba contra
   el servidor y la guarda **cifrada**.

Bloqueo de 15 minutos tras 5 intentos fallidos; la sesión caduca tras 8 horas de inactividad.
Restablecer la contraseña, desactivar al usuario o cambiar la contraseña cierra sus otras sesiones.

### Envío
- Al confirmar, la tanda queda **en cola** y la envía el proceso `worker` aunque se cierre el navegador.
- Cada destinatario se marca «Enviándose» **antes** de hablar con el servidor. Si el proceso se
  reinicia, ese destinatario pasa a «No confirmado» y los pendientes continúan.
- Estados: *Enviado* (el servidor lo aceptó), *Error* (seguro que no salió; se puede reenviar),
  *No confirmado* (pudo salir; revisar «Enviados» y resolverlo en el Historial).
- Límite del proveedor o servidor caído: la tanda **se pausa 10 minutos** y continúa sola (hasta 6 veces).
- Contraseña del buzón rechazada: la tanda se detiene, los no enviados quedan como *Error* y se avisa
  al trabajador para que la actualice.
- Duplicados: la misma plantilla no se envía dos veces al mismo cliente en el mismo periodo sin
  confirmarlo expresamente.

## Desarrollo

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q          # pruebas (SQLite)
# contra PostgreSQL:
AGW_TEST_DATABASE_URL=postgresql+psycopg://usuario:clave@localhost/agweb_test .venv/bin/python -m pytest -q
```

Arrancar en modo simulado (no envía nada):

```bash
eval "$(.venv/bin/python -m agweb.manage generar-claves | sed 's/^/export /')"
export AGW_SIMULATE=1 AGW_SECURE_COOKIES=0 AGW_DATABASE_URL=sqlite:///instance/dev.db
.venv/bin/python -m agweb.manage crear-admin --email joaquin@agasesor.com --nombre "Joaquín Moreno"
.venv/bin/gunicorn -b 127.0.0.1:8800 'agweb.app:wsgi()' &   # web en http://127.0.0.1:8800
.venv/bin/python -m agweb.worker                              # proceso de envío
```

En modo simulado, la contraseña de buzón `incorrecta` simula un rechazo, y las direcciones
`...+error@`, `...+incierto@`, `...+caido@` y `...+espera@` simulan los distintos fallos.

## Puesta en producción

Servidor Linux en la UE con Docker:

```bash
cp .env.example .env        # rellenar; claves con: python -m agweb.manage generar-claves
docker compose up -d
docker compose exec web python -m agweb.manage crear-admin --email joaquin@agasesor.com --nombre "Joaquín Moreno"
```

- `correos.agasesor.com` debe apuntar (registro A en el DNS de Dinahosting) a la IP del servidor;
  Caddy obtiene el certificado HTTPS automáticamente.
- **Guardar `AGW_DATA_KEY` también fuera del servidor.** Sin ella no se pueden descifrar las contraseñas
  de buzón ni la verificación en dos pasos (habría que volver a configurarlas).
- Copia diaria de la base de datos en `./copias` (30 días). Sincronizarla con un almacenamiento externo.
- Si alguien pierde el móvil: el administrador pulsa «Restablecer 2 pasos», o desde el servidor
  `docker compose exec web python -m agweb.manage restablecer --email ...`.

### Pendiente antes de la puesta en marcha
- Confirmar con Dinahosting el **límite de envío por hora** y ajustar `AGW_SEND_PER_MINUTE`.
- Revisar **SPF**, activar **DKIM** y añadir **DMARC** en el DNS de agasesor.com.
- Primera prueba real con un buzón del despacho, enviando a direcciones propias.
