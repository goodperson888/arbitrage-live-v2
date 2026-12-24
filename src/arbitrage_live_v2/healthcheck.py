"""Offline distribution check. Does not read credentials or create account clients."""

from pathlib import Path

from . import __version__
from .core import PortableCore
from .book_freshness import POLICY_VERSION
from .application_clock import ApplicationClock
from .time_sync import POLICY_VERSION as CLOCK_POLICY_VERSION, evaluate
from .readiness import VERSION as READINESS_VERSION
from .liquidity_guard import policy as execution_policy
from .store import initial_state
from .entry_status import VERSION as ENTRY_STATUS_VERSION
from .live_control import VERSION as LIVE_CONTROL_VERSION
from .feed_recovery import VERSION as RECOVERY_VERSION, PublicRecovery
from .entry_audit import VERSION as ENTRY_AUDIT_VERSION
from . import amounts
from . import recovery as account_recovery


def check():
    from .credential_bootstrap import require_sdk
    from .sdk_compat import status as sdk_status
    sdk = require_sdk()  # Select verified frozen metadata before the first SDK import.
    core = PortableCore()
    core.require()
    from .common import canonical
    core.validate(canonical(core.t121_bundle.build_bundle('T121_S147_H4')))
    static = Path(__file__).with_name("static")
    for name in ("index.html", "app.js", "style.css"):
        if not (static / name).is_file() or not (static / name).read_bytes():
            raise RuntimeError("Missing UI resource: " + name)
    # These lazy runtime imports must survive freezing, including native dependencies.
    from polymarket import SecureClient, PublicClient  # noqa: F401
    from .execution_timing import VERSION as EXECUTION_VERSION
    from polymarket._internal.actions.orders.cache import SyncOrderMetadataCache  # noqa: F401
    from websockets.asyncio.client import connect  # noqa: F401
    from eth_hash.backends.pycryptodome import keccak256
    import httpx  # noqa: F401
    from .sdk_clock import install  # noqa: F401
    from polymarket._internal.l1_auth import sign_api_key_auth  # noqa: F401
    from polymarket._internal.wallet import try_classify_wallet_type  # noqa: F401
    from polymarket._internal.actions.auth import build_l1_auth_headers  # noqa: F401

    assert len(keccak256(b"V2 offline build check")) == 32
    from polymarket.version import __version__ as sdk_version
    if sdk_version != sdk:
        raise RuntimeError("Unexpected SDK version")
    clock = ApplicationClock(wall=lambda: 1_000_000_000, monotonic_ns=lambda: 0)
    samples = [dict(source=s,status="ok",offsetLowerUs=a,offsetUpperUs=b)
               for s,a,b in (("binance",527000,731000),("clob",200000,1200000))]
    calibrated = clock.calibrate(evaluate(samples,at_us=1_000_000_000))
    if calibrated["status"] != "synced" or clock.now_us() != 1_000_629_000 or calibrated["uncertaintyUs"] != 102000:
        raise RuntimeError("Automatic application clock self-check failed")
    ticks = [0]
    recovery = PublicRecovery(monotonic=lambda: ticks[0])
    recovery.session_started()
    for _ in range(3):
        recovery.observe("binance", failure=dict(failureCode="timeout"))
    ticks[0] = 60
    if recovery.due() != "binance_transport":
        raise RuntimeError("Public connection recovery self-check failed")
    amount = amounts.plan("1", ".5", dict(rate=".07", exponent="1", tickSize=".01"))
    if amount["principal"] != "1.00" or amount["budget"] != "1.08":
        raise RuntimeError("Principal plus fee reserve self-check failed")
    return dict(
        application="arbitrage-live-v2", version=__version__, runtime=core.descriptor,
        runtimes=core.descriptors, sdk=sdk, offline=True,
        bookFreshnessPolicyVersion=POLICY_VERSION,
        clockPolicyVersion=CLOCK_POLICY_VERSION, automaticClockSelfCheck=True,
        credentialBootstrapPolicyVersion=1,
        accountRecoveryPolicyVersion=account_recovery.VERSION,
        readinessPolicyVersion=READINESS_VERSION,
        entryStatusPolicyVersion=ENTRY_STATUS_VERSION,
        entryAuditPolicyVersion=ENTRY_AUDIT_VERSION,
        amountPolicyVersion=amounts.VERSION, principalAmountSelfCheck=True,
        liveControlPolicyVersion=LIVE_CONTROL_VERSION,
        tradeReconciliationPolicyVersion=1,
        sdkMetadataPolicyVersion=1,
        publicFeedPolicyVersion=1,
        publicRecoveryPolicyVersion=RECOVERY_VERSION,
        executionTimingPolicyVersion=EXECUTION_VERSION,
        executionPolicy=execution_policy(initial_state()['config']),
        sdkMetadata=sdk_status(),
    )
