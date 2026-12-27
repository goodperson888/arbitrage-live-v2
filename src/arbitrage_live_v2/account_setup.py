"""In-memory, asynchronous account setup; contains no strategy/order logic."""

from copy import deepcopy

from . import runtime_errors
from .common import Rejected
from .credential_bootstrap import BootstrapError, CONFIRMATION, require_sdk

JOB = "credentials:wallet"


class AccountSetup:
    def __init__(self, engine):
        self.engine = engine
        self.task_id = 0
        self.status = dict(status="idle", message="填写私钥和官网交易钱包地址后，可在本机生成／恢复交易API凭据")

    def snapshot(self):
        with self.engine.lock:
            return deepcopy(self.status)

    def clock(self, generation=None):
        engine = self.engine
        sync = engine.feed.snapshot()["feed"].get("timeSync", {})
        now = engine.clock()
        basis = getattr(engine.feed, "time_basis", None)
        current = sync.get("generation", 0)
        if (sync.get("status") != "synced" or sync.get("uncertaintyUs", 1_000_001) > 500_000
                or not 0 <= now - sync.get("atUs", 0) <= 45_000_000
                or basis and current != basis.generation
                or generation is not None and current != generation):
            raise BootstrapError("应用校时尚未就绪、已过期或基准已变化；等待公开行情自动校准后重试，原凭据未修改")
        return now, current

    def start(self, data):
        allowed = {"PRIVATE_KEY", "WALLET", "mode", "confirmation"}
        if not isinstance(data, dict) or set(data) - allowed:
            raise Rejected("生成API请求字段无效，只需私钥与官网交易钱包地址")
        if data.get("confirmation") != CONFIRMATION:
            raise Rejected("请先确认本次生成／恢复操作将连接Polymarket认证接口")
        mode = data.get("mode")
        if not isinstance(mode, str) or mode not in {"create_or_recover", "recover"}:
            raise Rejected("API凭据操作无效")
        engine = self.engine
        with engine.lock:
            values = engine.transport.bootstrap_values({k: data[k] for k in ("PRIVATE_KEY", "WALLET") if k in data})
            identity = engine._identity(values)
            restoring = engine._credential_guard(engine.store.read(), identity=identity)
            if restoring and mode != "recover":
                raise Rejected("存在未决订单或未结算持仓，请选择“仅恢复已有API”；只允许恢复原账户，不创建新API")
            if engine.network_settings and engine.network_settings.problem:
                raise Rejected(engine.network_settings.problem)
            if engine.network_settings and engine.network_settings.restart_required:
                raise Rejected("代理配置已变更，请重启应用后再生成API凭据")
            if not hasattr(type(engine.transport), "bootstrap_credentials"):
                raise Rejected("当前通道不支持生成API凭据，请使用完整安装包")
            require_sdk()
            _, generation = self.clock()
            transport = engine.transport
            with engine.store.transaction():
                engine.store.event("CREDENTIAL_BOOTSTRAP_STARTED", mode=mode)
            self.task_id += 1
            task_id = self.task_id
            self.status = dict(taskId=task_id, status="running", message="正在生成／恢复交易API；页面保持观察模式，请勿重复提交")

            def work():
                try:
                    # The engine lock also ensures jobs[JOB] is installed before work starts.
                    with engine.lock:
                        engine._credential_guard(engine.store.read(), ignore_job=JOB, identity=identity)
                    def checked_clock():
                        return self.clock(generation)[0]
                    generated = transport.bootstrap_credentials(values, mode=mode, clock=checked_clock)
                    with engine.lock, engine.store.transaction() as state:
                        checked_clock()
                        engine._credential_guard(state, ignore_job=JOB, identity=identity)
                        if engine.transport is not transport:
                            raise BootstrapError("执行通道已变更，生成结果未应用")
                        if engine._identity(generated) != identity:
                            raise BootstrapError("生成结果与原账户不一致，原凭据未修改")
                        transport.configure_credentials(generated)
                        engine._credentials_changed(state, "CREDENTIAL_BOOTSTRAP_SUCCEEDED", identity)
                        self.status = dict(taskId=task_id, status="succeeded", message="交易API凭据已保存到本次进程，敏感输入已清空。请点击“只读核对余额”；尚未开启实盘。")
                except Exception as exc:
                    runtime_errors.capture(engine.store, 'credentials', exc)
                    # Provider errors can contain keys, response bodies and signed headers.
                    message = str(exc) if isinstance(exc, BootstrapError) else "生成／恢复失败，原本地凭据未修改；请检查账户、应用校时与本地代理"
                    with engine.lock, engine.store.transaction():
                        self.status = dict(taskId=task_id, status="failed", message=message)
                        engine.store.event("CREDENTIAL_BOOTSTRAP_FAILED", reason=message)

            engine.jobs[JOB] = engine.pool.submit(work)
            return dict(queued=True, taskId=task_id)
