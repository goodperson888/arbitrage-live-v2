"""Live execution policy; deliberately separate from the shared 1U signal probe."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_FLOOR

from .common import Rejected, dec
from .pricing import fee_per_share

VERSION = 1
ORDER_TYPE = "FOK"
DEFAULT_USAGE_PCT = "80"


def policy(config):
    if config.get("executionPolicyVersion", VERSION) != VERSION:
        raise Rejected("未知实盘执行规则版本，禁止新增订单")
    usage = dec(config.get("maxDepthUsagePct", DEFAULT_USAGE_PCT), minimum=1, maximum=100)
    return dict(version=VERSION, orderType=ORDER_TYPE, depthScope="all_asks_within_cap",
                maxDepthUsagePct=str(usage), feeIncluded=True)


def evaluate(levels, budget, cap, fee, config):
    """Fee-inclusive capacity across every eligible ask; prices above cap never count.

    This is additional execution headroom, not a smaller order or a change to the
    shared probe/decide. Decimal calculations retain precision at the boundary.
    """
    settings = policy(config)
    budget, cap = dec(budget, minimum="0.01"), dec(cap)
    rate, exponent = dec(fee["rate"]), dec(fee["exponent"])
    capacity, count = D(0), 0
    for raw_price, raw_size in levels:
        price, size = dec(raw_price), dec(raw_size)
        if not (0 < price <= cap and size > 0):
            continue
        size = size.quantize(D(".01"), rounding=ROUND_FLOOR)
        if not size:
            continue
        capacity += size * (price + fee_per_share(price, rate, exponent))
        count += 1
    maximum = dec(settings["maxDepthUsagePct"])
    required = budget * 100 / maximum
    allowed = capacity * maximum >= budget * 100
    result = dict(settings, allowed=allowed, budget=str(budget), cap=str(cap),
                  availableBudget=str(capacity), requiredBudget=str(required), eligibleLevels=count,
                  usagePct=str(budget * 100 / capacity) if capacity else None)
    result["message"] = (
        f"限价{cap}内{count}档累计可承接{capacity:.4f}U（含费）；"
        f"本单{budget}U，占用上限{maximum}%，需至少{required:.4f}U；"
        + ("余量通过，FOK整单成交或零成交" if allowed else "盘口余量不足，不签名、不发送")
    )
    return result


def require(levels, budget, cap, fee, config):
    result = evaluate(levels, budget, cap, fee, config)
    if not result["allowed"]:
        raise Rejected(result["message"])
    return result


def migrate(store, state):
    """Add policy/config hashes once; keep all old order and audit evidence intact."""
    from .core import run_config_hash

    if state.get("executionPolicyVersion") == VERSION:
        return
    if state.get("executionPolicyVersion") is not None:
        raise Rejected("未知已保存执行规则版本，不能自动重置")
    configs = [state["config"], *(i["config"] for i in state["instances"].values())]
    for config in configs:
        config.setdefault("maxDepthUsagePct", DEFAULT_USAGE_PCT)
        config.setdefault("executionPolicyVersion", VERSION)
        policy(config)
    for inst in state["instances"].values():
        previous = inst["configHash"]
        inst["configHash"] = run_config_hash(state["bundles"][inst["contentHash"]], inst["config"])
        store.event("EXECUTION_CONFIG_MIGRATED", instanceId=inst["id"], previousConfigHash=previous,
                    configHash=inst["configHash"], policy=policy(inst["config"]),
                    cycleId=inst["account"]["cycleId"], preservedOrders=True)
    state["executionPolicyVersion"] = VERSION
    store.event("EXECUTION_POLICY_MIGRATED", policy=policy(state["config"]), mode="observe")
