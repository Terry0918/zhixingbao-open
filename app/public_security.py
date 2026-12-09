# -*- coding: utf-8 -*-
"""Reject unknown production hosts and hide operational routes from public hosts."""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from deployment_config import DeploymentSettings


PUBLIC_BLOCKED_EXACT = frozenset({
    "/docs", "/openapi.json", "/admin", "/admin.html",
    "/admin/console.html", "/static/admin.html",
})
PUBLIC_BLOCKED_PREFIXES = ("/api/admin",)


class PublicSecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, settings: DeploymentSettings):
        super().__init__(app)
        self.settings = settings

    async def dispatch(self, request, call_next):
        host = request.headers.get("host", "").split(":", 1)[0].strip().lower()
        path = request.url.path.rstrip("/") or "/"
        if self.settings.production and host not in self.settings.allowed_hosts:
            return JSONResponse({"detail": "invalid host"}, status_code=400)

        is_public = host in self.settings.public_hosts and host not in self.settings.admin_hosts
        blocked = path in PUBLIC_BLOCKED_EXACT or any(
            path == prefix or path.startswith(prefix + "/")
            for prefix in PUBLIC_BLOCKED_PREFIXES
        )
        if is_public and blocked:
            return JSONResponse({"detail": "not found"}, status_code=404)
        return await call_next(request)
