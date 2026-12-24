# telaius-mcp over HTTP in a container, with the SIM7600G-H passed through from the host.
# See "Docker" in README.md; docker-compose.example.yml has the devices and volumes.
FROM python:3.13-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

# Debian's dialout group (gid 20) owns the modem's tty and cdc-wdm nodes, as on the host.
RUN useradd --create-home --uid 1000 --groups dialout telaius \
 && mkdir -p /config /data/calls /data/messages \
 && chown -R telaius:telaius /data

WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir -e '.[mcp]'

ENV TELAIUS_CONFIG=/config/telaius.toml \
    TELAIUS_ENV_FILE=/config/.env \
    TELAIUS_CALLS_DIR=/data/calls \
    TELAIUS_MESSAGES_DIR=/data/messages \
    TELAIUS_RUNTIME_DIR=/tmp/telaius \
    TELAIUS_TRANSPORT=tty \
    TELAIUS_MCP_HOST=0.0.0.0 \
    TELAIUS_MCP_PORT=8787 \
    PYTHONUNBUFFERED=1

USER telaius
VOLUME ["/data/calls", "/data/messages"]
EXPOSE 8787
CMD ["telaius-mcp", "--http"]
