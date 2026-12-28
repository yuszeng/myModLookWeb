"""轻量 Cookie 更新接口。只监听本机，由 Nginx 反代到 /api/。"""

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import xhh

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
HOST = "127.0.0.1"
PORT = 8787
ALLOWED_ORIGINS = {
    "http://120.24.174.48:8080",
    "http://120.24.174.48",
    "http://127.0.0.1:8080",
    "http://localhost:8080",
}


def load_dotenv(path):
    values = {}
    if not os.path.exists(path):
        return values
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'").strip('"')
    return values


def ensure_admin_token():
    """没有 ADMIN_TOKEN 时生成一个，只写进服务器 .env。"""
    values = load_dotenv(ENV_FILE)
    token = values.get("ADMIN_TOKEN", "").strip()
    if token:
        return token

    token = secrets.token_urlsafe(24)
    lines = []
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    lines.append(f"ADMIN_TOKEN={token}")
    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(ENV_FILE, 0o600)
    print("已生成 ADMIN_TOKEN 并写入 .env")
    return token


ADMIN_TOKEN = ensure_admin_token()


class CookieHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print("[xhh-api]", format % args)

    def _origin(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            return origin
        return "http://120.24.174.48:8080"

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", self._origin())
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200, {"ok": True})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/xhh-cookie":
            self._send(404, {"ok": False, "error": "接口不存在"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self._send(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return

        token = (
            self.headers.get("X-Admin-Token")
            or payload.get("admin_token")
            or ""
        ).strip()
        if not token or token != ADMIN_TOKEN:
            self._send(401, {"ok": False, "error": "管理密码不正确"})
            return

        cookie = str(payload.get("cookie") or "").strip()
        if not cookie:
            self._send(400, {"ok": False, "error": "Cookie 不能为空"})
            return

        xhh.save_cookie(cookie)
        valid, message = xhh.test_cookie(cookie)
        self._send(200, {
            "ok": valid,
            "valid": valid,
            "message": message,
        })


def main():
    server = ThreadingHTTPServer((HOST, PORT), CookieHandler)
    print(f"xhh cookie api listening on {HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
