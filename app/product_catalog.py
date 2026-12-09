from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class ProductSku:
    code: str
    name: str
    price_fen: int
    report_plan: str | None
    consult_minutes: int
    entitlements: frozenset[str]
    list_price_fen: int | None = None


@dataclass(frozen=True)
class UpgradeQuote:
    target_sku: str
    catalog_version: str
    list_price_fen: int
    credited_fen: int
    payable_fen: int
    credit_order_ids: tuple[str, ...]
    entitlements: frozenset[str]


class ProductAlreadyOwnedError(ValueError):
    pass


V1_CATALOG = MappingProxyType({
    "basic": ProductSku(
        "basic", "49元·单主体线索初筛", 4900, "basic", 0,
        frozenset({"identity:view", "report:basic"}),
    ),
    "pro": ProductSku(
        "pro", "99元·增强财产分析", 9900, "pro", 0,
        frozenset({"identity:view", "report:basic", "report:pro"}),
    ),
    "lawyer_consult": ProductSku(
        "lawyer_consult", "399元·律师诉讼策略咨询", 39900, "pro", 120,
        frozenset({
            "identity:view", "report:basic", "report:pro",
            "consult:120m", "strategy:checklist",
        }),
    ),
})


V2_CATALOG = MappingProxyType({
    "name_free": ProductSku(
        "name_free", "0元·公司核验卡", 0, None, 0,
        frozenset({"name:view", "identity:view"}),
    ),
    "identity_1": ProductSku(
        "identity_1", "1元·初步报告", 100, "initial", 0,
        frozenset({"name:view", "identity:view", "report:initial"}),
    ),
    "screening_9": ProductSku(
        "screening_9", "9元·详细报告", 900, "basic", 0,
        frozenset({"name:view", "identity:view", "report:initial", "report:basic"}),
    ),
    "full_49": ProductSku(
        "full_49", "49元·完整执行分析报告", 4900, "pro", 0,
        frozenset({"name:view", "identity:view", "report:initial", "report:basic", "report:pro"}),
        list_price_fen=9900,
    ),
    "interpret_99": ProductSku(
        "interpret_99", "99元·15分钟律师解读", 9900, "pro", 15,
        frozenset({
            "name:view", "identity:view", "report:basic", "report:pro",
            "consult:15m",
        }),
    ),
    "interpret_89": ProductSku(
        "interpret_89", "89元·律师协助解读报告", 8900, "pro", 15,
        frozenset({
            "name:view", "identity:view", "report:initial", "report:basic", "report:pro",
            "consult:15m",
        }),
    ),
    "strategy_399": ProductSku(
        "strategy_399", "399元·诉讼策略咨询", 39900, "pro", 120,
        frozenset({
            "name:view", "identity:view", "report:initial", "report:basic", "report:pro",
            "consult:120m", "strategy:checklist",
        }),
    ),
})


LEGACY_SKUS = frozenset({"interpret_99"})


def active_catalog_version() -> str:
    version = os.environ.get("ZHXB_PRICING_CATALOG", "v1").strip().lower() or "v1"
    if version not in {"v1", "v2"}:
        raise ValueError("ZHXB_PRICING_CATALOG 只能是 v1 或 v2")
    return version


def get_catalog(version: str | None = None) -> Mapping[str, ProductSku]:
    selected = (version or active_catalog_version()).strip().lower()
    if selected == "v1":
        return V1_CATALOG
    if selected == "v2":
        return V2_CATALOG
    raise ValueError("商品目录版本只能是 v1 或 v2")


def get_sku(code: str, version: str | None = None) -> ProductSku:
    catalog = get_catalog(version)
    if code not in catalog:
        raise KeyError(code)
    return catalog[code]


def entitlements_for_sku(code: str, version: str | None = None) -> frozenset[str]:
    return get_sku(code, version).entitlements


def _promotion_time(name: str) -> datetime | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
    return parsed


def full_49_promotion_active(*, now: datetime | None = None) -> bool:
    start = _promotion_time("ZHXB_FULL_49_PROMO_START")
    end = _promotion_time("ZHXB_FULL_49_PROMO_END")
    if not start or not end or end < start:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return start.astimezone(timezone.utc) <= current.astimezone(timezone.utc) <= end.astimezone(timezone.utc)


def public_catalog_items(
    version: str | None = None,
    *,
    now: datetime | None = None,
) -> list[dict]:
    selected = version or active_catalog_version()
    promotion_active = selected == "v2" and full_49_promotion_active(now=now)
    items = []
    for key, product in get_catalog(selected).items():
        if key in LEGACY_SKUS:
            continue
        display_list_price = (
            product.list_price_fen
            if key == "full_49" and promotion_active and product.list_price_fen
            else None
        )
        items.append({
            "key": key,
            "name": product.name,
            "price_fen": product.price_fen,
            "report_plan": product.report_plan,
            "consult_minutes": product.consult_minutes,
            "entitlements": sorted(product.entitlements),
            "display_list_price_fen": display_list_price,
            "promotion_active": bool(display_list_price),
        })
    return items


def _legacy_sku(plan: str) -> str:
    return {
        "basic": "screening_9",
        "pro": "interpret_99",
        "lawyer_consult": "strategy_399",
    }.get(plan, plan)


def _fen(value: object) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return int(round(float(value) * 100))


def normalize_order_product(order: Mapping[str, object]) -> dict:
    result = dict(order)
    catalog_version = str(result.get("catalog_version") or "v1")
    sku = str(result.get("sku") or _legacy_sku(str(result.get("plan") or "")))
    if sku in V2_CATALOG:
        product = V2_CATALOG[sku]
    elif sku in V1_CATALOG:
        product = V1_CATALOG[sku]
    else:
        product = ProductSku(sku, sku, _fen(result.get("price")), None, 0, frozenset())
    paid_fen = int(result.get("paid_fen") or 0)
    if not paid_fen and result.get("status") == "paid" and not result.get("non_revenue"):
        paid_fen = int(result.get("payable_fen") or 0) or _fen(result.get("price"))
    result.update({
        "sku": sku,
        "catalog_version": catalog_version,
        "list_price_fen": int(result.get("list_price_fen") or product.price_fen),
        "paid_fen": paid_fen,
        "entitlements": sorted(product.entitlements),
    })
    return result


def _credit_for_order(order: Mapping[str, object]) -> int:
    if order.get("status") != "paid" or order.get("refunded_at"):
        return 0
    if order.get("non_revenue"):
        return max(0, int(order.get("credit_value_fen") or 0))
    normalized = normalize_order_product(order)
    return max(0, int(normalized.get("paid_fen") or 0))


def quote_upgrade(
    case_id: str,
    target_sku: str,
    orders: Mapping[str, Mapping[str, object]],
    *,
    catalog_version: str | None = None,
) -> UpgradeQuote:
    version = catalog_version or active_catalog_version()
    target = get_sku(target_sku, version)
    for order in orders.values():
        if order.get("case_id") != case_id or order.get("status") != "paid" or order.get("refunded_at"):
            continue
        normalized = normalize_order_product(order)
        owned_sku = str(normalized.get("sku") or "")
        owned_version = "v2" if owned_sku in V2_CATALOG else "v1"
        try:
            owned_entitlements = entitlements_for_sku(owned_sku, owned_version)
        except KeyError:
            continue
        if target.entitlements.issubset(owned_entitlements):
            raise ProductAlreadyOwnedError(target_sku)
    eligible = []
    for key, order in orders.items():
        if order.get("case_id") != case_id:
            continue
        credit = _credit_for_order(order)
        if credit <= 0:
            continue
        eligible.append((str(order.get("order_id") or key), credit))
    eligible.sort(key=lambda item: item[0])
    total_credit = sum(credit for _, credit in eligible)
    credited = min(target.price_fen, total_credit)
    return UpgradeQuote(
        target_sku=target_sku,
        catalog_version=version,
        list_price_fen=target.price_fen,
        credited_fen=credited,
        payable_fen=target.price_fen - credited,
        credit_order_ids=tuple(order_id for order_id, _ in eligible),
        entitlements=target.entitlements,
    )
