"""Тесты прокси на заглушке Serena: настоящая Serena не запускается, ~/.serena не трогается."""
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import serena_pool_proxy as sp
from helpers import INIT, LAUNCHER, running_pool, texts, wait_port


# --- чистые функции -----------------------------------------------------------

def test_timeout_config_zero_means_unlimited():
    assert sp.ready_timeout({"ready_timeout": 0}) is None
    assert sp.ready_timeout({"ready_timeout": 5}) == 5
    assert sp.ready_timeout({}) == 15
    assert sp.req_timeout({"request_timeout": 0}) is None
    assert sp.req_timeout({"request_timeout": None}) == 600


def test_protocol_version_is_whitelisted():
    assert sp.protocol_version({"protocolVersion": "2025-03-26"}) == "2025-03-26"
    assert sp.protocol_version({"protocolVersion": "1999-01-01"}) == "2025-06-18"
    assert sp.protocol_version({}) == "2025-06-18"


def test_legacy_key_detection():
    assert sp.is_legacy_key("0123abcd")
    assert sp.is_legacy_key("0123abcd-3")
    assert not sp.is_legacy_key("0123456789abcdef")
    assert not sp.is_legacy_key("zzzzzzzz")
    assert not sp.is_legacy_key(None)


def test_argument_aliases_follow_the_tool_schema():
    args, renames = sp.normalize_arguments("echo", {"file": "a"}, {"relative_path", "text"})
    assert args == {"relative_path": "a"} and renames
    args, renames = sp.normalize_arguments("sleep", {"path": "a"}, {"seconds"})
    assert args == {"path": "a"} and not renames
    args, renames = sp.normalize_arguments("find_file", {"pattern": "*"}, {"file_mask"})
    assert args == {"pattern": "*"} and not renames
    args, renames = sp.normalize_arguments("echo", {"file": "a"}, None)
    assert args == {"file": "a"} and not renames
    args, _ = sp.normalize_arguments("find_symbol", {"pattern": "X"}, {"name_path_pattern"})
    assert args == {"name_path_pattern": "X"}


def test_process_matches_checks_the_creation_time():
    created = sp.process_creation_time(os.getpid())
    assert created is not None
    assert sp.process_matches({"pid": os.getpid(), "port": 1, "created": created})
    assert not sp.process_matches({"pid": os.getpid(), "port": 1, "created": created - 1})
    # запись старого формата без created: верим PID только если порт слушает
    assert not sp.process_matches({"pid": os.getpid(), "port": 1})


def test_cancelling_one_request_does_not_cancel_the_shared_start():
    async def scenario():
        bridge = sp.Bridge(Path.cwd(), dict(sp.DEFAULT_CONFIG))
        started = asyncio.Event()

        async def fake_connect_once(force_restart):
            started.set()
            await asyncio.sleep(0.5)

        bridge._connect_once = fake_connect_once
        first = asyncio.create_task(bridge.reconnect(0))
        await started.wait()
        second = asyncio.create_task(bridge.wait_ready(None))
        await asyncio.sleep(0.05)
        first.cancel()  # клиент отменил свой запрос
        try:
            await first
        except asyncio.CancelledError:
            pass
        assert await asyncio.wait_for(second, 5) is True
        assert bridge.ready.is_set()

    asyncio.run(scenario())


# --- stdio-сценарии -----------------------------------------------------------

def test_initialize_is_immediate_and_cold_start_says_still_starting(tmp_path):
    with running_pool(tmp_path, "nonblocking", cfg={"ready_timeout": 2},
                      env={"STUB_START_DELAY": "5"}) as pool:
        client = pool.client()
        try:
            t0 = time.time()
            init = client.request("initialize", INIT, timeout=30)
            assert time.time() - t0 < 3
            assert init["result"]["serverInfo"]["name"] == "serena-pool"

            t0 = time.time()
            assert client.request("ping", timeout=5)["result"] == {}
            assert time.time() - t0 < 2

            t0 = time.time()
            call = client.call("echo", {"text": "hi"}, timeout=20)
            assert call["result"].get("isError") is True
            assert "still starting" in texts(call)[0]
            assert time.time() - t0 < 6

            names = [tool["name"] for tool in client.request("tools/list", timeout=30)["result"]["tools"]]
            assert "pool_health" in names

            health = json.loads(texts(client.call("pool_health", timeout=10))[0])
            assert health["state"] == "ready"
            assert health["instance"]["port"] >= 24700
            assert "hi" in texts(client.call("echo", {"text": "hi"}, timeout=10))[0]
            assert pool.stub_log().count("LISTENING") == 1
        finally:
            client.close()


def test_cancelled_request_gets_no_answer(tmp_path):
    with running_pool(tmp_path, "cancel") as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=30)
            client.request("tools/list", timeout=30)
            client._id += 1
            rid = client._id
            client.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                         "params": {"name": "sleep", "arguments": {"seconds": 4}}})
            time.sleep(1.0)
            t0 = time.time()
            client.notify("notifications/cancelled", {"requestId": rid})
            echo = client.call("echo", {"text": "hi"}, timeout=15)
            assert time.time() - t0 < 5
            assert "hi" in texts(echo)[0]
            time.sleep(max(0.0, 6.0 - (time.time() - t0)))  # ответ пришёл бы на 4-й секунде
            client.drain()
            assert not any(m.get("id") == rid for m in client.other), "отменённый запрос получил ответ"
            assert "notifications/cancelled" in pool.stub_log()
            assert "cancelled request" in "\n".join(client.err)
        finally:
            client.close()


def test_start_failure_is_reported_and_the_proxy_survives(tmp_path):
    with running_pool(tmp_path, "failure", cfg={"ready_timeout": 2},
                      env={"STUB_FAIL_START": "1"}) as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=10)
            call = client.call("echo", {}, timeout=20)
            assert "error" in call or call["result"].get("isError")
            assert "died at startup" in json.dumps(call)
            assert client.request("ping", timeout=5)["result"] == {}
        finally:
            client.close()


def test_backend_death_restarts_transparently(tmp_path):
    flag = tmp_path / "die.flag"
    with running_pool(tmp_path, "restart", env={"STUB_DIE_ONCE_FILE": str(flag)}) as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=30)
            client.request("tools/list", timeout=30)
            assert "hi" in texts(client.call("echo", {"text": "hi"}, timeout=60))[0]
            assert pool.stub_log().count("LISTENING") == 2
            health = json.loads(texts(client.call("pool_health", timeout=10))[0])
            assert health["state"] == "ready"
        finally:
            client.close()


def test_parallel_calls_survive_backend_death(tmp_path):
    flag = tmp_path / "die.flag"
    with running_pool(tmp_path, "parallel", env={"STUB_DIE_ONCE_FILE": str(flag)}) as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=30)
            client.request("tools/list", timeout=30)
            ids = []
            for _ in range(3):
                client._id += 1
                ids.append(client._id)
                client.send({"jsonrpc": "2.0", "id": client._id, "method": "tools/call",
                             "params": {"name": "echo", "arguments": {"text": f"call{client._id}"}}})
            results = client.wait_many(ids, 60)
            assert set(results) == set(ids) and all("result" in r for r in results.values())
            assert pool.stub_log().count("LISTENING") == 2
        finally:
            client.close()


def test_timeout_is_not_retried(tmp_path):
    with running_pool(tmp_path, "timeouts", cfg={"request_timeout": 2}) as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=30)
            client.request("tools/list", timeout=30)
            call = client.call("sleep", {"seconds": 4}, timeout=30)
            assert "error" in call and "not retried" in json.dumps(call)
            sleep_calls = [line for line in pool.stub_log().splitlines() if '"name":"sleep"' in line]
            assert len(sleep_calls) == 1
            assert "hi" in texts(client.call("echo", {"text": "hi"}, timeout=10))[0]
        finally:
            client.close()


def test_aliases_and_foreign_path_warning(tmp_path):
    with running_pool(tmp_path, "aliases") as pool:
        client = pool.client()
        try:
            client.request("initialize", INIT, timeout=30)
            client.request("tools/list", timeout=30)
            blocks = texts(client.call("echo", {"file": "src/a.py", "text": "hi"}))
            assert json.loads(blocks[0])["args"] == {"relative_path": "src/a.py", "text": "hi"}
            assert "renamed" in blocks[1]
            # схема sleep не знает relative_path — алиас не применяется
            assert json.loads(texts(client.call("sleep", {"path": "x"}))[0])["args"] == {"path": "x"}
            blocks = texts(client.call("echo", {"relative_path": r"D:\other\x.py"}))
            assert "outside the project root" in blocks[1]
            blocks = texts(client.call("echo", {"relative_path": str(pool.project / "src" / "a.py")}))
            assert len(blocks) == 1
            blocks = texts(client.call("echo", {"relative_path": "src/a.py", "file": "src/b.py"}))
            assert json.loads(blocks[0])["args"] == {"relative_path": "src/a.py"}
            assert "dropped" in blocks[1]
        finally:
            client.close()


def test_exit_does_not_wait_for_cold_start(tmp_path):
    with running_pool(tmp_path, "exitfast", env={"STUB_START_DELAY": "8"}) as pool:
        client = pool.client()
        client.request("initialize", INIT, timeout=10)
        t0 = time.time()
        client.proc.stdin.close()
        try:
            client.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        assert client.proc.poll() is not None
        assert time.time() - t0 < 5


# --- CLI и реестр -------------------------------------------------------------

def test_cli_status_ensure_stop_restart(tmp_path):
    with running_pool(tmp_path, "cli") as pool:
        assert pool.cli("ensure", str(pool.project)).returncode == 0
        status = json.loads(pool.cli("status", "--json").stdout)
        assert len(status) == 1 and status[0]["pidAlive"] and status[0]["listens"]
        old_pid = status[0]["pid"]
        assert pool.cli("restart", str(pool.project)).returncode == 0
        status = json.loads(pool.cli("status", "--json").stdout)
        assert len(status) == 1 and status[0]["pid"] != old_pid
        assert pool.cli("stop", str(pool.project)).returncode == 0
        assert json.loads(pool.cli("status", "--json").stdout) == []
        assert pool.cli("ensure", str(pool.project)).returncode == 0
        assert pool.cli("ensure", str(pool.project)).returncode == 0
        assert len(json.loads(pool.cli("status", "--json").stdout)) == 1
        assert pool.cli("stop", "--all").returncode == 0
        assert pool.cli("ensure", str(tmp_path / "missing")).returncode == 2


def test_registry_uses_the_port_window_and_reuses_instances(tmp_path):
    with running_pool(tmp_path, "registry") as pool:
        second = pool.new_project("second")
        clients = []
        try:
            for cwd in (pool.project, second):
                client = pool.client(cwd)
                clients.append(client)
                client.request("initialize", INIT, timeout=30)
                client.request("tools/list", timeout=30)
            ports = sorted(entry["port"] for entry in json.loads(pool.cli("status", "--json").stdout))
            assert ports == [24700, 24701]
            reuse = pool.client()
            clients.append(reuse)
            reuse.request("initialize", INIT, timeout=30)
            reuse.request("tools/list", timeout=30)
            assert len(json.loads(pool.cli("status", "--json").stdout)) == 2
            assert pool.stub_log().count("LISTENING") == 2
        finally:
            for client in clients:
                client.close()


def test_legacy_registry_entry_is_adopted(tmp_path):
    with running_pool(tmp_path, "legacy") as pool:
        legacy_log = pool.root / "legacy.log"
        legacy = subprocess.Popen(
            [LAUNCHER, str(pool.project / "start-mcp-server"),
             "--port", "24710", "--project", str(pool.project)],
            env=dict(pool.env, STUB_LOG=str(legacy_log)),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            assert wait_port(24710)
            norm = os.path.normcase(os.path.realpath(str(pool.project)))
            old_key = hashlib.md5(f"{norm}::test".encode("utf-8")).hexdigest()[:8]
            (pool.pool / "registry" / f"{old_key}.json").write_text(json.dumps({
                "key": old_key, "project_path": str(pool.project), "context": "test",
                "port": 24710, "pid": legacy.pid, "started_at": time.time(), "cmd": [],
            }), encoding="utf-8")
            client = pool.client()
            try:
                client.request("initialize", INIT, timeout=30)
                client.request("tools/list", timeout=30)
            finally:
                client.close()
            status = json.loads(pool.cli("status", "--json").stdout)
            assert len(status) == 1 and status[0]["port"] == 24710
            assert len(status[0]["key"]) == 16
            assert legacy_log.read_text(encoding="utf-8").count("LISTENING") == 1
            assert pool.stub_log().count("LISTENING") == 0  # новая заглушка не поднималась
        finally:
            legacy.kill()


def test_stop_does_not_kill_a_reused_pid(tmp_path):
    with running_pool(tmp_path, "stalepid") as pool:
        foreign = subprocess.Popen([LAUNCHER, "-c", "import time; time.sleep(60)"])
        try:
            time.sleep(0.3)
            (pool.pool / "registry" / "deadbeef.json").write_text(json.dumps({
                "key": "deadbeef", "project_path": str(pool.project), "context": "test",
                "port": 24999, "pid": foreign.pid, "started_at": time.time(),
            }), encoding="utf-8")
            result = pool.cli("stop", "--all")
            time.sleep(0.2)
            assert foreign.poll() is None
            assert "dropped stale record" in result.stdout
            assert json.loads(pool.cli("status", "--json").stdout) == []
        finally:
            foreign.kill()
