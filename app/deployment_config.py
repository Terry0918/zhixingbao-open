# -*- coding: utf-8 -*-
"""Deployment settings for local, test, and public-host operation."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlparse


def _csv(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip().lower() for item in value.split(",") if item.strip()))


def _host_from_url(value: str) -> str:
    return (urlparse(value).hostname or "").lower() if value else ""


@dataclass(frozen=True)
class DeploymentSettings:
    environment: str
    public_hosts: frozenset[str]
    admin_hosts: frozenset[str]
    cors_origins: tuple[str, ...]

    @property
    def production(self) -> bool:
        return self.environment == "production"

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return self.public_hosts | self.admin_hosts

    @classmethod
    def from_environment(cls) -> "DeploymentSettings":
        return cls.from_mapping(os.environ)

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "DeploymentSettings":
        environment = (
            values.get("ZHXB_ENV")
            or values.get("ZHXB_DEPLOYMENT_MODE")
            or "local"
        ).strip().lower()
        if environment == "development":
            environment = "local"
        if environment not in {"local", "test", "production"}:
            raise ValueError("ZHXB_ENV 只能是 local/test/production")

        public_hosts = set(_csv(values.get("ZHXB_PUBLIC_HOSTS", "")))
        admin_hosts = set(_csv(values.get("ZHXB_ADMIN_HOSTS", "")))
        legacy_public = values.get("ZHXB_PUBLIC_HOST", "").strip().lower()
        legacy_admin = values.get("ZHXB_ADMIN_HOST", "").strip().lower()
        public_url_host = _host_from_url(values.get("ZHXB_PUBLIC_BASE_URL", ""))
        if legacy_public:
            public_hosts.add(legacy_public)
        if legacy_admin:
            admin_hosts.add(legacy_admin)
        if public_url_host and public_url_host not in {"example.cn", "example.com"}:
            public_hosts.add(public_url_host)

        origins_raw = values.get("ZHXB_CORS_ORIGINS") or values.get("ALLOWED_ORIGINS", "")
        origins = tuple(dict.fromkeys(item.strip() for item in origins_raw.split(",") if item.strip()))
        if environment != "production":
            public_hosts.update({"127.0.0.1", "localhost", "testserver"})
            admin_hosts.update({"127.0.0.1", "localhost", "testserver"})
            if not origins:
                origins = ("*",)
        elif not public_hosts or not admin_hosts:
            raise ValueError("生产模式必须配置 ZHXB_PUBLIC_HOSTS 和 ZHXB_ADMIN_HOSTS")
        elif not origins or "*" in origins:
            raise ValueError("生产模式必须配置精确的 ZHXB_CORS_ORIGINS")

        return cls(environment, frozenset(public_hosts), frozenset(admin_hosts), origins)
