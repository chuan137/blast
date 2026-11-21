# Dashboard/API only; /embed is forwarded to an embed service (--embed-url), so no model here.
FROM python:3.12-slim
ENV PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1 BLAST_HOME=/data PYTHONPATH=/app
WORKDIR /app
RUN pip install numpy
COPY pyproject.toml README.md ./
COPY blast ./blast
RUN pip install --no-deps .
EXPOSE 8765
VOLUME /data
HEALTHCHECK --interval=15s --timeout=5s --start-period=90s \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/health')"
# --host 0.0.0.0 is needed inside a container; compose publishes on 127.0.0.1 only (no auth).
# --no-agents: planner/reviewer/implementer need the host's `claude` CLI and repos.
ENTRYPOINT ["blast-server", "--host", "0.0.0.0", "--no-agents"]
