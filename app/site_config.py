# -*- coding: utf-8 -*-
"""执行宝 v1.1.0 · 站点设置(OEM 雏形)

- 配置存 app/data/site_config.json(UTF-8 无 BOM)
- 律师品牌信息(姓名/电话/微信/律所/报告副标题/二维码)+ 数据源 provider 切换
- 读取规则:有配置用配置,无配置回落示例律师默认值(保证默认配置下 E2E/冒烟断言全绿)
- API key 永不回显完整值,只给 masked 后 4 位
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from runtime_paths import runtime_data_dir
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
DATA_DIR = runtime_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "site_config.json"
ENV_PATH = ROOT.parent / ".env"
ENV_BAK_PATH = ROOT.parent / ".env.bak"
QR_PATH = ROOT / "static" / "assets" / "qr_current.jpg"
PAYMENT_QR_PATH = ROOT / "static" / "assets" / "payment_qr_current.jpg"

# 默认值 = 现有硬编码示例律师信息(回落保证:测试断言在默认配置下全绿)
DEFAULTS: dict[str, str] = {
    "lawyer_name": "示例律师",
    "lawyer_phone": "13800000000",
    "lawyer_wechat": "your_wechat_id",
    "lawyer_firm": "示例律师事务所",
    "report_subtitle": "执行案件 / 拒执罪 / 财产线索分析",
    "report_brand": "",  # 空 = 由律所名推导 "{firm} · 执行宝"
    "qr_url": "/static/assets/wechat-qr.jpg",
    "payment_qr_url": "",
    "provider": "",  # 空 = 用策略文件 provider_default
    "consult_slot_capacity": "6",
}

# 允许写入配置的 key(防任意键注入)
EDITABLE_KEYS = set(DEFAULTS.keys())

# 数据源选项(A6)
PROVIDERS = ("jinghai_rest", "qcc_mcp", "seed_mock")

# 允许通过后台写入 .env 的 key 白名单(A6,其他 key 一律拒)
ENV_KEY_WHITELIST = ("QCC_TOKEN", "JINGXIAN_APP_ID", "JINGXIAN_API_SECRET", "JH_MCP_TOKEN")

# 对外展示 key 状态的 key 列表
KEY_STATUS_KEYS = ("QCC_TOKEN", "JINGXIAN_APP_ID", "JINGXIAN_API_SECRET", "JH_MCP_TOKEN", "ZHXB_ADMIN_TOKEN")


def _read_file_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_bytes().decode("utf-8-sig", errors="replace"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_config() -> dict:
    """合并默认值 + 文件配置(每次都读盘,后台改了立刻生效)"""
    cfg = dict(DEFAULTS)
    for k, v in _read_file_config().items():
        if k in EDITABLE_KEYS and v is not None:
            cfg[k] = str(v)
    return cfg


def get_public_config() -> dict:
    """公开可读的品牌字段(无 token 也可读,给静态页 OEM 替换用;绝不含 key/provider 内部信息)"""
    cfg = get_config()
    return {
        "lawyer_name": cfg["lawyer_name"],
        "lawyer_phone": cfg["lawyer_phone"],
        "lawyer_wechat": cfg["lawyer_wechat"],
        "lawyer_firm": cfg["lawyer_firm"],
        "report_subtitle": cfg["report_subtitle"],
        "report_brand": cfg["report_brand"] or f"{cfg['lawyer_firm']} · 执行宝",
        "qr_url": cfg["qr_url"],
        "payment_qr_url": cfg["payment_qr_url"],
    }


def save_config(patch: dict) -> dict:
    """白名单键写入 site_config.json,返回合并后的完整配置"""
    current = _read_file_config()
    for k, v in (patch or {}).items():
        if k not in EDITABLE_KEYS:
            continue
        if k == "provider" and v not in ("",) + PROVIDERS:
            raise ValueError(f"provider 必须是 {PROVIDERS} 之一或空字符串")
        if v is None or str(v) == "":
            current.pop(k, None)  # 空 = 回落默认
        else:
            current[k] = str(v)[:200]
    CONFIG_PATH.write_bytes(json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"))
    return get_config()


def get_active_provider() -> str:
    """A6:provider 优先级 = site_config.json > 策略文件 provider_default > jinghai_rest"""
    cfg_provider = get_config().get("provider", "")
    if cfg_provider in PROVIDERS:
        return cfg_provider
    try:
        from policy_loader import load_policy
        yaml_default = (load_policy().get("global") or {}).get("provider_default", "")
        if yaml_default in PROVIDERS:
            return yaml_default
    except Exception:
        pass
    return "jinghai_rest"


def mask_secret(value: str) -> str:
    """只给掩码后 4 位,永不回显完整 key"""
    v = (value or "").strip()
    if not v:
        return ""
    return "****" + v[-4:] if len(v) >= 4 else "****"


def _parse_env_file() -> dict[str, str]:
    """与 main.py 同款 .env 解析(不回显值,仅内部用)"""
    vals: dict[str, str] = {}
    if not ENV_PATH.exists():
        return vals
    try:
        for line in ENV_PATH.read_bytes().decode("utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if " #" in v:
                v = v.split(" #", 1)[0].rstrip()
            vals[k.strip()] = v
    except Exception:
        pass
    return vals


def get_key_status() -> dict[str, dict]:
    """A6:每个 key 只显示 已配置/未配置 + 掩码后 4 位(环境变量优先,与运行时一致)"""
    file_vals = _parse_env_file()
    out: dict[str, dict] = {}
    for k in KEY_STATUS_KEYS:
        v = (os.environ.get(k) or file_vals.get(k) or "").strip()
        upper = v.upper()
        if not v:
            state = "missing"
        elif upper.startswith(("YOUR_", "CHANGE_ME", "PLACEHOLDER")):
            state = "placeholder"
        else:
            state = "configured"
        out[k] = {
            "configured": state == "configured",
            "state": state,
            "masked": mask_secret(v) if state == "configured" else "",
        }
    return out


def write_env_key(key: str, value: str) -> dict:
    """A6:写 .env 指定行(写前备份 .env.bak);只允许白名单 key。返回掩码状态,不回显 value。"""
    key = (key or "").strip()
    value = (value or "").strip()
    if key not in ENV_KEY_WHITELIST:
        raise ValueError(f"key 不在白名单:{key};允许:{list(ENV_KEY_WHITELIST)}")
    if not value:
        raise ValueError("value 不能为空(如需清空请手工编辑 .env)")
    if ENV_PATH.exists():
        shutil.copyfile(ENV_PATH, ENV_BAK_PATH)
    lines: list[str] = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_bytes().decode("utf-8-sig", errors="replace").splitlines()
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k == key:
                new_lines.append(f"{key}={value}")
                replaced = True
                continue
        new_lines.append(line)
    if not replaced:
        new_lines.append(f"{key}={value}")
    ENV_PATH.write_bytes(("\n".join(new_lines) + "\n").encode("utf-8"))
    os.environ[key] = value  # 运行时立刻生效
    return {"key": key, "configured": True, "masked": mask_secret(value), "backup": str(ENV_BAK_PATH.name)}


def save_qr_image(content: bytes, filename: str) -> dict:
    """A5:律师二维码上传,限 2MB jpg/png,存 app/static/assets/qr_current.jpg"""
    if not content:
        raise ValueError("文件为空")
    if len(content) > 2 * 1024 * 1024:
        raise ValueError("图片超过 2MB 上限")
    is_jpg = content[:2] == b"\xff\xd8"
    is_png = content[:4] == b"\x89PNG"
    if not (is_jpg or is_png):
        raise ValueError("只支持 jpg/png(按文件头校验)")
    QR_PATH.parent.mkdir(parents=True, exist_ok=True)
    QR_PATH.write_bytes(content)
    save_config({"qr_url": "/static/assets/qr_current.jpg"})
    return {"ok": True, "qr_url": "/static/assets/qr_current.jpg", "size": len(content)}


def save_payment_qr_image(content: bytes, filename: str) -> dict:
    """保存收款二维码，与律师微信二维码严格分开。"""
    if not content:
        raise ValueError("文件为空")
    if len(content) > 2 * 1024 * 1024:
        raise ValueError("图片超过 2MB 上限")
    is_jpg = content[:2] == b"\xff\xd8"
    is_png = content[:4] == b"\x89PNG"
    if not (is_jpg or is_png):
        raise ValueError("只支持 jpg/png(按文件头校验)")
    PAYMENT_QR_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAYMENT_QR_PATH.write_bytes(content)
    save_config({"payment_qr_url": "/static/assets/payment_qr_current.jpg"})
    return {"ok": True, "payment_qr_url": "/static/assets/payment_qr_current.jpg", "size": len(content)}
