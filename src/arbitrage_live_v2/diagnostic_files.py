"""One explicit, locally saved public report; independent of browser downloads."""

from __future__ import annotations

import codecs
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from .common import Rejected
from .diagnostics import encode_report

FILENAME = "arbitrage-live-v2-diagnostics.txt"


class DiagnosticFile:
    def __init__(self, data_directory, *, history=False):
        self.directory = Path(data_directory) / "diagnostics"
        self.path = self.directory / ("arbitrage-live-v2-history.txt" if history else FILENAME)
        self.history = history
        self._lock, self._sha256 = threading.Lock(), None

    def save(self, value):
        # A BOM and CRLF make the actual saved file explicit for Windows Notepad.
        body = codecs.BOM_UTF8 + encode_report(value, history=self.history).replace(b"\n", b"\r\n")
        return self._write(body)

    def _write(self, body):
        checksum = hashlib.sha256(body).hexdigest()
        with self._lock:
            if self.directory.is_symlink():
                raise Rejected("报告目录不能是符号链接")
            self.directory.mkdir(mode=0o700, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(prefix=".report-", dir=self.directory, delete=False) as file:
                    temporary = Path(file.name)
                    file.write(body)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, self.path)
                if self.path.read_bytes() != body:
                    raise OSError("Saved diagnostic report verification failed")
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            self._sha256 = checksum
            return dict(
                saved=True,
                path=str(self.path),
                filename=self.path.name,
                byteLength=len(body),
                sha256=checksum,
                encoding="UTF-8 BOM",
                lineEndings="CRLF",
            )

    def open(self):
        with self._lock:
            if (
                self._sha256 is None
                or self.directory.is_symlink()
                or self.path.is_symlink()
                or not self.path.is_file()
            ):
                raise Rejected("请先生成并保存诊断报告")
            if (
                not 3 < self.path.stat().st_size <= (32 * 1024 * 1024 if self.history else 524288)
                or hashlib.sha256(self.path.read_bytes()).hexdigest() != self._sha256
            ):
                raise Rejected("本机报告文件已变化，请重新生成")
            open_text_file(self.path)
        return dict(openRequested=True)


class ComparisonFile(DiagnosticFile):
    """Fixed local fallback, independent from both text reports and browser downloads."""

    def __init__(self, data_directory):
        super().__init__(data_directory)
        self.path = self.directory / 'arbitrage-live-v2.comparison.json'

    def save(self, body):
        result = self._write(body)
        result.update(encoding='UTF-8', lineEndings='none')
        return result


def open_text_file(path):
    if os.name == "nt":
        editor = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/notepad.exe"
        command = [str(editor), str(path)]
    elif sys.platform == "darwin":
        command = ["/usr/bin/open", "-e", str(path)]
    else:
        command = ["xdg-open", str(path)]
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
