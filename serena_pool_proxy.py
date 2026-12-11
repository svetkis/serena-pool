#!/usr/bin/env python3
"""serena_pool_proxy.py — ленивый project-aware пул Serena для Codex/Kimi/ZCode.

Режим по умолчанию: stdio <-> streamable-http мост.
  - определяет корень проекта по cwd (.serena/project.yml или .git вверх, fallback cwd)
  - ключ инстанса = (путь проекта, контекст); порт — первый свободный в окне; file-lock против двойного запуска
  - лениво поднимает `serena start-mcp-server --transport streamable-http --project <path>` в фоне:
    initialize и ping отвечает прокси, а tools/call при холодном старте — "still starting"
  - контекст берётся из SERENA_POOL_CONTEXT (перекрывает config.json): один и тот же
    проект может держать отдельные инстансы под разные клиенты (codex, zcode, ...)
  - пишет lease с heartbeat, чтобы reaper не убил живой сервер
  - дедлайн на каждый запрос (request_timeout); зависший Serena -> переподключение
  - notifications/cancelled снимает запрос в полёте; ответ на него клиенту не уходит
  - при обрыве MCP-сессии переподнимает сервер и открывает сессию заново
  - инструмент pool_health: ready / starting / failed
  - алиасы опечаток в аргументах и предупреждение о путях вне корня проекта

Режим --reaper: detached watchdog, гасит Serena-инстансы без свежих лизов по TTL.

Команды: status [--json], ensure <project>, stop <project>|--all, restart <project>.

Все состояния: %USERPROFILE%\\.serena\\pool\\{registry,locks,leases,logs}, config.json.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import httpx

POOL_DIR = Path(os.environ.get("SERENA_POOL_DIR") or Path.home() / ".serena" / "pool")
REGISTRY_DIR = POOL_DIR / "registry"
LOCKS_DIR = POOL_DIR / "locks"
LEASES_DIR = POOL_DIR / "leases"
LOGS_DIR = POOL_DIR / "logs"
CONFIG_PATH = POOL_DIR / "config.json"
REAPER_PATH = POOL_DIR / "reaper.json"

DEFAULT_CONFIG = {
    "ttl_seconds": 1200,          # простой Serena без лизов до убийства
    "port_base": 24500,           # диапазон портов пула: [base, base+range)
    "port_range": 200,
    "context": "codex",           # --context для serena
    "serena_exe": "",             # пусто = автодетект ~/.local/bin/serena.exe или PATH
    "extra_args": [],             # доп. аргументы serena start-mcp-server
    "start_timeout": 90,          # ожидание поднятия TCP-порта, сек
    "request_timeout": 600,       # дедлайн одного запроса через мост, сек (0 = без дедлайна)
    "ready_timeout": 15,          # сколько tools/call ждёт готовности инстанса (0 = без предела), сек
}

__version__ = "0.2.0"

SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

HEALTH_TOOL = "pool_health"
HEALTH_TOOL_SCHEMA = {
    "name": HEALTH_TOOL,
    "description": (
        "serena-pool proxy state for this project: is the Serena instance ready, still starting, "
        "or did it fail to start. Call it when another tool answered 'still starting - retry the call'."
    ),
    "inputSchema": {"type": "object", "properties": {}},
}
PROXY_INSTRUCTIONS = (
    "This is the serena-pool proxy: tool names and parameters are Serena's own.\n"
    "The Serena instance for this project starts in the background. A tool call may answer "
    "'still starting - retry the call': wait a few seconds and repeat, or check pool_health."
)

for d in (REGISTRY_DIR, LOCKS_DIR, LEASES_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[serena-pool {ts} pid={os.getpid()}] {msg}", file=sys.stderr, flush=True)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:
            log(f"config.json broken, defaults used: {exc}")
    else:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return cfg


def serena_exe(cfg: dict) -> str:
    cand = cfg.get("serena_exe") or ""
    if cand and Path(cand).exists():
        return cand
    home_exe = Path.home() / ".local" / "bin" / "serena.exe"
    if home_exe.exists():
        return str(home_exe)
    found = shutil.which("serena")
    if found:
        return found
    raise RuntimeError("serena.exe not found (set serena_exe in pool config.json)")


# --- process utils -----------------------------------------------------------

_kernel32 = ctypes.windll.kernel32
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259

_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetExitCodeProcess.restype = wintypes.BOOL
_kernel32.K32GetProcessMemoryInfo.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
_kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
_kernel32.GetProcessTimes.restype = wintypes.BOOL

_TH32CS_SNAPPROCESS = 0x2
_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32First.restype = wintypes.BOOL
_kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.Process32Next.restype = wintypes.BOOL

# Windows process creation flags
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000  # hide console window for console executables

# STARTUPINFO flags for explicitly hiding the window (prevents brief flash)
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0


def hidden_startupinfo() -> subprocess.STARTUPINFO:
    """Return STARTUPINFO that forces the new process window to stay hidden."""
    si = subprocess.STARTUPINFO()
    si.dwFlags = STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    return si


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def pid_alive(pid: int) -> bool:
    """Процесс жив: открывается и его код выхода — STILL_ACTIVE.

    Ограничения Windows: процесс, завершившийся именно с кодом 259, выглядит живым;
    процесс, к которому нет доступа, выглядит мёртвым. Для собственных детей пула это неважно.
    """
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


def process_creation_time(pid: int) -> int | None:
    """Время создания процесса в 100-нс тиках с 1601 года; None — прочитать не удалось."""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        creation, exit_time, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not _kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                         ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        _kernel32.CloseHandle(handle)


def process_memory_mb(pid: int) -> int | None:
    """Working set процесса в МБ; None — прочитать не удалось."""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not _kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return round(counters.WorkingSetSize / (1024 * 1024))
    finally:
        _kernel32.CloseHandle(handle)


def process_tree_memory_mb(pid: int) -> int | None:
    """Память процесса вместе с детьми, МБ. serena.exe — только лаунчер: сама Serena и её
    language server-ы живут в дочерних процессах, поэтому память инстанса — это сумма по дереву."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return process_memory_mb(pid)
    try:
        children: dict[int, list[int]] = {}
        entry = _PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32First(snapshot, ctypes.byref(entry))
        while ok:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            ok = _kernel32.Process32Next(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    total, stack, seen = 0, [pid], set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        total += process_memory_mb(current) or 0  # уже в МБ
        stack.extend(children.get(current, []))
    return total


def kill_tree(pid: int) -> None:
    """taskkill /T /F — убивает serena вместе с LSP-детьми (Roslyn и пр.)."""
    subprocess.run(
        ["taskkill", "/T", "/F", "/PID", str(pid)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )


def tcp_alive(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket_create_connection(port, timeout):
            return True
    except OSError:
        return False


def socket_create_connection(port: int, timeout: float):
    import socket
    return socket.create_connection(("127.0.0.1", port), timeout=timeout)


# --- project / port allocation ----------------------------------------------

def find_project_root(cwd: Path) -> Path:
    """Вверх от cwd: .serena/project.yml сильнее всего, затем .git; fallback — cwd."""
    git_root = None
    for p in (cwd, *cwd.parents):
        if (p / ".serena" / "project.yml").is_file():
            return p
        if git_root is None and (p / ".git").exists():
            git_root = p
    return git_root or cwd


def resolve_context(cfg: dict) -> str:
    """Контекст serena: SERENA_POOL_CONTEXT перекрывает config.json (пул на несколько клиентов)."""
    return (os.environ.get("SERENA_POOL_CONTEXT") or "").strip() or cfg["context"]


def protocol_version(params: dict | None) -> str:
    """Версия протокола, которую объявляем клиенту и передаём бэкенду: клиентская, если поддерживаем."""
    requested = (params or {}).get("protocolVersion")
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[-1]


def config_seconds(cfg: dict, name: str, default: float) -> float | None:
    """Секунды из конфига; 0 или меньше — без предела (None)."""
    value = cfg.get(name, default)
    seconds = float(default if value is None else value)
    return seconds if seconds > 0 else None


def req_timeout(cfg: dict) -> float | None:
    """Дедлайн одного запроса через мост, сек; 0 отключает дедлайн."""
    return config_seconds(cfg, "request_timeout", 600)


def ready_timeout(cfg: dict) -> float | None:
    """Сколько tools/call ждёт готовности инстанса, сек; 0 — ждать без предела."""
    return config_seconds(cfg, "ready_timeout", 15)


def not_ready_result(req_id, project_path: Path) -> dict:
    """Ответ на tools/call, пока инстанс поднимается: ошибка инструмента, а не JSON-RPC."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": (
                f"serena-pool: the Serena instance for {project_path} is still starting - "
                "retry the call in a few seconds")}],
            "isError": True,
        },
    }


# Канонические имена аргументов Serena: модели приносят имена из других инструментов.
# Переименовываем только если канонический параметр реально есть в схеме инструмента.
ARG_ALIASES = {
    "file": "relative_path",
    "path": "relative_path",
    "filename": "relative_path",
    "pattern": {
        "search_for_pattern": "substring_pattern",
        "find_symbol": "name_path_pattern",
    },
}
PATH_ARGS = {"relative_path", "cwd"}  # только их проверяем на выход за корень проекта


def canonical_arg(tool, name: str) -> str | None:
    """Каноническое имя для опечатки клиента; None — имя менять не надо."""
    alias = ARG_ALIASES.get(name)
    if isinstance(alias, dict):
        return alias.get(tool)
    return alias


def normalize_arguments(tool, arguments: dict, allowed: set[str] | None) -> tuple[dict, list[str]]:
    """Переименовать известные опечатки. allowed — параметры из схемы инструмента."""
    if not allowed:
        return dict(arguments), []  # схема ещё не известна — не угадываем
    args = dict(arguments)
    renames = []
    for name in list(args):
        canonical = canonical_arg(tool, name)
        if canonical is None or name in allowed or canonical not in allowed:
            continue
        value = args.pop(name)
        if canonical in args:
            renames.append(f"{name} dropped: {canonical} is already set")
            continue
        args[canonical] = value
        renames.append(f"{name} -> {canonical}")
    return args, renames


def foreign_paths(arguments: dict, root: Path) -> list[str]:
    """Абсолютные пути в аргументах, которые лежат вне корня проекта."""
    root_norm = norm_path(root)
    foreign = []
    for name, value in arguments.items():
        if name not in PATH_ARGS or not isinstance(value, str):
            continue
        if not value or len(value) > 260 or "\n" in value or "\r" in value or "*" in value or "?" in value:
            continue
        if not os.path.isabs(value):
            continue
        try:
            value_norm = norm_path(value)
        except OSError:
            continue
        if value_norm == root_norm or value_norm.startswith(root_norm + os.sep):
            continue
        foreign.append(value)
    return foreign


def append_warning(resp: dict, text: str) -> None:
    """Дописать предупреждение ещё одним текстовым блоком в результат инструмента."""
    content = (resp.get("result") or {}).get("content")
    if isinstance(content, list):
        content.append({"type": "text", "text": text})
    else:
        log(f"cannot attach warning: {text}")


def call_outcome(resp: dict) -> str:
    """Короткий итог вызова для лога: isError и начало текста либо сообщение об ошибке."""
    result = resp.get("result")
    if isinstance(result, dict):
        text = next((b.get("text", "") for b in result.get("content") or []
                     if isinstance(b, dict)), "")
        return f"isError={result.get('isError')}: {str(text)[:200]}"
    error = resp.get("error") or {}
    return f"error {error.get('code')}: {str(error.get('message'))[:200]}"


def norm_path(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def instance_key(project_path: Path, cfg: dict) -> str:
    """Ключ инстанса = (путь проекта, контекст). Порт в ключе не участвует: сначала смотрим
    реестр, и только если инстанса нет — берём свободный порт. Коллизий и теневых инстансов нет."""
    norm = norm_path(project_path)
    return hashlib.md5(f"{norm}::{resolve_context(cfg)}".encode("utf-8")).hexdigest()[:16]


def entry_matches(entry: dict, project_path: Path, cfg: dict) -> bool:
    return bool(entry.get("project_path")) and norm_path(entry["project_path"]) == norm_path(project_path) \
        and entry.get("context", "codex") == resolve_context(cfg)


def process_matches(entry: dict) -> bool:
    """Запись реестра всё ещё принадлежит своему процессу: PID не умер и не переиспользован.

    Сверяем время создания процесса: если PID успели выдать другому процессу, убивать его нельзя.
    """
    pid = int(entry.get("pid", 0))
    if not pid_alive(pid):
        return False
    created = entry.get("created")
    if created is None:
        # запись старого формата: PID мог быть переиспользован, поэтому верим ему только
        # когда на его порту кто-то слушает
        return tcp_alive(int(entry.get("port", 0)))
    return process_creation_time(pid) in (None, int(created))


def is_legacy_key(key) -> bool:
    """Старый формат ключа: 8 hex-символов, возможно с суффиксом -N от пробинга портов."""
    if not isinstance(key, str):
        return False
    prefix, _, suffix = key.partition("-")
    if len(prefix) != 8 or any(c not in "0123456789abcdef" for c in prefix):
        return False
    return suffix == "" or suffix.isdigit()


def pick_free_port(cfg: dict) -> int:
    """Первый свободный порт в окне [port_base, port_base + port_range)."""
    base, size = int(cfg["port_base"]), int(cfg["port_range"])
    taken = {int(e["port"]) for e in registry_entries() if e.get("port")}
    for port in range(base, base + size):
        if port in taken or tcp_alive(port):
            continue
        return port
    raise RuntimeError(f"no free port in [{base}, {base + size}) for serena pool")


def adopt_legacy_entry(project_path: Path, cfg: dict, key: str) -> None:
    """Запись старого формата (ключ = хэш порта) переезжает под новый ключ,
    чтобы после обновления не поднять второй инстанс рядом с тёплым."""
    if read_registry(key) is not None:
        return  # под новым ключом уже есть запись — не перезаписываем её
    for reg_file in REGISTRY_DIR.glob("*.json"):
        entry = read_registry_file(reg_file)
        if entry is None or not is_legacy_key(entry.get("key")):
            continue
        if not entry_matches(entry, project_path, cfg):
            continue
        if not (process_matches(entry) and tcp_alive(int(entry.get("port", 0)))):
            continue
        reg_file.unlink(missing_ok=True)
        write_registry(key, {**entry, "key": key})
        log(f"adopted legacy instance {entry.get('key')} -> {key} (port {entry.get('port')})")
        return


def read_registry_file(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def read_registry(key: str) -> dict | None:
    return read_registry_file(REGISTRY_DIR / f"{key}.json")


def write_registry(key: str, entry: dict) -> None:
    (REGISTRY_DIR / f"{key}.json").write_text(
        json.dumps(entry, indent=2) + "\n", encoding="utf-8")


def remove_registry(key: str) -> None:
    try:
        (REGISTRY_DIR / f"{key}.json").unlink()
    except FileNotFoundError:
        pass


def registry_entries() -> list[dict]:
    """Все записи реестра: и живые, и уже мёртвые."""
    entries = []
    for reg_file in REGISTRY_DIR.glob("*.json"):
        entry = read_registry_file(reg_file)
        if entry is None:
            log(f"unreadable registry file {reg_file.name}, skipping")
            continue
        entries.append(entry)
    return entries


def describe_instance(entry: dict) -> dict:
    """Запись реестра плюс фактическое состояние процесса."""
    pid = int(entry.get("pid", 0))
    port = int(entry.get("port", 0))
    alive = pid_alive(pid)
    return {
        "key": entry.get("key"),
        "project": entry.get("project_path"),
        "context": entry.get("context"),
        "port": port,
        "pid": pid,
        "pidAlive": alive,
        "listens": tcp_alive(port),
        "memoryMB": process_tree_memory_mb(pid) if alive else None,
        "uptimeSeconds": round(time.time() - float(entry.get("started_at", time.time()))),
        "leases": len(list(LEASES_DIR.glob(f"{entry.get('key')}__*.json"))),
    }


def stop_instances(project: Path | None) -> list[dict]:
    """Остановить инстансы проекта (None — все). Возвращает остановленные записи."""
    stopped = []
    for entry in registry_entries():
        key = entry.get("key")
        if not key:
            continue
        if project is not None and (not entry.get("project_path")
                                    or norm_path(entry["project_path"]) != norm_path(project)):
            continue
        killed = process_matches(entry)  # чужой процесс с тем же PID не трогаем
        log(f"stopping {key} pid={entry.get('pid')} port={entry.get('port')}"
            + ("" if killed else " (process gone or pid reused: record only)"))
        if killed:
            kill_tree(int(entry.get("pid", 0)))
        remove_registry(key)
        remove_leases_for_key(key)
        stopped.append({**entry, "_killed": killed})
    return stopped


@contextmanager
def file_lock(key: str, timeout: float = 90.0):
    """Мьютекс на lockfile — не допускает двойного запуска одного проекта."""
    import msvcrt
    f = open(LOCKS_DIR / f"{key}.lock", "a+b")
    deadline = time.time() + timeout
    try:
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.time() > deadline:
                    raise TimeoutError(f"lock timeout for {key}")
                time.sleep(0.3)
        yield
    finally:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()


# --- server lifecycle --------------------------------------------------------

def _spawn_serena(project_path: Path, key: str, port: int, cfg: dict) -> dict:
    cmd = [
        serena_exe(cfg), "start-mcp-server",
        "--transport", "streamable-http",
        "--host", "127.0.0.1",
        "--port", str(port),
        "--project", str(project_path),
        "--context", resolve_context(cfg),
        *cfg.get("extra_args", []),
    ]
    log_file = open(LOGS_DIR / f"serena-{key}.log", "ab", buffering=0)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        cmd,
        stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
        startupinfo=hidden_startupinfo(),
        env=env, close_fds=True,
    )
    entry = {
        "key": key,
        "project_path": str(project_path),
        "context": resolve_context(cfg),
        "port": port,
        "pid": proc.pid,
        "created": process_creation_time(proc.pid),  # от переиспользования PID
        "started_at": time.time(),
        "cmd": cmd,
    }
    write_registry(key, entry)
    log(f"spawned serena pid={proc.pid} port={port} project={project_path}")
    return entry


def ensure_server(project_path: Path, cfg: dict, force_restart: bool = False) -> dict:
    """Гарантирует живую Serena для проекта. Возвращает registry entry."""
    key = instance_key(project_path, cfg)
    with file_lock(key):
        adopt_legacy_entry(project_path, cfg, key)
        entry = read_registry(key)
        if entry is not None and not entry_matches(entry, project_path, cfg):
            raise RuntimeError(f"registry key {key} belongs to another project/context")
        if force_restart and entry:
            if process_matches(entry):
                log(f"force restart: killing pid={entry['pid']}")
                kill_tree(entry["pid"])
            else:
                log(f"force restart: pid={entry['pid']} is gone or reused, dropping the record")
            remove_registry(key)
            entry = None
            time.sleep(1.0)
        if entry and process_matches(entry) and tcp_alive(entry["port"]):
            return entry  # переиспользуем
        if entry:
            if process_matches(entry):
                log(f"stale entry pid={entry['pid']}, cleaning")
                kill_tree(entry["pid"])
            else:
                log(f"stale entry pid={entry['pid']} (process gone or pid reused), dropping")
            remove_registry(key)
        return _spawn_and_wait(project_path, key, cfg)


def _spawn_and_wait(project_path: Path, key: str, cfg: dict) -> dict:
    """Поднять Serena и дождаться порта. Порт могли занять, пока стартовали, — тогда берём следующий."""
    for attempt in range(3):
        with file_lock("ports"):  # порт бронируем записью в реестре до выхода из лока
            port = pick_free_port(cfg)
            entry = _spawn_serena(project_path, key, port, cfg)
        try:
            _wait_port(entry, cfg)
            return entry
        except Exception:
            kill_tree(entry["pid"])  # недоподнявшийся инстанс не оставляем в реестре
            remove_registry(key)
            if attempt < 2 and not pid_alive(entry["pid"]) and tcp_alive(port):
                log(f"port {port} was taken during startup, retrying")
                continue
            raise
    raise RuntimeError("serena did not start: ports keep getting taken")


def _wait_port(entry: dict, cfg: dict) -> None:
    """Ждём, пока Serena откроет порт. Умерла на старте или не успела — ошибка."""
    key, port, pid = entry["key"], entry["port"], entry["pid"]
    deadline = time.time() + cfg["start_timeout"]
    while time.time() < deadline:
        if tcp_alive(port):
            return
        if not pid_alive(pid):
            tail = ""
            try:
                tail = (LOGS_DIR / f"serena-{key}.log").read_bytes()[-2000:].decode("utf-8", "replace")
            except OSError:
                pass
            raise RuntimeError(f"serena died at startup, log tail:\n{tail}")
        time.sleep(1.0)
    raise RuntimeError(f"serena did not open port {port} in {cfg['start_timeout']}s "
                       f"(see {LOGS_DIR / ('serena-' + key + '.log')})")


# --- leases ------------------------------------------------------------------

def lease_path_for(key: str, pid: int) -> Path:
    return LEASES_DIR / f"{key}__{pid}.json"


def write_lease(key: str, project_path: Path) -> Path:
    p = lease_path_for(key, os.getpid())
    p.write_text(json.dumps({
        "key": key, "proxy_pid": os.getpid(),
        "project_path": str(project_path), "started_at": time.time(),
    }) + "\n", encoding="utf-8")
    return p


def start_heartbeat(path: Path) -> threading.Event:
    stop = threading.Event()

    def beat():
        while not stop.wait(30):
            try:
                os.utime(path)
            except OSError:
                return

    threading.Thread(target=beat, daemon=True).start()
    return stop


def remove_leases_for_key(key: str) -> None:
    for p in LEASES_DIR.glob(f"{key}__*.json"):
        try:
            p.unlink()
        except OSError:
            pass


def freshest_lease_age(key: str, now: float) -> float | None:
    ages = []
    for p in LEASES_DIR.glob(f"{key}__*.json"):
        try:
            ages.append(now - p.stat().st_mtime)
        except OSError:
            pass
    return min(ages) if ages else None


# --- reaper ------------------------------------------------------------------

def ensure_reaper(cfg: dict) -> None:
    try:
        if REAPER_PATH.exists():
            info = json.loads(REAPER_PATH.read_text(encoding="utf-8"))
            if pid_alive(info.get("pid", -1)):
                return
    except Exception:
        pass
    try:
        log_file = open(LOGS_DIR / "reaper.log", "ab", buffering=0)
        # use pythonw.exe for the reaper to avoid a console window
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pythonw) if pythonw.exists() else sys.executable
        proc = subprocess.Popen(
            [exe, os.path.abspath(__file__), "--reaper"],
            stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
            startupinfo=hidden_startupinfo(),
            close_fds=True,
        )
        log(f"spawned reaper pid={proc.pid}")
    except Exception as exc:
        log(f"reaper spawn failed, continuing without it: {exc}")


def reaper_main() -> int:
    REAPER_PATH.write_text(json.dumps({"pid": os.getpid(), "started_at": time.time()}), encoding="utf-8")
    log("reaper started")
    while True:
        cfg = load_config()
        ttl = float(cfg["ttl_seconds"])
        now = time.time()
        entries = list(REGISTRY_DIR.glob("*.json"))
        if not entries:
            _clean_orphan_leases(set(), now)
            log("registry empty, reaper exits")
            return 0
        known_keys = set()
        for reg_file in entries:
            try:
                entry = json.loads(reg_file.read_text(encoding="utf-8"))
                key = entry["key"]
            except Exception:
                reg_file.unlink(missing_ok=True)
                continue
            known_keys.add(key)
            age = freshest_lease_age(key, now)
            fresh = age is not None and age <= ttl
            grace = now - float(entry.get("started_at", 0)) <= ttl
            if not process_matches(entry):
                log(f"reaping dead entry {key} (pid={entry['pid']})")
                remove_registry(key)
                remove_leases_for_key(key)
            elif not fresh and not grace:
                log(f"reaping idle {key} (pid={entry['pid']}, port={entry['port']})")
                kill_tree(entry["pid"])
                remove_registry(key)
                remove_leases_for_key(key)
        _clean_orphan_leases(known_keys, now)
        time.sleep(60)


def _clean_orphan_leases(known_keys: set, now: float) -> None:
    for p in LEASES_DIR.glob("*.json"):
        key = p.name.split("__", 1)[0]
        if key in known_keys:
            continue
        try:
            if now - p.stat().st_mtime > 3600:
                p.unlink()
        except OSError:
            pass


# --- streamable-http client (прозрачный JSON-RPC форвардер) ------------------

class SerenaHttpSession:
    """Минимальный клиент MCP Streamable HTTP: POST + SSE, session-id, 202."""

    def __init__(self, url: str):
        self.url = url
        self.session_id: str | None = None
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0))

    def _headers(self) -> dict:
        h = {"Accept": "application/json, text/event-stream",
             "Content-Type": "application/json"}
        if self.session_id:
            h["mcp-session-id"] = self.session_id
        return h

    def _capture_sid(self, r: httpx.Response) -> None:
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid

    async def post_no_reply(self, msg: dict) -> None:
        """Нотификации и ответы на серверные запросы (ожидаем 202)."""
        try:
            r = await self.client.post(self.url, json=msg, headers=self._headers())
            self._capture_sid(r)
            if r.status_code >= 400:
                log(f"notification POST -> HTTP {r.status_code}: {r.text[:300]}")
        except Exception as exc:
            log(f"notification POST failed: {exc}")

    async def post_request(self, msg: dict, on_server_msg) -> dict | None:
        """Запрос клиента -> JSON-RPC ответ. on_server_msg — для чужих сообщений."""
        req_id = msg.get("id")
        async with self.client.stream("POST", self.url, json=msg,
                                      headers=self._headers()) as r:
            self._capture_sid(r)
            if r.status_code == 202:
                return None
            if r.status_code >= 400:
                body = (await r.aread())[:500]
                raise RuntimeError(f"HTTP {r.status_code}: {body!r}")
            ctype = r.headers.get("content-type", "")
            if "application/json" in ctype:
                return json.loads((await r.aread()).decode("utf-8"))
            # text/event-stream
            data_lines: list[str] = []
            async for line in r.aiter_lines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif line == "" and data_lines:
                    try:
                        payload = json.loads("\n".join(data_lines))
                    except json.JSONDecodeError:
                        data_lines = []
                        continue
                    data_lines = []
                    if payload.get("id") == req_id and ("result" in payload or "error" in payload):
                        return payload
                    await on_server_msg(payload)
            raise RuntimeError("SSE stream ended without JSON-RPC response")

    async def close(self) -> None:
        try:
            if self.session_id:
                await self.client.delete(self.url, headers=self._headers())
        except Exception:
            pass
        await self.client.aclose()


def req_key(request_id) -> str:
    """Ключ запроса для отмены: id бывает числом или строкой."""
    return json.dumps(request_id, sort_keys=True)


class StdoutWriter:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def send(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        async with self.lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


def _resolve_future(future: asyncio.Future, result=None, exc: BaseException | None = None) -> None:
    if future.done():
        if exc is not None:
            log(f"background start finished after the caller left: {exc!r}")
        return
    if exc is not None:
        future.set_exception(exc)
    else:
        future.set_result(result)


async def run_in_daemon_thread(fn, *args):
    """Блокирующая функция в отдельном daemon-потоке.

    Не asyncio.to_thread: общий пул asyncio.run дожимает при выходе, и прокси, у которого
    клиент ушёл посреди холодного старта, висел бы до конца ensure_server.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def worker():
        try:
            result = fn(*args)
        except BaseException as exc:  # отдаём вызывающему, а не теряем
            loop.call_soon_threadsafe(_resolve_future, future, None, exc)
        else:
            loop.call_soon_threadsafe(_resolve_future, future, result)

    threading.Thread(target=worker, name="serena-ensure", daemon=True).start()
    return await future


async def pump_stdin(queue: asyncio.Queue) -> None:
    loop = asyncio.get_running_loop()

    def reader():
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            loop.call_soon_threadsafe(queue.put_nowait, line)
        loop.call_soon_threadsafe(queue.put_nowait, None)

    await loop.run_in_executor(None, reader)


# --- bridge ------------------------------------------------------------------

class Bridge:
    def __init__(self, project_path: Path, cfg: dict):
        self.project_path = project_path
        self.cfg = cfg
        self.entry: dict | None = None
        self.session: SerenaHttpSession | None = None
        self.writer = StdoutWriter()
        self.inflight: dict[str, asyncio.Task] = {}
        self.tool_params: dict[str, set[str]] = {}  # tool -> параметры из tools/list (для алиасов)
        self.client_init: dict = {}              # params клиентского initialize
        self.ready = asyncio.Event()             # сессия к бэкенду открыта
        self.start_error: str | None = None
        self._start_task: asyncio.Task | None = None
        self._connect_lock = asyncio.Lock()      # один коннект за раз, общий на все запросы
        self._generation = 0                     # растёт на каждый успешный коннект
        self._lease_key: str | None = None
        self._lease_path: Path | None = None
        self._stop_hb: threading.Event | None = None

    # --- старт инстанса в фоне ---------------------------------------------

    def start_background(self) -> asyncio.Task:
        """Фоновый старт инстанса. Новый — только если предыдущий упал или был отменён."""
        task = self._start_task
        if task is None or task.cancelled() or (task.done() and task.exception() is not None):
            return self._begin(force_restart=False)
        return task

    def _begin(self, force_restart: bool, since: int | None = None) -> asyncio.Task:
        """Начать подключение в фоне. since — поколение сессии, на котором упал запрос:
        если оно уже сменилось, подключился кто-то другой, повторять не надо."""
        self.ready.clear()
        self.start_error = None
        task = asyncio.create_task(self._connect(force_restart, since))
        task.add_done_callback(self._start_done)
        self._start_task = task
        return task

    async def _connect(self, force_restart: bool, since: int | None) -> None:
        async with self._connect_lock:
            if since is not None and self._generation != since:
                self.ready.set()  # уже переподключился другой запрос
                return
            try:
                await self._connect_once(force_restart)
            except Exception as exc:
                self.start_error = str(exc) or repr(exc)
                raise
            self._generation += 1
            self.start_error = None
            self.ready.set()

    def _start_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()  # снимаем "exception was never retrieved"
        if exc:
            log(f"backend start failed: {exc!r}")

    async def _connect_once(self, force_restart: bool) -> None:
        # ensure_server блокирующий (ждёт порт до start_timeout) — уводим с event loop
        entry = await run_in_daemon_thread(ensure_server, self.project_path, self.cfg, force_restart)
        url = f"http://127.0.0.1:{entry['port']}/mcp"
        old = self.session
        self.session = SerenaHttpSession(url)
        if old:
            await old.close()
        self.entry = entry
        self._take_lease(entry["key"])
        try:
            await self._open_backend_session()
        except BaseException:
            await self.session.close()  # недоподнятую сессию не оставляем
            raise

    async def _open_backend_session(self) -> None:
        """Сессию к Serena держит прокси: свой initialize + notifications/initialized."""
        init = {
            "jsonrpc": "2.0",
            "id": "pool-init",
            "method": "initialize",
            "params": {
                "protocolVersion": protocol_version(self.client_init),
                "capabilities": self.client_init.get("capabilities") or {},
                "clientInfo": {"name": "serena-pool", "version": __version__},
            },
        }
        resp = await asyncio.wait_for(self.session.post_request(init, self._on_server_msg),
                                      timeout=req_timeout(self.cfg))
        if resp is None or "error" in resp:
            raise RuntimeError(f"backend initialize failed: {resp}")
        await self.session.post_no_reply({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def reconnect(self, since: int) -> None:
        """Сессия умерла. Переподключается первый запрос, остальные ждут его и повторяют на новой сессии.

        Через shield: отмена этого запроса не должна отменять общий старт, на котором ждут другие.
        """
        log("reconnecting to serena")
        try:
            await asyncio.shield(self._begin(force_restart=False, since=since))
        except Exception as exc:
            log(f"soft reconnect failed ({exc}), force restart")
            await asyncio.shield(self._begin(force_restart=True, since=since))

    async def wait_ready(self, timeout: float | None) -> bool:
        """Дождаться готовности бэкенда. False — ещё поднимается; исключение — старт упал.
        Старт идёт дальше в фоне, даже если ожидание снято по таймауту или отмене."""
        task = self.start_background()
        try:
            if timeout is None:
                await asyncio.shield(task)
            else:
                await asyncio.wait_for(asyncio.shield(task), timeout)
        except asyncio.TimeoutError:
            return False
        return True

    # --- lease ----------------------------------------------------------------

    def _take_lease(self, key: str) -> None:
        """Пока lease свежий, reaper инстанс не тронет."""
        if self._lease_key == key:
            return
        self._drop_lease()
        self._lease_key = key
        self._lease_path = write_lease(key, self.project_path)
        self._stop_hb = start_heartbeat(self._lease_path)

    def _drop_lease(self) -> None:
        if self._stop_hb is not None:
            self._stop_hb.set()
            self._stop_hb = None
        if self._lease_path is not None:
            try:
                self._lease_path.unlink()
            except OSError:
                pass
            self._lease_path = None
        self._lease_key = None

    # --- ответы прокси ----------------------------------------------------------

    def _init_result(self, req_id) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": protocol_version(self.client_init),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "serena-pool", "version": __version__},
                "instructions": PROXY_INSTRUCTIONS,
            },
        }

    def _health_result(self) -> dict:
        task = self._start_task
        if self.ready.is_set():
            state = "ready"
        elif task is not None and task.done() and not task.cancelled() and task.exception() is not None:
            state = "failed"
        else:
            state = "starting"
        entry = self.entry or {}
        payload = {
            "proxy": {"pid": os.getpid(), "version": __version__, "transport": "stdio"},
            "project": str(self.project_path),
            "context": resolve_context(self.cfg),
            "state": state,
            "error": self.start_error,
            "instance": None if not entry else {
                "key": entry.get("key"),
                "port": entry.get("port"),
                "pid": entry.get("pid"),
                "listens": tcp_alive(entry.get("port", 0), 0.3),
                "uptime_seconds": round(time.time() - float(entry.get("started_at", time.time()))),
            },
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    def _add_proxy_tools(self, resp: dict) -> None:
        tools = (resp.get("result") or {}).get("tools")
        if not isinstance(tools, list):
            return
        for tool in tools:  # запоминаем параметры: алиасы применяем только к известным схемам
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                continue
            properties = (tool.get("inputSchema") or {}).get("properties")
            if isinstance(properties, dict):
                self.tool_params[tool["name"]] = set(properties)
        tools.append(HEALTH_TOOL_SCHEMA)
        self.tool_params[HEALTH_TOOL] = set()

    def _prepare_call(self, msg: dict) -> tuple[dict, list[str]]:
        """Гигиена аргументов на границе: алиасы опечаток и предупреждение о путях вне проекта."""
        params = dict(msg.get("params") or {})
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            return msg, []
        tool = params.get("name")
        args, renames = normalize_arguments(tool, arguments, self.tool_params.get(tool))
        warnings = []
        if renames:
            warnings.append(f"serena-pool: call arguments were renamed ({'; '.join(renames)}). "
                            "Pass canonical names.")
        foreign = foreign_paths(args, self.project_path)
        if foreign:
            warnings.append(f"serena-pool: an argument path is outside the project root "
                            f"{self.project_path}: {', '.join(foreign)}. The call was sent as is.")
        for warning in warnings:
            log(f"{tool}: {warning}")
        params["arguments"] = args
        return {**msg, "params": params}, warnings

    async def _on_server_msg(self, payload: dict) -> None:
        """Сообщения сервера, пришедшие в чужом SSE-потоке."""
        if "method" in payload and "id" in payload:  # серверный запрос
            if payload["method"] == "ping":
                reply = {"jsonrpc": "2.0", "id": payload["id"], "result": {}}
            else:
                reply = {"jsonrpc": "2.0", "id": payload["id"],
                         "error": {"code": -32601, "message": "method not found (pool proxy)"}}
            await self.session.post_no_reply(reply)
        elif "method" in payload:  # нотификация (progress, logging) — клиенту
            await self.writer.send(payload)

    async def _forward(self, msg: dict) -> dict | None:
        """Запрос к бэкенду. Обрыв связи — переподключаемся и повторяем один раз.
        Таймаут не повторяем: инструмент мог уже выполниться, второй запуск опасен."""
        timeout = req_timeout(self.cfg)
        since = self._generation
        try:
            return await asyncio.wait_for(self.session.post_request(msg, self._on_server_msg), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"no answer in {timeout}s; the request was not retried") from exc
        except (httpx.TransportError, RuntimeError) as exc:
            log(f"request {msg.get('method')} failed ({exc!r}), reconnecting")
            await self.reconnect(since)
            try:
                return await asyncio.wait_for(self.session.post_request(msg, self._on_server_msg), timeout=timeout)
            except asyncio.TimeoutError as exc2:
                raise RuntimeError(f"no answer in {timeout}s; the request was not retried") from exc2

    async def handle_request(self, msg: dict) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        warnings: list[str] = []
        try:
            if method == "initialize":  # отвечает прокси: клиент не ждёт холодного старта
                self.client_init = msg.get("params") or {}
                await self.writer.send(self._init_result(req_id))
                return
            if method == "ping":
                await self.writer.send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                return
            if method == "tools/call" and (msg.get("params") or {}).get("name") == HEALTH_TOOL:
                await self.writer.send({"jsonrpc": "2.0", "id": req_id, "result": self._health_result()})
                return
            if method == "tools/call":
                if not await self.wait_ready(ready_timeout(self.cfg)):
                    await self.writer.send(not_ready_result(req_id, self.project_path))
                    return
                msg, warnings = self._prepare_call(msg)
            else:
                await self.wait_ready(None)  # tools/list ждёт бэкенд без своего дедлайна
            resp = await self._forward(msg)
        except Exception as exc:
            log(f"request {method} failed: {exc!r}")
            resp = {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32000, "message": f"serena pool proxy: {exc}"}}
        if resp is None:
            return
        if method == "tools/list":
            self._add_proxy_tools(resp)
        if method == "tools/call":
            for warning in warnings:
                append_warning(resp, warning)
            log(f"tools/call {(msg.get('params') or {}).get('name')} id={req_id} -> {call_outcome(resp)}")
        await self.writer.send(resp)

    def cancel_request(self, request_id) -> None:
        """notifications/cancelled: снять задачу запроса. Ответа клиенту не будет — как и у Serena."""
        task = self.inflight.get(req_key(request_id))
        if task is None:
            log(f"cancellation: request {request_id!r} is not running")
            return
        task.cancel()
        log(f"cancelled request {request_id!r}")

    async def handle_notification(self, msg: dict) -> None:
        method = msg.get("method")
        if method == "notifications/initialized":
            return  # сессию к бэкенду держит прокси, свой initialized он уже отправил
        if method == "notifications/cancelled":
            self.cancel_request((msg.get("params") or {}).get("requestId"))
        if not self.ready.is_set():
            log(f"dropping {method}: backend session is not ready")
            return
        # отмену отправляем и бэкенду: он снимет сам инструмент, а не только наш HTTP-запрос
        await self.session.post_no_reply(msg)

    async def run(self) -> None:
        self.start_background()  # старт в фоне: initialize и ping отвечают сразу
        ensure_reaper(self.cfg)
        queue: asyncio.Queue = asyncio.Queue()
        stdin_task = asyncio.create_task(pump_stdin(queue))
        pending: set[asyncio.Task] = set()

        def spawn(coro, req_id=None):
            t = asyncio.create_task(coro)
            pending.add(t)
            t.add_done_callback(pending.discard)
            if req_id is not None:  # запрос можно отменить по notifications/cancelled
                key = req_key(req_id)
                self.inflight[key] = t
                t.add_done_callback(
                    lambda done, key=key: self.inflight.pop(key, None) if self.inflight.get(key) is done else None)

        try:
            while True:
                line = await queue.get()
                if line is None:  # EOF — клиент закрыл сессию
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log(f"bad json from client: {line[:200]!r}")
                    continue
                if "method" in msg and "id" in msg:
                    spawn(self.handle_request(msg), msg["id"])
                elif "method" in msg:
                    spawn(self.handle_notification(msg))
                else:
                    log("dropping client->server response (no forwarded server requests)")
        finally:
            stdin_task.cancel()
            for t in pending:
                t.cancel()
            if self._start_task is not None and not self._start_task.done():
                self._start_task.cancel()
            self._drop_lease()
            if self.session:
                await self.session.close()


def proxy_main() -> int:
    cfg = load_config()
    project_path = find_project_root(Path.cwd())
    log(f"project root: {project_path}")
    bridge = Bridge(project_path, cfg)
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log(f"fatal: {exc}")
        return 1
    return 0


def cli_main(args) -> int:
    """Команды над инстансами: status, ensure, stop, restart."""
    cfg = load_config()
    try:
        if args.command == "status":
            instances = [describe_instance(entry) for entry in registry_entries()]
            if args.json:
                print(json.dumps(instances, ensure_ascii=False, indent=2))
            elif not instances:
                print("no instances")
            else:
                for i in instances:
                    state = "alive" if i["pidAlive"] else "dead"
                    port = "listening" if i["listens"] else "port closed"
                    print(f"{i['key']}  port={i['port']}  pid={i['pid']}  {state}, {port}  "
                          f"mem={i['memoryMB']}MB  up={i['uptimeSeconds']}s  leases={i['leases']}  "
                          f"{i['project']} [{i['context']}]")
            return 0

        if args.command == "stop":
            if not args.all and not args.project:
                print("stop: pass a project path or --all", file=sys.stderr)
                return 2
            project = None if args.all else find_project_root(Path(args.project).resolve())
            stopped = stop_instances(project)
            for entry in stopped:
                verb = "stopped" if entry.get("_killed") else "dropped stale record"
                print(f"{verb} {entry.get('key')} pid={entry.get('pid')} "
                      f"port={entry.get('port')} {entry.get('project_path')}")
            if not stopped:
                print("nothing to stop")
            return 0

        project = find_project_root(Path(args.project).resolve())
        if not project.is_dir():
            print(f"serena-pool {args.command}: not a directory: {project}", file=sys.stderr)
            return 2
        if args.command == "restart":
            stop_instances(project)
        entry = ensure_server(project, cfg)
        print(f"port {entry['port']} pid {entry['pid']} "
              f"({entry['project_path']}, context {entry['context']})")
        return 0
    except Exception as exc:
        print(f"serena-pool {args.command}: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Serena pool proxy / reaper / instance CLI")
    parser.add_argument("--reaper", action="store_true", help="run idle-TTL reaper loop")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("status", help="show pool instances")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p = sub.add_parser("ensure", help="start an instance for a project (warm-up)")
    p.add_argument("project")
    p = sub.add_parser("stop", help="stop instances of a project, or every instance")
    p.add_argument("project", nargs="?")
    p.add_argument("--all", action="store_true", help="stop every instance on the machine")
    p = sub.add_parser("restart", help="stop and start again: reloads the project model")
    p.add_argument("project")
    args = parser.parse_args()
    if args.reaper:
        return reaper_main()
    if args.command:
        return cli_main(args)
    return proxy_main()


if __name__ == "__main__":
    sys.exit(main())
