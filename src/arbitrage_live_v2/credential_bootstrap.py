"""Explicit, off-chain CLOB L1 credential bootstrap. Never deploy or approve a wallet.

Only the two fixed official authentication endpoints are reachable here. The pinned
SDK supplies ClobAuth signing and response parsing, without SecureClient.create().
"""

from __future__ import annotations

import re

from .common import Rejected
from .sdk_compat import SdkError, require as require_sdk_version

FIELDS = ("PRIVATE_KEY", "API_KEY", "API_SECRET", "API_PASSPHRASE", "WALLET")
CONFIRMATION = "生成或恢复交易API凭据"


class BootstrapError(Rejected):
    """Only fixed application-authored messages; never wrap a provider exception."""


def validate_values(values):
    if not isinstance(values, dict) or not values or set(values) - set(FIELDS):
        raise Rejected("凭据字段无效")
    updates = {}
    for key, value in values.items():
        if not isinstance(value, str) or len(value) > 4096:
            raise Rejected("凭据格式无效")
        value = value.strip()
        if not value:
            continue
        if not value.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise Rejected("凭据格式无效")
        if key == "PRIVATE_KEY" and not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", value):
            raise Rejected("签名私钥格式无效")
        if key == "WALLET" and not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
            raise Rejected("交易钱包地址格式无效")
        updates[key] = value
    if not updates:
        raise Rejected("请填写至少一项凭据")
    return updates


def require_sdk():
    try:
        return require_sdk_version()
    except SdkError as exc:
        raise BootstrapError(str(exc)) from None


def bootstrap(values, *, mode, proxy, clock):
    """Return secrets to the host in memory only. Never return them to HTTP/UI/logs.

    create_or_recover follows SDK 0.22.0: POST once, derive only on HTTP 400.
    recover performs GET only and is also the safe manual path after a POST timeout.
    clock is checked anew before every signature/request and after the response.
    """
    from .network import BLOCKED
    if proxy == BLOCKED:
        raise BootstrapError('系统代理尚未就绪，请先检查连接设置')
    require_sdk()
    if mode not in {"create_or_recover", "recover"}:
        raise Rejected("API凭据操作无效")
    values = validate_values(values)
    if set(values) != {"PRIVATE_KEY", "WALLET"}:
        raise Rejected("请填写签名私钥和官网交易钱包地址")

    import httpx
    from eth_account import Account
    from polymarket._internal.actions.auth import build_l1_auth_headers
    from polymarket._internal.l1_auth import sign_api_key_auth
    from polymarket._internal.wallet import try_classify_wallet_type
    from polymarket.clients.secure import get_environment_config
    from polymarket.environments import PRODUCTION
    from polymarket.models.clob import ApiKeyCreds

    config = get_environment_config(PRODUCTION)
    try:
        signer = Account.from_key(values["PRIVATE_KEY"])
    except (ValueError, TypeError):
        raise BootstrapError("签名私钥无效，请使用登录Polymarket的OKX等EVM账户私钥") from None
    if try_classify_wallet_type(signer=signer.address, wallet=values["WALLET"],
                                config=config.wallet_derivation) is None:
        raise BootstrapError("交易钱包地址与签名账户不匹配；请复制Polymarket官网地址，并使用登录它的账户私钥")
    # Fail closed if upgrading the SDK changes environment defaults.
    if config.clob_url != "https://clob.polymarket.com" or config.chain_id != 137:
        raise BootstrapError("官方认证环境与已审核版本不一致")

    with httpx.Client(base_url=config.clob_url, proxy=proxy, trust_env=False,
                      follow_redirects=False, timeout=httpx.Timeout(10, connect=5)) as client:
        def request(method, path):
            timestamp = clock() // 1_000_000
            try:
                signature = sign_api_key_auth(signer, chain_id=137, timestamp=timestamp, nonce=0)
            except Exception:
                raise BootstrapError("钱包认证签名失败，请核对本地私钥") from None
            try:
                response = client.request(method, path, headers=build_l1_auth_headers(signature))
            except httpx.TimeoutException:
                if method == "POST":
                    raise BootstrapError("API创建请求超时，结果未确认；请稍后使用“仅恢复已有API”，不会自动重发") from None
                raise BootstrapError("恢复API凭据超时，请检查本地代理后重试") from None
            except httpx.HTTPError:
                if method == "POST":
                    raise BootstrapError("API创建连接中断，结果未确认；请检查代理后使用“仅恢复已有API”，不会自动重发") from None
                raise BootstrapError("API认证连接失败，请检查本地代理和网络；本次不会自动重发") from None
            clock()  # Discard results if calibration expired/changed during I/O.
            return response

        if mode == "create_or_recover":
            response = request("POST", "/auth/api-key")
            if response.status_code == 400:
                response = request("GET", "/auth/derive-api-key")
        else:
            response = request("GET", "/auth/derive-api-key")
        if response.status_code != 200:
            if mode == "recover" and response.status_code in {400, 404}:
                raise BootstrapError("未能恢复API凭据；请核对账户，首次使用可选择“生成／恢复交易API”")
            raise BootstrapError(f"API认证未通过（HTTP {response.status_code}），请核对私钥、校时、代理及平台访问条件")
        try:
            if len(response.content) > 65536:
                raise ValueError()
            creds = ApiKeyCreds.parse_response(response.json())
            result = validate_values(dict(API_KEY=creds.key, API_SECRET=creds.secret,
                                          API_PASSPHRASE=creds.passphrase))
            if len(result) != 3:
                raise ValueError()
        except Exception:
            raise BootstrapError("平台返回的API凭据不完整或格式异常，原本地凭据未修改") from None
    return dict(values, **result)
