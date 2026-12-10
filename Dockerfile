FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN groupadd --gid 10001 traceforge && useradd -r -u 10001 -g traceforge traceforge && mkdir /data && chown traceforge:traceforge /data
COPY backend backend
COPY gateway gateway
COPY replay replay
COPY sdk sdk
COPY tests tests
COPY eval eval
COPY tools tools
COPY verify_restart.py collector.py ./
USER 10001:10001
EXPOSE 8868
HEALTHCHECK --interval=5s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8868/healthz',timeout=2).read()"
CMD ["python","-m","backend.app","--host","0.0.0.0","--port","8868","--db","/data/gateway.sqlite3"]
