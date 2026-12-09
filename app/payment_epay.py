from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class EpayConfig:
    enabled: bool
    api_base: str
    pid: str
    key: str
    public_base_url: str

    @property
    def configured(self) -> bool:
        return (
            self.enabled
            and _usable_secret(self.pid)
            and _usable_secret(self.key)
            and _valid_https_base(self.api_base)
            and _valid_https_base(self.public_base_url)
        )


def _truthy(value: str) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _usable_secret(value: str) -> bool:
    normalized = (value or "").strip().upper()
    return bool(normalized) and not normalized.startswith(("YOUR_", "CHANGE_ME", "PLACEHOLDER", "TEST_ONLY"))


def _valid_https_base(value: str) -> bool:
    parsed = urlparse((value or "").strip())
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username and not parsed.password


def load_config() -> EpayConfig:
    return EpayConfig(
        enabled=_truthy(os.environ.get("EPAY_ENABLED", "false")),
        api_base=(os.environ.get("EPAY_API_BASE", "https://www.ezfpy.cn") or "").rstrip("/"),
        pid=(os.environ.get("EPAY_PID", "") or "").strip(),
        key=(os.environ.get("EPAY_KEY", "") or "").strip(),
        public_base_url=(os.environ.get("ZHXB_PUBLIC_BASE_URL", "") or "").rstrip("/"),
    )


def config_status() -> str:
    config = load_config()
    if not config.enabled:
        return "disabled"
    return "configured" if config.configured else "placeholder"


def sign_parameters(params: dict[str, object], key: str) -> str:
    canonical = "&".join(
        f"{name}={params[name]}"
        for name in sorted(params)
        if name not in {"sign", "sign_type"} and params[name] not in (None, "")
    )
    return hashlib.md5((canonical + key).encode("utf-8")).hexdigest()


def verify_signature(params: dict[str, object], key: str) -> bool:
    supplied = str(params.get("sign") or "").lower()
    expected = sign_parameters(params, key)
    return len(supplied) == 32 and hmac.compare_digest(supplied, expected)


def checkout_payload(
    *,
    order_id: str,
    pay_type: str,
    name: str,
    money: str,
    config: EpayConfig,
) -> dict:
    params: dict[str, str] = {
        "pid": config.pid,
        "type": pay_type,
        "out_trade_no": order_id,
        "notify_url": f"{config.public_base_url}/api/pay/callback/epay",
        "return_url": f"{config.public_base_url}/api/pay/return/epay",
        "name": name,
        "money": money,
        "sitename": "执行宝",
        "sign_type": "MD5",
    }
    params["sign"] = sign_parameters(params, config.key)
    gateway = f"{config.api_base}/submit.php"
    return {
        "provider": "epay_v1",
        "gateway": gateway,
        "params": params,
    }
