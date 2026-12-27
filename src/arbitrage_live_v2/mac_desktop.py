"""Private pipe owned by the native launcher. No remote control endpoints."""

import os
import select
import threading

from .mac_vault import MacVault


class Desktop:
    def __init__(self, vault=MacVault):
        self.vault = vault

    def attach(self, engine, stop, fd=0):
        self.stop = stop
        self.engine = engine
        self.allow = engine.allow_live
        self.thread = threading.Thread(target=self.monitor, args=(fd,), daemon=True)
        self.thread.start()

    def monitor(self, fd):
        try:
            while not self.stop.is_set():
                if not select.select([fd], [], [], 0.25)[0]:
                    continue
                command = os.read(fd, 1)
                if command not in (b"S", b"W"):
                    break  # EOF includes launcher crash or force quit.
                self.engine.allow_live = False
                self.engine.pause("Mac 休眠或唤醒，已回到观察；请重新核对后手动开启")
                with self.engine.lock:
                    if self.engine.live_enabled:
                        self.engine.pause("Mac 休眠，已撤销实盘")
                    if command == b"W" and not self.stop.is_set():
                        self.engine.allow_live = self.allow
        finally:
            self.engine.allow_live = self.engine.live_enabled = False
            self.engine.manual_ticket = self.engine.manual_authorized = None
            self.stop.set()

    def close(self):
        self.stop.set()
        self.thread.join()
        self.engine.allow_live = self.engine.live_enabled = False
