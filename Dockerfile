# vectozero: the Vecto CLI (https://github.com/damt-xyz/vecto, Apache-2.0) behind a small HTTP API.
FROM python:3.13-slim

ARG VECTO_VERSION=0.4.4
ARG VECTO_SHA256=44794dfa0e78a69feca692822b63a4553f91ae90e59e9df5722fe3b5f2f4ed7e

LABEL org.opencontainers.image.title="vectozero" \
      org.opencontainers.image.description="Vecto logo tracer (PNG/JPG/WEBP -> SVG) as an HTTP service with automatic tuning" \
      org.opencontainers.image.source="https://github.com/bytecode-zero/vectozero-docker" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && curl -fsSL -o /usr/local/bin/vecto "https://github.com/damt-xyz/vecto/releases/download/v${VECTO_VERSION}/vecto-${VECTO_VERSION}-linux-x64" \
 && echo "${VECTO_SHA256}  /usr/local/bin/vecto" | sha256sum -c - \
 && chmod 0755 /usr/local/bin/vecto \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY server.py /app/server.py

# Works with a read-only root filesystem: everything written goes to /tmp (mount a tmpfs there).
ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 \
    DOTNET_BUNDLE_EXTRACT_BASE_DIR=/tmp \
    PORT=8080

USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4).status==200 else 1)"
CMD ["python", "-I", "/app/server.py"]
