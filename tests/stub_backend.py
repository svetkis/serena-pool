#!/usr/bin/env python3
"""Заглушка Serena для тестов serena-pool: минимальный streamable-http MCP сервер.

Прокси запускает `[exe, "start-mcp-server", "--transport", ...]` с cwd проекта, поэтому
тесты кладут копию этого файла в проект под именем `start-mcp-server` (без расширения):
интерпретатор берёт первый аргумент как файл скрипта. Здесь argparse выбирает --port и --project,
остальные аргументы прокси игнорирует.

Env:
  STUB_LOG            куда писать лог запросов
  STUB_START_DELAY    секунд молчания до открытия порта (холодный старт)
  STUB_FAIL_START     если задан — умереть сразу на старте
  STUB_DIE_ONCE_FILE  если файла нет — создать и умереть на первом tools/call (падение бэкенда)
"""
import argparse
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = open(os.environ.get("STUB_LOG", "stub.log"), "a", buffering=1, encoding="utf-8")


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, file=LOG, flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, payload, extra=None):
        self._send(200, json.dumps(payload).encode("utf-8"), extra)

    def do_DELETE(self):
        self._send(200, b"{}", {"mcp-session-id": "stub-1"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        msg = json.loads(raw or b"{}")
        method = msg.get("method")
        log("REQ", method, raw.decode("utf-8", "replace")[:400])

        if method == "initialize":
            self._json({
                "jsonrpc": "2.0", "id": msg.get("id"),
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "stub-serena", "version": "0.0.1"},
                },
            }, {"mcp-session-id": "stub-1"})
            return

        if method and method.startswith("notifications/"):
            self._send(202)
            return

        if method == "tools/list":
            tools = [
                {"name": "echo", "description": "echo args",
                 "inputSchema": {"type": "object", "properties": {
                     "relative_path": {"type": "string"}, "text": {"type": "string"}}}},
                {"name": "sleep", "description": "sleep N seconds",
                 "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
            ]
            self._json({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": tools}})
            return

        if method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "sleep":
                time.sleep(float(args.get("seconds", 1)))
            die_once = os.environ.get("STUB_DIE_ONCE_FILE")
            if die_once and not os.path.exists(die_once):
                open(die_once, "w").close()
                log("DYING on first tools/call")
                os._exit(1)
            text = json.dumps({"tool": name, "args": args}, ensure_ascii=False)
            self._json({"jsonrpc": "2.0", "id": msg.get("id"),
                        "result": {"content": [{"type": "text", "text": text}]}})
            return

        self._json({"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32601, "message": "method not found"}})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", nargs="?")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--project")
    args, _ = parser.parse_known_args()
    if os.environ.get("STUB_FAIL_START"):
        log("FAILING start on purpose")
        raise SystemExit(1)
    delay = float(os.environ.get("STUB_START_DELAY", 0))
    if delay:
        log(f"cold start: sleeping {delay}s before listening on {args.port}")
        time.sleep(delay)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    log(f"LISTENING port={args.port} project={args.project}")
    server.serve_forever()


if __name__ == "__main__":
    main()
