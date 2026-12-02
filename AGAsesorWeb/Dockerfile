FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY agweb ./agweb

# Sin privilegios de administrador dentro del contenedor.
RUN useradd --create-home --uid 1000 agweb
USER agweb

EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "3", "--access-logfile", "-", "agweb.app:wsgi()"]
