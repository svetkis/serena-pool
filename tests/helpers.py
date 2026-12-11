"""Обвязка тестов: временный пул, проект с заглушкой Serena, stdio-клиент MCP, CLI."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROXY = REPO / "serena_pool_proxy.py"
STUB = Path(__file__).resolve().parent / "stub_backend.py"

INIT = {"protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"}}

# pythonw рядом с интерпретатором не создаёт консоль: запуск заглушки не должен мигать окном.
PYW = Path(sys.executable).with_name("pythonw.exe")
LAUNCHER = str(PYW) if PYW.exists() else sys.executable


class McpClient:
    """stdio MCP-клиент: stdout в очередь, stderr в список, чужие ответы в other."""

    def __init__(self, cwd, env):
        self.proc = subprocess.Popen(
            [sys.executable, str(PROXY)], cwd=str(cwd), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.q: queue.Queue = queue.Queue()
        self.err: list[str] = []
        self.other: list[dict] = []
        self._id = 0
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if line:
                self.q.put(json.loads(line))
        self.q.put(None)

    def _drain(self):
        for line in self.proc.stderr:
            self.err.append(line.decode("utf-8", "replace").rstrip())

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def drain(self):
        """Переложить всё, что уже пришло, в other."""
        while True:
            try:
                self.other.append(self.q.get_nowait())
            except queue.Empty:
                return

    def wait(self, req_id, timeout):
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                return None
            try:
                msg = self.q.get(timeout=left)
            except queue.Empty:
                return None
            if msg is None:
                raise RuntimeError("proxy closed stdout:\n" + "\n".join(self.err[-40:]))
            if msg.get("id") == req_id:
                return msg
            self.other.append(msg)

    def wait_many(self, ids, timeout):
        """Дождаться ответов на несколько id в любом порядке."""
        pending = set(ids)
        results = {}
        deadline = time.time() + timeout
        while pending and time.time() < deadline:
            try:
                msg = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                break
            if msg.get("id") in pending:
                results[msg["id"]] = msg
                pending.discard(msg["id"])
            else:
                self.other.append(msg)
        return results

    def request(self, method, params=None, timeout=60):
        self._id += 1
        rid = self._id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        msg = self.wait(rid, timeout)
        if msg is None:
            raise TimeoutError(f"{method}: no answer in {timeout}s\n" + "\n".join(self.err[-20:]))
        return msg

    def call(self, name, arguments=None, timeout=60):
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        except Exception:
            self.proc.kill()


def texts(resp: dict) -> list[str]:
    """Текстовые блоки результата инструмента."""
    content = (resp.get("result") or {}).get("content") or []
    return [block.get("text", "") for block in content if isinstance(block, dict)]


def wait_port(port: int, timeout: float = 10.0) -> bool:
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.2)
    return False


class Pool:
    """Один тест = один временный пул и проект с заглушкой; ~/.serena не трогается."""

    def __init__(self, base: Path, name: str, cfg: dict | None = None, env: dict | None = None):
        self.root = Path(base) / name
        if self.root.exists():
            shutil.rmtree(self.root)
        self.pool = self.root / "pool"
        (self.pool / "registry").mkdir(parents=True)
        self.project = self.root / "project"
        self.project.mkdir(parents=True)
        self.install_stub(self.project)
        config = {
            "ttl_seconds": 300, "port_base": 24700, "port_range": 50, "context": "test",
            "serena_exe": LAUNCHER, "extra_args": [], "start_timeout": 20,
            "request_timeout": 30,
        }
        config.update(cfg or {})
        (self.pool / "config.json").write_text(json.dumps(config), encoding="utf-8")
        self.env = dict(os.environ, SERENA_POOL_DIR=str(self.pool), SERENA_POOL_CONTEXT="test",
                        STUB_LOG=str(self.root / "stub.log"))
        self.env.update(env or {})

    @staticmethod
    def install_stub(project: Path) -> None:
        """Прокси запускает [exe, "start-mcp-server", ...] с cwd проекта: скрипт без расширения
        лежит в проекте, интерпретатор берёт его как файл скрипта."""
        shutil.copyfile(STUB, project / "start-mcp-server")

    def new_project(self, name: str) -> Path:
        path = self.root / name
        path.mkdir()
        self.install_stub(path)
        return path

    def client(self, cwd: Path | None = None) -> McpClient:
        return McpClient(cwd or self.project, self.env)

    def cli(self, *args, timeout=90):
        return subprocess.run(
            [sys.executable, str(PROXY), *args], cwd=str(self.project), env=self.env,
            capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")

    def stub_log(self) -> str:
        try:
            return (self.root / "stub.log").read_text(encoding="utf-8")
        except OSError:
            return ""

    def kill_all(self) -> None:
        """Погасить инстансы и reaper теста (реестр лежит во временном каталоге)."""
        pids = []
        for reg in (self.pool / "registry").glob("*.json"):
            try:
                pids.append(json.loads(reg.read_text(encoding="utf-8"))["pid"])
            except Exception:
                pass
        try:
            pids.append(json.loads((self.pool / "reaper.json").read_text(encoding="utf-8"))["pid"])
        except Exception:
            pass
        for pid in pids:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def close(self) -> None:
        self.kill_all()


@contextmanager
def running_pool(base: Path, name: str, **kwargs):
    pool = Pool(base, name, **kwargs)
    try:
        yield pool
    finally:
        pool.close()
