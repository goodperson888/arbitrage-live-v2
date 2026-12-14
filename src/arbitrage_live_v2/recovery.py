"""Account continuity and explicit adjudication of old amount rejections.

No keys, signatures, IO or strategy transitions are stored here. Missing remote
orders never prove zero fill. Legacy text can only nominate an operator review.
"""

import re
from decimal import Decimal as D

from .common import Rejected, dec, digest

VERSION = 1
OPEN = {"INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED"}
CONFIRMATION = "确认平台无此单成交，复核历史金额拒单"
PREFIX = "平台HTTP拒绝，须按UNKNOWN核对；"


class RecoveryError(Rejected):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def identity(maker, signer):
    if not all(isinstance(v, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", v) for v in (maker, signer)):
        return None
    return dict(version=VERSION, fingerprint=digest(dict(chainId=137, maker=maker.lower(), signer=signer.lower())))


def order_identity(order):
    prepared = order.get("prepared") or {}
    signed = identity(prepared.get("maker"), prepared.get("signer"))
    saved = order.get("accountIdentity")
    if saved and signed and saved != signed:
        raise Rejected("订单账户指纹与签名记录冲突，保持冻结，请核验原账本")
    return signed or saved


def obligations(state):
    return ([o for o in state["orders"].values() if o["status"] in OPEN],
            [p for p in state["positions"].values() if p["status"] == "OPEN"])


def require_same_account(state, candidate):
    orders, positions = obligations(state)
    external = state["wallet"].get("externalOrders")
    if not orders and not positions and not external:
        return False
    required = [order_identity(o) for o in orders]
    required += [order_identity(state["orders"].get(p.get("orderId"), {})) for p in positions]
    if external:
        required.append(state.get("accountIdentity"))
    if not candidate or not required or any(v is None for v in required):
        raise Rejected("存在未决订单或未结算持仓，不能更换交易账户；原账户证据不完整，无法确认同一账户，保持冻结")
    if any(v != candidate for v in required):
        raise Rejected("存在未决订单或未结算持仓，不能更换交易账户；只能恢复原签名账户及原交易钱包")
    return True


def minimum_message(message):
    if not isinstance(message, str) or len(message) > 240:
        return None
    match = re.fullmatch(
        r"invalid amount for a marketable BUY order \(\$(\d+(?:\.\d+)?)\), min size: (\d+(?:\.\d+)?)",
        message.strip(),
    )
    if not match or not 0 < D(match[1]) < D(match[2]):
        return None
    return dict(principal=match[1], minimumPrincipal=match[2])


def legacy_candidate(state, order):
    reason = order.get("reason", "")
    if order.get("status") != "UNKNOWN" or not reason.startswith(PREFIX):
        return None
    result = minimum_message(reason[len(PREFIX):])
    if not result or order.get("remoteId") or order.get("tradeIds") or order.get("integrityIssue"):
        return None
    try:
        prepared = order.get("prepared") or {}
        if (prepared.get("orderType") != "FOK" or not order_identity(order)
                or dec(prepared.get("makerAmount"), minimum=1) / 1000000 != D(result["principal"])
                or dec(order.get("confirmedCost", "0")) or dec(order.get("confirmedQuantity", "0"))
                or dec(order.get("reserve", "0")) != dec(order["budget"], minimum=".01")
                or any(f.get("orderId") == order["id"] for f in state["fills"].values())
                or any(p.get("orderId") == order["id"] for p in state["positions"].values())):
            return None
    except (Rejected, KeyError, TypeError):
        return None
    return dict(version=VERSION, **result, automaticRelease=False, requiresOperatorConfirmation=True)


def account_view(state, credentials):
    orders, positions = obligations(state)
    pending = bool(orders or positions or state["wallet"].get("externalOrders"))
    missing = not credentials or not all(credentials.values())
    message = ("先在设置中填写原签名私钥和原官网交易钱包，点击“仅恢复已有API”，再核对订单；只能恢复同一账户，冻结不会因此解除。"
               if pending and missing else "请先点击只读余额或订单核对；原账户连通后自动核对未决订单。缺少远端ID或旧拒单证据不足时，按每笔说明处理。"
               if pending else "没有未决订单或未结算持仓。")
    return dict(version=VERSION, sameAccountRequired=pending, needsCredentials=pending and missing,
                unresolvedOrders=len(orders), openPositions=len(positions), message=message)
