"""Admin protection without auth: Origin / Sec-Fetch-Site / Host checks and response headers.

Browsers always send `Origin` on cross-site POSTs and `Sec-Fetch-Site` on every request;
curl, TestClient and the container healthcheck send neither, so they pass.
"""

from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
SAFE_FETCH_SITES = {"same-origin", "none"}
LOCAL_ORIGINS = ("http://127.0.0.1:8000", "http://localhost:8000")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "testserver")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
FORBIDDEN_TEXT = "Запрос отклонён: он пришёл с другого сайта. Откройте админку по её адресу."


def allowed_origins(settings) -> set[str]:
    """Origins allowed to change data: ADMIN_URL (scheme://host[:port]) and the local ones."""
    result = set(LOCAL_ORIGINS)
    parts = urlsplit(settings.admin_url)
    if parts.scheme and parts.netloc:
        result.add(f"{parts.scheme}://{parts.netloc}")
    return result


def allowed_hosts(settings) -> list[str]:
    """Host names (without port) the app answers to."""
    hosts = list(LOCAL_HOSTS)
    host = urlsplit(settings.admin_url).hostname
    if host and host not in hosts:
        hosts.insert(0, host)
    return hosts


class OriginCheckMiddleware(BaseHTTPMiddleware):
    """403 for changing requests from a foreign Origin; adds security headers to every response."""

    def __init__(self, app, settings=None):
        super().__init__(app)
        if settings is None:
            from core.config import get_settings

            settings = get_settings()
        self.origins = allowed_origins(settings)

    def _foreign(self, request) -> bool:
        if request.method in SAFE_METHODS:
            return False
        origin = request.headers.get("origin")
        if origin is not None:
            return origin not in self.origins
        site = request.headers.get("sec-fetch-site")
        return site is not None and site not in SAFE_FETCH_SITES

    async def dispatch(self, request, call_next):
        if self._foreign(request):
            response = PlainTextResponse(FORBIDDEN_TEXT, status_code=403)
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response
