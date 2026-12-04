FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ARTIFACT_ROOT=/data \
    BILLING_TMP_DIR=/tmp/artifact-billing \
    BILLING_MEM_DETAIL_LIMIT=1024

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app /app/app
COPY scripts /app/scripts
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# The artifact volume is mounted at /data; everything the app writes stays on
# that one volume so handovers are same-filesystem renames.
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/projects', timeout=4).status==200 else 1)"

ENTRYPOINT ["/app/entrypoint.sh"]
