"""轻量 Cookie 更新接口。只监听本机，由 Nginx 反代到 /api/。"""

import fcntl
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import xhh

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
DATA_FILE = os.path.join(BASE_DIR, "data.json")
LOCK_FILE = os.path.join(BASE_DIR, ".monitor.lock")
HOST = "127.0.0.1"
PORT = 8787
MAX_BODY_BYTES = 65536
RATE_WINDOW_SEC = 300
RATE_MAX_FAILS = 10
ALLOWED_ORIGINS = {
    "http://120.24.174.48:8080",
    "http://120.24.174.48",
    "http://127.0.0.1:8080",
    "http://localhost:8080",
}

_ADMIN_TOKEN = None
_RATE_LOCK = threading.Lock()
_FAILED_ATTEMPTS = {}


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


def get_admin_token():
    global _ADMIN_TOKEN
    if not _ADMIN_TOKEN:
        _ADMIN_TOKEN = ensure_admin_token()
    return _ADMIN_TOKEN


def _is_rate_limited(client_ip):
    now = time.monotonic()
    with _RATE_LOCK:
        recent = [t for t in _FAILED_ATTEMPTS.get(client_ip, []) if now - t < RATE_WINDOW_SEC]
        if recent:
            _FAILED_ATTEMPTS[client_ip] = recent
        else:
            _FAILED_ATTEMPTS.pop(client_ip, None)
        return len(recent) >= RATE_MAX_FAILS


def _record_auth_failure(client_ip):
    now = time.monotonic()
    with _RATE_LOCK:
        recent = [t for t in _FAILED_ATTEMPTS.get(client_ip, []) if now - t < RATE_WINDOW_SEC]
        recent.append(now)
        _FAILED_ATTEMPTS[client_ip] = recent


def _clear_auth_failures(client_ip):
    with _RATE_LOCK:
        _FAILED_ATTEMPTS.pop(client_ip, None)


def _refresh_dashboard_xhh_status(cookie):
    """Cookie 验证通过后尽量立刻刷新 data.json 里的 xhh 状态，避免看板多等 5 分钟。"""
    if not os.path.exists(DATA_FILE):
        return False
    lock_fp = None
    try:
        lock_fp = open(LOCK_FILE, "w")
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if lock_fp:
            lock_fp.close()
        return False

    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        previous_posts = ((data.get("xhh") or {}).get("posts") or [])
        result = xhh.fetch_all(cookie=cookie, previous_posts=previous_posts)
        for post in result.get("posts") or []:
            post.pop("floor_child_nums", None)
        data["xhh"] = result
        tmp_path = f"{DATA_FILE}.api.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, DATA_FILE)
        return True
    except Exception as exc:
        print("[xhh-api] 刷新 data.json 失败:", exc)
        return False
    finally:
        if lock_fp:
            lock_fp.close()


class CookieHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print("[xhh-api]", format % args)

    def _client_ip(self):
        forwarded = (self.headers.get("X-Real-IP") or "").strip()
        if forwarded:
            return forwarded
        return self.client_address[0] if self.client_address else "unknown"

    def _origin(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            return origin
        return ""

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        allowed_origin = self._origin()
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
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

        client_ip = self._client_ip()
        if _is_rate_limited(client_ip):
            self._send(429, {"ok": False, "error": "失败次数过多，请 5 分钟后再试"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, {"ok": False, "error": "Content-Length 不合法"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(413, {"ok": False, "error": "请求体过大"})
            return

        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return

        token = (
            self.headers.get("X-Admin-Token")
            or payload.get("admin_token")
            or ""
        ).strip()
        if not token or not secrets.compare_digest(token, get_admin_token()):
            _record_auth_failure(client_ip)
            self._send(401, {"ok": False, "error": "管理密码不正确"})
            return

        _clear_auth_failures(client_ip)
        cookie = str(payload.get("cookie") or "").strip()
        if not cookie:
            self._send(400, {"ok": False, "error": "Cookie 不能为空"})
            return

        # 先测试通过再落盘，避免无效 Cookie 覆盖掉原有有效配置
        valid, message = xhh.test_cookie(cookie)
        if not valid:
            self._send(200, {
                "ok": False,
                "valid": False,
                "message": message,
            })
            return

        xhh.save_cookie(cookie)
        refreshed = _refresh_dashboard_xhh_status(cookie)
        self._send(200, {
            "ok": True,
            "valid": True,
            "refreshed": refreshed,
            "message": message,
        })


def main():
    get_admin_token()
    server = ThreadingHTTPServer((HOST, PORT), CookieHandler)
    print(f"xhh cookie api listening on {HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
