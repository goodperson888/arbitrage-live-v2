"""Instance-only timestamp adapter for polymarket-client==0.21.0.

Uses the SDK's HMAC, unsigned-order builder, typed-data signing and wallet wrapping.
Only timestamps change. No global patch, HTTP request, new key or authorization.
"""

from dataclasses import replace
from types import MethodType


def install(client, clock):
    from polymarket.clients import secure as sdk

    ctx = client._ctx

    def headers(method, path, body):
        timestamp = clock() // 1_000_000
        return {
            "POLY_ADDRESS": ctx.signer.address,
            "POLY_API_KEY": ctx.credentials.key,
            "POLY_PASSPHRASE": ctx.credentials.passphrase,
            "POLY_TIMESTAMP": str(timestamp),
            "POLY_SIGNATURE": sdk.build_hmac_signature(secret=ctx.credentials.secret,
                timestamp=timestamp, method=method, path=path, body=body),
        }

    def sign(self, draft, *, post_only):
        unsigned = replace(sdk.create_unsigned_order(draft, wallet=ctx.wallet, wallet_type=ctx.wallet_type),
                           timestamp=clock() // 1000)
        typed_data = sdk.build_order_typed_data(unsigned)
        try:
            message = ctx.signer.sign_typed_data(full_message=typed_data)
        except Exception as error:
            raise sdk.SigningError("Application-clock order signing failed") from error
        raw = message.signature.hex()
        signature = sdk.HexString(raw if raw.startswith("0x") else "0x" + raw)
        final = sdk.wrap_deposit_wallet_signature(signer=ctx.signer.address, signer_type=ctx.signer_type,
                                                  signature=sdk.build_order_signature(unsigned, signature))
        return sdk.create_signed_order(unsigned, final, post_only=post_only)

    ctx.secure_clob._header_resolver = headers
    client._sign_order = MethodType(sign, client)
