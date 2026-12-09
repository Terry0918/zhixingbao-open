"""
执行宝 v0.7.32 · 策略加载器(任务书 §2 启动加载)
- 启动时读 config/API_COST_POLICY_v1.yaml
- 文件缺失/格式错/未知数据集 → 启动失败
- max_live_calls_per_user_action=10
- automatic_retry=0
- auto_fallback=false
- 前台详情 false
- smoke test 每次最多 1 个 live call
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    print("[policy_loader] WARNING: PyYAML not installed, using stub loader (deny-all)", file=sys.stderr)
    yaml = None

# 策略文件位置(任务书 §1.2:与 main.py 同级 config/)
ROOT = Path(__file__).resolve().parent.parent
POLICY_FILE = ROOT / "config" / "API_COST_POLICY_v1.yaml"

# 任务书 §2 + config 文件 fail_closed_when_policy_missing: True
# 启动时若读不到,直接 raise(让 main.py 退出)
_CACHED_POLICY: dict = None


class PolicyLoadError(Exception):
    """策略加载失败 = 启动失败"""
    pass


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        raise PolicyLoadError(
            f"策略文件缺失: {path}\n"
            f"任务书 §2 严令:fail_closed_when_policy_missing=true,启动必须失败"
        )
    if yaml is None:
        # 兜底:没 PyYAML,用最小 YAML 解析(只支持 key: value + 嵌套)
        return _minimal_yaml_load(path.read_text(encoding="utf-8"))
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise PolicyLoadError(f"策略文件根必须是 dict,实际 {type(data).__name__}")
    return data


def _minimal_yaml_load(text: str) -> dict:
    """极简 YAML 解析兜底(只支持本项目用到的 key: value 格式)"""
    out: dict = {}
    stack = [out]
    indents = [0]
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if indent == 0 and ":" in stripped:
            k, _, v = stripped.partition(":")
            v = v.strip().strip('"').strip("'")
            if v == "":
                new = {}
                out[k] = new
                stack = [new]
                indents = [0]
            else:
                # 简单类型
                if v.lower() in ("true", "false"):
                    out[k] = v.lower() == "true"
                elif v.startswith("[") and v.endswith("]"):
                    inner = v[1:-1].strip()
                    out[k] = [s.strip().strip('"').strip("'") for s in inner.split(",") if s.strip()]
                else:
                    try:
                        out[k] = int(v)
                    except ValueError:
                        try:
                            out[k] = float(v)
                        except ValueError:
                            out[k] = v
    return out


def load_policy(force: bool = False) -> dict:
    """任务书 §2:启动时调一次,失败 raise PolicyLoadError"""
    global _CACHED_POLICY
    if _CACHED_POLICY is not None and not force:
        return _CACHED_POLICY
    policy = _load_yaml(POLICY_FILE)
    _validate(policy)
    _CACHED_POLICY = policy
    return policy


def _validate(p: dict) -> None:
    """任务书 §2:关键字段必须在 + 值要合理"""
    required_top = ["version", "global", "free_confirmation", "subject_lock",
                    "cache", "front_report", "tiers", "detail_research", "ledger", "error_codes"]
    for k in required_top:
        if k not in p:
            raise PolicyLoadError(f"策略文件缺顶层字段: {k}")

    g = p["global"]
    if g.get("max_live_calls_per_user_action", 0) > 10:
        raise PolicyLoadError(f"max_live_calls_per_user_action={g['max_live_calls_per_user_action']} 超过任务书 §2 限定的 10")
    if g.get("automatic_retry", 0) != 0:
        raise PolicyLoadError(f"automatic_retry={g['automatic_retry']},任务书 §2 严令必须 = 0")
    if g.get("auto_fallback") is not False:
        raise PolicyLoadError(f"auto_fallback={g.get('auto_fallback')},任务书 §2 严令必须 = false")
    if g.get("fail_closed_when_policy_missing") is not True:
        raise PolicyLoadError("fail_closed_when_policy_missing 必须 = true")

    fr = p["front_report"]
    if "record_detail" in fr.get("forbidden_dataset_kinds", []):
        pass  # OK
    else:
        raise PolicyLoadError("front_report.forbidden_dataset_kinds 必须含 record_detail")

    if p["detail_research"].get("channel") != "lawyer_admin_only":
        raise PolicyLoadError("detail_research.channel 必须 = lawyer_admin_only")


# ---------- 任务书 §2 便捷查询 ----------
def get_provider_default() -> str:
    """v1.1.0 A6:provider 优先级 = site_config.json(后台设置) > 策略文件 provider_default"""
    try:
        from site_config import get_config, PROVIDERS
        cfg_p = get_config().get("provider", "")
        if cfg_p in PROVIDERS:
            return cfg_p
    except Exception:
        pass
    return (load_policy().get("global") or {}).get("provider_default", "jinghai_rest")


def get_max_live_calls() -> int:
    return load_policy()["global"]["max_live_calls_per_user_action"]


def get_max_live_calls_per_test_run() -> int:
    return load_policy()["global"].get("max_live_calls_per_test_run", 1)


def get_snapshot_ttl_days() -> int:
    return load_policy()["cache"]["snapshot_ttl_days"]


def get_front_allowed_kinds() -> list:
    return load_policy()["front_report"]["allowed_dataset_kinds"]


def get_front_forbidden_kinds() -> list:
    return load_policy()["front_report"]["forbidden_dataset_kinds"]


def get_tier_budget_points(tier: str) -> int:
    p = load_policy()
    t = p["tiers"].get(tier)
    if not t:
        return 0
    return t.get("provider_budget_points", 0)


def is_dataset_kind_allowed(tier: str, dataset_kind: str) -> bool:
    """闸 3:套餐白名单"""
    p = load_policy()
    t = p["tiers"].get(tier, {})
    allowed = set(t.get("allowed_dataset_kinds", []))
    return dataset_kind in allowed


def get_error_codes() -> list:
    return load_policy()["error_codes"]


if __name__ == "__main__":
    # 单独跑这个文件测试加载
    try:
        p = load_policy(force=True)
        print(f"[policy_loader] OK version={p.get('version')} effective_date={p.get('effective_date')}")
        print(f"[policy_loader] max_live_calls={get_max_live_calls()} ttl_days={get_snapshot_ttl_days()}")
        print(f"[policy_loader] front allowed={get_front_allowed_kinds()}")
        print(f"[policy_loader] error_codes={len(get_error_codes())} 个")
    except PolicyLoadError as e:
        print(f"[policy_loader] FAIL: {e}", file=sys.stderr)
        sys.exit(2)
