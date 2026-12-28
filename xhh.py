"""小黑盒帖子抓取。Cookie 只从本地文件读取，不写入 data.json。"""

import hashlib
import json
import os
import re
import secrets
import string
import time

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIE_FILE = os.path.join(BASE_DIR, "xhh_cookie.txt")
LINKS_FILE = os.path.join(BASE_DIR, "xhh_links.json")

KEY = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"
HEX = string.hexdigits.upper()[:16]
LINK_TREE_PATH = "/bbs/app/link/tree"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.xiaoheihe.cn/",
    "Origin": "https://www.xiaoheihe.cn",
    "Accept": "application/json, text/plain, */*",
}


def _s3(value):
    return ((value << 1) ^ 0x1B) & 0xFF if value & 0x80 else (value << 1) & 0xFF


def _pc(value):
    return _s3(value) ^ value


def _sf(value):
    return _pc(_s3(value))


def _bh(value):
    return _sf(_pc(_s3(value)))


def _lg(value):
    return _bh(value) ^ _sf(value) ^ _pc(value)


def _qwe(codes):
    mixed = [0, 0, 0, 0]
    mixed[0] = _lg(codes[0]) ^ _bh(codes[1]) ^ _sf(codes[2]) ^ _pc(codes[3])
    mixed[1] = _pc(codes[0]) ^ _lg(codes[1]) ^ _bh(codes[2]) ^ _sf(codes[3])
    mixed[2] = _sf(codes[0]) ^ _pc(codes[1]) ^ _lg(codes[2]) ^ _bh(codes[3])
    mixed[3] = _bh(codes[0]) ^ _sf(codes[1]) ^ _pc(codes[2]) ^ _lg(codes[3])
    # 原算法会原地改前 4 位，后面求和要用到这个副作用
    codes[:4] = mixed
    return codes


def _qm(text, table=KEY, size=0):
    source = table[:size] if size != 0 else table
    return "".join(source[ord(ch) % len(source)] for ch in text)


def _wm(text, table=KEY):
    return "".join(table[ord(ch) % len(table)] for ch in text)


def _wwe(parts):
    width = max(len(part) for part in parts)
    return "".join(part[i] for i in range(width) for part in parts if i < len(part))


def _normalize_path(url_path):
    path = url_path.split("?", 1)[0]
    return "/" + "/".join(seg for seg in path.split("/") if seg) + "/"


def make_hkey(url_path, timestamp, nonce):
    path = _normalize_path(url_path)
    seed = _wwe([
        _qm(str(timestamp), KEY, -2),
        _wm(path),
        _wm(nonce),
    ])[:20]
    digest = hashlib.md5(seed.encode("utf-8")).hexdigest()
    codes = [ord(ch) for ch in digest[-6:]]
    check = str(sum(_qwe(codes)) % 100).rjust(2, "0")
    return _qm(digest[:5], KEY, -4) + check


def make_nonce(length=32):
    return "".join(secrets.choice(HEX) for _ in range(length))


def load_links():
    if not os.path.exists(LINKS_FILE):
        return []
    with open(LINKS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    links = []
    for item in data.get("links") or []:
        link_id = extract_link_id(item)
        if link_id:
            links.append({
                "link_id": link_id,
                "url": f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}",
            })
    return links


def extract_link_id(value):
    text = str(value or "").strip()
    matched = re.search(r"/link/(\d+)", text)
    if matched:
        return matched.group(1)
    if text.isdigit():
        return text
    return ""


def load_cookie():
    if not os.path.exists(COOKIE_FILE):
        return ""
    with open(COOKIE_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


def save_cookie(cookie):
    cookie = (cookie or "").strip()
    with open(COOKIE_FILE, "w", encoding="utf-8") as f:
        f.write(cookie + ("\n" if cookie else ""))
    os.chmod(COOKIE_FILE, 0o600)


def _signed_params(path, extra):
    timestamp = int(time.time())
    nonce = make_nonce()
    params = {
        "os_type": "web",
        "app": "heybox",
        "client_type": "web",
        "version": "999.0.4",
        "web_version": "2.5",
        "x_client_type": "web",
        "x_app": "heybox_website",
        "x_os_type": "Windows",
        "device_id": "fb1a7d6a36e84c0e9c2d4b8a1f0e7c65",
        "hkey": make_hkey(path, timestamp, nonce),
        "_time": timestamp,
        "nonce": nonce,
    }
    params.update(extra)
    return params


def _cookie_invalid(status_code, payload, final_url):
    if status_code in (401, 403):
        return True
    if "login" in (final_url or "").lower():
        return True
    status = str((payload or {}).get("status") or "").lower()
    msg = str((payload or {}).get("msg") or "")
    if status in ("show_captcha", "login", "relogin"):
        return True
    if any(word in msg for word in ("未登录", "请登录", "登录失效", "重新登录")):
        return True
    return False


def _to_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _extract_comments(result, link_id):
    comments = []
    for floor in result.get("comments") or []:
        items = floor.get("comment") if isinstance(floor, dict) else None
        if not items:
            continue
        item = items[0] if isinstance(items, list) else items
        if not isinstance(item, dict):
            continue
        user = item.get("user") or {}
        comment_id = str(item.get("commentid") or item.get("comment_id") or "")
        text = str(item.get("text") or "").strip()
        if not comment_id or not text:
            continue
        comments.append({
            "id": f"xhh_{link_id}_{comment_id}",
            "author": user.get("username") or "未知用户",
            "text": text,
            "time": str(item.get("create_at") or item.get("time") or ""),
        })
    return comments[:8]


def fetch_link(link_id, cookie):
    """抓取单个小黑盒帖子。返回 (帖子数据, 是否判定 Cookie 失效)。"""
    params = _signed_params(LINK_TREE_PATH, {
        "link_id": link_id,
        "page": 1,
        "limit": 20,
        "is_first": 1,
        "owner_only": 0,
        "index": 1,
        "sort_filter": "time_desc",
    })
    headers = dict(HEADERS)
    if cookie:
        headers["Cookie"] = cookie
    resp = requests.get(
        "https://api.xiaoheihe.cn" + LINK_TREE_PATH,
        params=params,
        headers=headers,
        timeout=20,
    )
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if _cookie_invalid(resp.status_code, payload, resp.url):
        return None, True
    if str(payload.get("status") or "") != "ok":
        raise RuntimeError(payload.get("msg") or f"小黑盒接口状态异常: {payload.get('status')}")

    result = payload.get("result") or {}
    link = result.get("link") or {}
    comments = _extract_comments(result, link_id)
    post = {
        "link_id": str(link_id),
        "url": f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}",
        "title": link.get("title") or f"小黑盒帖子 {link_id}",
        "views": _to_int(link.get("click") or link.get("view_num")),
        "likes": _to_int(link.get("link_award_num") or link.get("award_num")),
        "comments": _to_int(link.get("comment_num") or result.get("total_floor_num")),
        "author": ((link.get("user") or {}).get("username") or ""),
        "recent_comments": comments,
        "ok": True,
    }
    return post, False


def fetch_all(cookie=None):
    """抓取配置中的全部帖子，并给出 Cookie 状态。"""
    cookie = load_cookie() if cookie is None else (cookie or "").strip()
    links = load_links()
    if not cookie:
        return {
            "cookie_status": "missing",
            "posts": [
                {
                    "link_id": item["link_id"],
                    "url": item["url"],
                    "title": f"小黑盒帖子 {item['link_id']}",
                    "ok": False,
                }
                for item in links
            ],
        }

    posts = []
    expired = False
    for item in links:
        try:
            post, invalid = fetch_link(item["link_id"], cookie)
        except Exception as exc:
            posts.append({
                "link_id": item["link_id"],
                "url": item["url"],
                "title": f"小黑盒帖子 {item['link_id']}",
                "ok": False,
                "error": str(exc),
            })
            continue
        if invalid:
            expired = True
            posts.append({
                "link_id": item["link_id"],
                "url": item["url"],
                "title": f"小黑盒帖子 {item['link_id']}",
                "ok": False,
            })
            continue
        posts.append(post)

    if expired:
        status = "expired"
    elif posts and all(post.get("ok") for post in posts):
        status = "ok"
    else:
        status = "expired" if not any(post.get("ok") for post in posts) else "ok"
    return {"cookie_status": status, "posts": posts}


def test_cookie(cookie):
    """用第一条配置链接验证 Cookie 是否可用。"""
    links = load_links()
    if not links:
        return False, "未配置小黑盒页面"
    try:
        post, invalid = fetch_link(links[0]["link_id"], cookie)
    except Exception as exc:
        return False, str(exc)
    if invalid or not post:
        return False, "Cookie 无效或已过期"
    return True, post.get("title") or "验证成功"
