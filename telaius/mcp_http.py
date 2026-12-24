"""`telaius-mcp --http`: the MCP server over Streamable HTTP, behind a bearer token.

The token comes from TELAIUS_MCP_TOKEN in the environment or the .env file; without one the HTTP
server does not start. Every HTTP request must carry `Authorization: Bearer <token>`, otherwise it
gets 401 before it reaches the MCP layer. The token is never logged.
"""
import hmac
import json
import logging

from telaius.config import env_value

TOKEN_ENV = "TELAIUS_MCP_TOKEN"
MIN_TOKEN_LENGTH = 32
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
PATH = "/mcp"

log = logging.getLogger("telaius.mcp")


class TokenError(ValueError):
    pass


def load_token():
    token = env_value(TOKEN_ENV)
    if not token:
        raise TokenError(f"{TOKEN_ENV} is not set (environment or .env file); "
                         "the HTTP transport does not start without a bearer token")
    if len(token) < MIN_TOKEN_LENGTH or any(c.isspace() or not c.isprintable() for c in token):
        raise TokenError(f"{TOKEN_ENV} must be at least {MIN_TOKEN_LENGTH} printable characters without spaces, "
                         "e.g. the output of `openssl rand -hex 32`")
    return token


class BearerAuth:
    """ASGI middleware: HTTP and WebSocket requests without the right bearer token get 401."""

    def __init__(self, app, token):
        self.app = app
        self._token = token.encode()

    def _authorized(self, scope):
        values = [value for name, value in scope.get("headers", ()) if name.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, credentials = values[0].partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(credentials.strip(), self._token)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not self._authorized(scope):
            log.warning("refused an unauthorized %s %s from %s", scope.get("method", scope["type"]),
                        scope.get("path"), (scope.get("client") or ("?",))[0])
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = json.dumps({"error": "unauthorized"}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode()),
                                    (b"www-authenticate", b'Bearer realm="telaius"')]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def app(server, token, host=DEFAULT_HOST):
    return BearerAuth(server.streamable_http_app(streamable_http_path=PATH, host=host), token)


async def serve(server, token, host, port):
    import uvicorn

    config = uvicorn.Config(app(server, token, host), host=host, port=port, log_config=None)
    log.info("telaius-mcp listens on http://%s:%d%s", host, port, PATH)
    await uvicorn.Server(config).serve()
