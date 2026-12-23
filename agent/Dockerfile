# --- Étape 1 : builder — installe les dépendances dans un venv isolé
FROM python:3.12.16-slim-trixie AS builder
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --- Étape 2 : runtime — uniquement le venv et le code, exécuté en non-root
FROM python:3.12.16-slim-trixie
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY app.py rules.py ./
USER 10001
EXPOSE 8080
# --workers 1 est obligatoire, pas juste un choix de perf : la boucle de détection
# d'anomalies démarre un thread par import du module (voir app.py). Plusieurs workers
# dupliqueraient les détections et les appels LLM (coûteux, ~20s chacun).
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--timeout", "200", "--access-logfile", "-", "app:app"]
