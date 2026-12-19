"""Account continuity and explicit adjudication of historical rejections.

No keys, signatures, IO or strategy transitions are stored here. Missing remote
orders never prove zero fill. Legacy text can only nominate an operator review.
"""

import re
from dataclasses import dataclass
from decimal import Decimal as D

from . import fok_receipt
from .common import Rejected, dec, digest

VERSION = 2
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
    return dict(version=1, fingerprint=digest(dict(chainId=137, maker=maker.lower(), signer=signer.lower())))


@dataclass(frozen=True)
class AccountProof:
    # Only owner is stored at account level. The wire identity is for orders only.
    owner: dict
    wire: dict | None
    maker: str
    signer_type: int | None


def account_proof(maker, owner):
    from polymarket._internal.wallet import signature_type_for, try_classify_wallet_type
    from polymarket.clients.secure import get_environment_config
    from polymarket.environments import PRODUCTION

    config = get_environment_config(PRODUCTION)
    if config.chain_id != 137 or not identity(maker, owner):
        raise Rejected("无法核验原交易钱包与签名账户，请检查本机凭据")
    # classify_account falls back to SESSION_KEY for arbitrary pairs. Only a
    # locally derived OWNER wallet is valid proof for recovering old orders.
    kind = try_classify_wallet_type(signer=owner, wallet=maker, config=config.wallet_derivation)
    typ = signature_type_for(kind) if kind else None
    wire = identity(maker, maker if typ == 3 else owner) if kind else None
    return AccountProof(identity(maker, owner), wire, maker.lower(), typ)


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


def require_same_account(state, candidate, *, reviewed_order=None):
    orders, positions = obligations(state)
    if reviewed_order is not None:
        orders.append(reviewed_order)
    external = state["wallet"].get("externalOrders")
    if not orders and not positions and not external:
        return False
    required = orders + [state["orders"].get(p.get("orderId"), {}) for p in positions]
    missing = "存在未决订单或未结算持仓，不能更换交易账户。原账户证据不完整，保持冻结"
    mismatch = "只能恢复原签名账户及原交易钱包。"
    if not candidate or (external and not state.get("accountIdentity")):
        raise Rejected(missing)
    for order in required:
        recorded = order_identity(order)
        if not recorded:
            raise Rejected(missing)
        prepared = order.get("prepared") or {}
        maker = prepared.get("maker")
        if maker and (not isinstance(maker, str) or maker.lower() != candidate.maker):
            raise RecoveryError("wallet_mismatch", mismatch + "交易钱包与未结订单不同，请填写原 Polymarket 官网交易钱包地址")
        if not candidate.wire or recorded != candidate.wire:
            raise RecoveryError("signer_mismatch", mismatch + "无法核验原签名账户，请检查登录该钱包的 OKX 等 EVM 账户是否选对")
        if "orderSignerType" in prepared and prepared["orderSignerType"] != candidate.signer_type:
            raise RecoveryError("signer_type_conflict", mismatch + "订单签名类型冲突，保持冻结，请核验原账本")
    if external and (not candidate.wire or state["accountIdentity"] != candidate.owner):
        raise RecoveryError("external_account_mismatch", mismatch + "外部挂单的原账户与当前账户不一致，保持冻结")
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


def _redacted_fok_v2(order):
    # v2 discarded the original hash before persistence. Only nominate this
    # exact historical shape for review. The mask alone proves nothing.
    receipt = order.get('receipt')
    label = fok_receipt.LABELS['conflict']
    return (order.get('receiptPolicyVersion') == 2
            and order.get('reason') == f'FOK 未整单成交提示，{label}，保持UNKNOWN，禁止自动重试'
            and receipt == dict(version=2, reason='conflict', message=label, responses=1,
                                format='json', httpStatus=400, bytes=161, otherFields=0, fokMessage=True,
                                body={'error': fok_receipt.MESSAGE, 'orderID': '[已隐藏]'})
            and not order.get('pendingSettlementIds') and not order.get('rejectionReference'))


def _redacted_503_v3(order):
    # This lossy signature can only nominate the incident for operator review.
    # It cannot establish the original error code, nor prove zero execution.
    label = fok_receipt.LABELS['unsupported']
    return (order.get('receiptPolicyVersion') == 3
            and order.get('reason') == f'{label}，保持UNKNOWN，禁止自动重试'
            and order.get('receipt') == dict(version=3, reason='unsupported', message=label, responses=1,
                format='json', httpStatus=503, bytes=122, otherFields=1,
                body={'code': '[已隐藏]', 'error': '[已隐藏] orders and [已隐藏]'},
                extra=[{'field': '[其他字段]', 'type': 'number'}])
            and not order.get('pendingSettlementIds') and not order.get('rejectionReference'))


def legacy_candidate(state, order):
    reason = order.get("reason", "")
    if order.get('status') != 'UNKNOWN' or not isinstance(reason, str):
        return None
    old_manual = (reason == fok_receipt.OLD_AMBIGUOUS and order.get('manualTest') is True
                  and order.get('receiptPolicyVersion') == 1 and 'receipt' not in order)
    old_fok = _redacted_fok_v2(order)
    old_503 = _redacted_503_v3(order)
    masked = old_manual or old_fok or old_503
    if not masked and not reason.startswith(PREFIX):
        return None
    if masked or reason == PREFIX + fok_receipt.MESSAGE:
        execution = order.get('execution') or {}
        prepared = order.get('prepared') or {}
        market = order.get('market') or {}
        side = order.get('side')
        if (('receiptPolicyVersion' in order and not masked) or side not in ('UP', 'DOWN') or not market.get('conditionId') or not order.get('tokenId')
                or market.get('tokenByOutcome', {}).get(side) != order['tokenId']
                or not identity(prepared.get('maker'), prepared.get('signer'))
                or order.get('legacyRejectionReview') or order.get('rejectionEvidence')
                or order.get('rejectionCode') or order.get('transactionsHashes') or order.get('transactionHashes')
                or any(not re.fullmatch(r'[1-9][0-9]{0,24}', str(prepared.get(k)))
                       or prepared.get(k) != execution.get(k) for k in ('makerAmount', 'takerAmount'))
                or execution.get('rules', {}).get('orderType') != 'FOK'
                or execution.get('rules', {}).get('side') != 'BUY'):
            return None
        result = dict(kind='fok_not_filled', principal=str(D(prepared['makerAmount'])/1000000),
                      shares=str(D(prepared['takerAmount'])/1000000), market=market['conditionId'],
                      token=order['tokenId'], side=side)
        if masked:
            # Missing or masked response: never release on a failed or empty query alone.
            end = market.get('endUs')
            signed = identity(prepared.get('maker'), prepared.get('signer'))
            if (not signed or order.get('accountIdentity') != signed or type(end) is not int
                    or type(order.get('createdUs')) is not int or not 0 < order['createdUs'] < end
                    or (old_manual and (order.get('nominalAmount') != '1' or order.get('attempt') != 1
                        or order.get('retryContext') or order.get('retryOf')
                        or order.get('cycleId') != 'manual-' + str(order.get('id'))))
                    or (order.get('reconciliation') or {}).get('code') == 'conflicting_activity'):
                return None
            kind = 'manual_v1' if old_manual else 'masked_503' if old_503 else 'fok_not_filled'
            result.update(kind=kind, afterUs=end, orderFingerprint=digest(dict(
                key=order['id'], prepared=prepared, market=market, execution=execution,
                created=order['createdUs'], reserve=order.get('reserve'), budget=order.get('budget'))))
    else:
        result = minimum_message(reason[len(PREFIX):])
    if order.get("reviewConflict") or not result or order.get("remoteId") or order.get("tradeIds") or order.get("integrityIssue"):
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


def review_label(candidate):
    if candidate.get('kind') == 'masked_503':
        return '旧版503'
    if candidate.get('kind') == 'manual_v1':
        return '旧版试单'
    return '历史FOK拒单' if candidate.get('kind') == 'fok_not_filled' else '历史金额拒单'


def review_confirmation(candidate):
    if candidate.get('kind') == 'masked_503':
        return fok_receipt.POST_REVIEW
    if candidate.get('kind') == 'manual_v1':
        return fok_receipt.REVIEW
    return fok_receipt.CONFIRMATION if candidate.get('kind') == 'fok_not_filled' else CONFIRMATION


def account_view(state, credentials):
    orders, positions = obligations(state)
    pending = bool(orders or positions or state["wallet"].get("externalOrders"))
    missing = not credentials or not all(credentials.values())
    message = ("先在设置中填写原签名私钥和原官网交易钱包，点击“仅恢复已有API”，再核对订单；只能恢复同一账户，冻结不会因此解除。"
               if pending and missing else "请先点击只读余额或订单核对；原账户连通后自动核对未决订单。缺少远端ID或旧拒单证据不足时，按每笔说明处理。"
               if pending else "没有未决订单或未结算持仓。")
    return dict(version=VERSION, sameAccountRequired=pending, needsCredentials=pending and missing,
                unresolvedOrders=len(orders), openPositions=len(positions), message=message)
