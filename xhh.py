"""小黑盒帖子抓取。Cookie 只从本地文件读取，不写入 data.json。"""

import hashlib
import json
import os
import re
import secrets
import string
import time
from datetime import datetime, timedelta, timezone

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIE_FILE = os.path.join(BASE_DIR, "xhh_cookie.txt")
LINKS_FILE = os.path.join(BASE_DIR, "xhh_links.json")
EMOJI_DIR = os.path.join(BASE_DIR, "emojis")

KEY = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"
HEX = string.hexdigits.upper()[:16]
LINK_TREE_PATH = "/bbs/app/link/tree"
SUB_COMMENT_PATH = "/bbs/app/comment/sub/comments"
EMOJI_LIST_PATH = "/bbs/app/api/emojis/list"
# 主楼按发帖时间排序，旧楼不会因为新回复被顶上来。页数要放开，否则旧楼的新楼中楼会漏掉。
MAX_FLOOR_PAGES = 50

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

# 复用 TCP/TLS 长连接，减少多帖翻页与楼中楼请求的握手开销
_SESSION = requests.Session()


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
    """原子写入 Cookie 文件并限定仅本机属主可读。"""
    cookie = (cookie or "").strip()
    tmp_path = f"{COOKIE_FILE}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(cookie + ("\n" if cookie else ""))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, COOKIE_FILE)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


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


def _format_comment_time(value):
    """小黑盒评论时间是秒级时间戳，看板统一显示北京时间。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.isdigit():
        ts = int(text)
        # 兼容偶发的毫秒时间戳
        if ts > 10**12:
            ts //= 1000
        if ts > 0:
            return datetime.fromtimestamp(
                ts, timezone(timedelta(hours=8))
            ).strftime("%Y-%m-%d %H:%M")
    return text


def _floor_comment_items(floor):
    """一层楼里第一项是主评论，后面可能带楼中楼回复。"""
    items = floor.get("comment") if isinstance(floor, dict) else None
    if isinstance(items, dict):
        return [items]
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    return []


def _reply_username(item):
    reply = item.get("replyuser") or item.get("reply_user") or {}
    if isinstance(reply, dict):
        return str(reply.get("username") or "").strip()
    return str(reply or "").strip()


def _comment_record(item, link_id, post_url, source, root_comment_id=""):
    user = item.get("user") or {}
    comment_id = str(item.get("commentid") or item.get("comment_id") or "")
    text = str(item.get("text") or "").strip()
    if not comment_id or not text:
        return None
    record = {
        "id": f"xhh_{link_id}_{comment_id}",
        "source": source,
        "author": user.get("username") or "未知用户",
        "avatar": user.get("avatar") or user.get("avartar") or "",
        "is_author": bool(item.get("is_link_owner")),
        "text": text,
        "time": _format_comment_time(item.get("create_at") or item.get("time")),
        "url": post_url,
        # 同一楼的主评论和楼中楼共用 root_id，页面才能聚合成一条
        "root_id": f"xhh_{link_id}_{root_comment_id or comment_id}",
    }
    reply_to = _reply_username(item)
    if reply_to:
        record["reply_to"] = reply_to
    return record


def _signed_get(path, extra, cookie, timeout=20):
    params = _signed_params(path, extra)
    headers = dict(HEADERS)
    if cookie:
        headers["Cookie"] = cookie
    resp = _SESSION.get(
        "https://api.xiaoheihe.cn" + path,
        params=params,
        headers=headers,
        timeout=timeout,
    )
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    return resp, payload


def fetch_sub_comments(link_id, root_comment_id, cookie):
    """主楼接口只带回部分楼中楼，缺的回复再按根评论补齐。"""
    items = []
    seen_ids = set()
    lastval = ""
    for _ in range(8):
        extra = {
            "link_id": str(link_id),
            "root_comment_id": str(root_comment_id),
            "limit": 20,
        }
        if lastval:
            extra["lastval"] = lastval
        resp, payload = _signed_get(SUB_COMMENT_PATH, extra, cookie)
        if _cookie_invalid(resp.status_code, payload, resp.url):
            break
        if str(payload.get("status") or "") != "ok":
            break
        result = payload.get("result") or {}
        batch = result.get("comments") or []
        new_items = []
        for raw in batch:
            item = raw
            if isinstance(raw, dict) and isinstance(raw.get("comment"), list) and raw.get("comment"):
                item = raw.get("comment")[0]
            if not isinstance(item, dict):
                continue
            comment_id = str(item.get("commentid") or item.get("comment_id") or "")
            if not comment_id or comment_id in seen_ids:
                continue
            seen_ids.add(comment_id)
            new_items.append(item)
            items.append(item)
        if not result.get("has_more") or not new_items:
            break
        lastval = str(result.get("lastval") or new_items[-1].get("commentid") or "")
        if not lastval:
            break
    return items


def _previous_replies_by_root(previous_comments):
    grouped = {}
    for comment in previous_comments or []:
        root_id = str(comment.get("root_id") or "")
        comment_id = str(comment.get("id") or "")
        if not root_id or not comment_id or comment_id == root_id:
            continue
        grouped.setdefault(root_id, []).append(comment)
    return grouped


def _should_refresh_sub_comments(child_num, has_more, tree_reply_count, prev_child_num):
    """只在第一次见到这楼，或回复数增加时，才重拉楼中楼。

    树接口经常只展示前几条回复，has_more 会一直为真，不能拿它当每轮重拉的条件。
    """
    if not (has_more or child_num > 0 or child_num > tree_reply_count):
        return False
    if prev_child_num is None:
        return True
    return child_num > prev_child_num


def _extract_comments(
    result,
    link_id,
    post_url,
    post_title,
    cookie="",
    previous_comments=None,
    previous_child_nums=None,
):
    comments = []
    seen_ids = set()
    floor_child_nums = {}
    source = f"小黑盒 · {post_title}" if post_title else "小黑盒"
    previous_replies = _previous_replies_by_root(previous_comments)
    previous_child_nums = previous_child_nums or {}
    for floor in result.get("comments") or []:
        items = _floor_comment_items(floor)
        if not items:
            continue
        root = items[0]
        replies = items[1:]
        root_id = str(root.get("commentid") or root.get("comment_id") or "")
        child_num = _to_int(root.get("child_num"))
        has_more = str(root.get("has_more") or "") in ("1", "true", "True")
        record_root_id = f"xhh_{link_id}_{root_id}" if root_id else ""
        prev_replies = previous_replies.get(record_root_id) or []
        prev_child_num = previous_child_nums.get(root_id)
        if prev_child_num is not None:
            prev_child_num = _to_int(prev_child_num)
        reused_replies = False
        # 树接口经常只展示前几条回复，只要这楼有回复就拉完整楼中楼
        if cookie and root_id and _should_refresh_sub_comments(
            child_num, has_more, len(replies), prev_child_num
        ):
            try:
                fetched = fetch_sub_comments(link_id, root_id, cookie)
                if fetched:
                    replies = fetched
                    floor_child_nums[root_id] = max(child_num, len(fetched))
                elif prev_replies:
                    # 这轮没拉到回复时先沿用上次结果，下一轮再试
                    reused_replies = True
            except Exception:
                if prev_replies:
                    reused_replies = True
        elif prev_replies:
            reused_replies = True
            floor_child_nums[root_id] = child_num
        else:
            floor_child_nums[root_id] = child_num

        root_record = _comment_record(root, link_id, post_url, source, root_id)
        thread_records = [root_record] if root_record else []
        if reused_replies:
            thread_records.extend(prev_replies)
        else:
            for item in replies:
                record = _comment_record(item, link_id, post_url, source, root_id)
                if record:
                    thread_records.append(record)
        for record in thread_records:
            if not record or record["id"] in seen_ids:
                continue
            seen_ids.add(record["id"])
            comments.append(record)
    comments.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    # 楼中楼要全部保留，不能按条数截断，否则页面和邮件都会缺回复
    return comments, floor_child_nums


def _merge_unseen_previous_comments(comments, previous_comments, floor_child_nums, previous_child_nums):
    """未深翻页时，保留上次抓到的旧楼评论与楼层回复数，避免页面历史评论缩水。"""
    seen_ids = {c.get("id") for c in comments if c.get("id")}
    seen_roots = {str(c.get("root_id") or c.get("id") or "") for c in comments}
    merged = list(comments)
    for old in previous_comments or []:
        cid = old.get("id")
        root_id = str(old.get("root_id") or cid or "")
        if not cid or cid in seen_ids or root_id in seen_roots:
            continue
        seen_ids.add(cid)
        merged.append(old)
    merged.sort(key=lambda item: str(item.get("time") or ""), reverse=True)

    merged_nums = dict(previous_child_nums or {})
    merged_nums.update(floor_child_nums or {})
    return merged, merged_nums


def fetch_link(
    link_id,
    cookie,
    previous_comments=None,
    previous_child_nums=None,
    previous_comment_num=None,
    force_full_scan=False,
):
    """抓取单个小黑盒帖子。返回 (帖子数据, 是否判定 Cookie 失效)。"""
    resp, payload = _signed_get(
        LINK_TREE_PATH,
        {
            "link_id": link_id,
            "page": 1,
            "limit": 20,
            "is_first": 1,
            "owner_only": 0,
            "index": 1,
            "sort_filter": "time_desc",
        },
        cookie,
        timeout=20,
    )
    if _cookie_invalid(resp.status_code, payload, resp.url):
        return None, True
    if str(payload.get("status") or "") != "ok":
        raise RuntimeError(payload.get("msg") or f"小黑盒接口状态异常: {payload.get('status')}")

    first_result = payload.get("result") or {}
    link = first_result.get("link") or {}
    current_comment_num = _to_int(link.get("comment_num") or first_result.get("total_floor_num"))
    floors = list(first_result.get("comments") or [])

    # 帖子总评论数未变化且已有历史缓存时，仅抓第 1 页；变化时或每小时整点做全量深翻页
    has_more_floors = str(first_result.get("has_more_floors") or "") in ("1", "true", "True")
    need_deep_pages = has_more_floors and (
        force_full_scan
        or previous_comment_num is None
        or not previous_comments
        or current_comment_num != _to_int(previous_comment_num)
    )

    result = first_result
    page = 1
    while need_deep_pages and str(result.get("has_more_floors") or "") in ("1", "true", "True") and page < MAX_FLOOR_PAGES:
        page += 1
        _, next_payload = _signed_get(
            LINK_TREE_PATH,
            {
                "link_id": link_id,
                "page": page,
                "limit": 20,
                "is_first": 0,
                "owner_only": 0,
                "index": 1,
                "sort_filter": "time_desc",
            },
            cookie,
            timeout=20,
        )
        if str(next_payload.get("status") or "") != "ok":
            break
        result = next_payload.get("result") or {}
        next_floors = result.get("comments") or []
        if not next_floors:
            break
        floors.extend(next_floors)

    result = dict(result)
    result["comments"] = floors
    link = first_result.get("link") or result.get("link") or {}
    post_url = f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}"
    post_title = link.get("title") or f"小黑盒帖子 {link_id}"
    comments, floor_child_nums = _extract_comments(
        result,
        link_id,
        post_url,
        post_title,
        cookie,
        previous_comments,
        previous_child_nums,
    )
    if has_more_floors and not need_deep_pages:
        comments, floor_child_nums = _merge_unseen_previous_comments(
            comments,
            previous_comments,
            floor_child_nums,
            previous_child_nums,
        )

    post = {
        "link_id": str(link_id),
        "url": post_url,
        "title": post_title,
        "views": _to_int(link.get("click") or link.get("view_num")),
        "likes": _to_int(link.get("link_award_num") or link.get("award_num")),
        "comments": current_comment_num,
        "author": ((link.get("user") or {}).get("username") or ""),
        "recent_comments": comments,
        "floor_child_nums": floor_child_nums,
        "ok": True,
    }
    return post, False


def fetch_all(cookie=None, previous_posts=None, floor_child_nums=None):
    """抓取配置中的全部帖子，并给出 Cookie 状态。"""
    cookie = load_cookie() if cookie is None else (cookie or "").strip()
    links = load_links()
    previous_map = {
        str(post.get("link_id")): post
        for post in (previous_posts or [])
        if post.get("link_id")
    }
    floor_child_nums = floor_child_nums or {}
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

    # 每小时整点窗口做一次全量翻页兜底，防止同 5 分钟内一删一增导致总数恰好不变
    force_full_scan = datetime.now(timezone(timedelta(hours=8))).minute < 5

    posts = []
    expired = False
    live_ok_count = 0
    for item in links:
        link_id = str(item["link_id"])
        previous_post = previous_map.get(link_id) or {}
        prev_comment_num = previous_post.get("comments") if previous_post.get("ok") else None
        try:
            post, invalid = fetch_link(
                link_id,
                cookie,
                previous_post.get("recent_comments") or [],
                floor_child_nums.get(link_id) or {},
                previous_comment_num=prev_comment_num,
                force_full_scan=force_full_scan,
            )
        except Exception as exc:
            # 临时网络/接口异常保留上次有效数据，避免看板闪烁空白或丢失缓存评论
            if previous_post.get("ok"):
                fallback = dict(previous_post)
                fallback["stale"] = True
                fallback["error"] = str(exc)
                posts.append(fallback)
            else:
                posts.append({
                    "link_id": link_id,
                    "url": item["url"],
                    "title": previous_post.get("title") or f"小黑盒帖子 {link_id}",
                    "ok": False,
                    "error": str(exc),
                })
            continue
        if invalid:
            expired = True
            posts.append({
                "link_id": link_id,
                "url": item["url"],
                "title": previous_post.get("title") or f"小黑盒帖子 {link_id}",
                "ok": False,
            })
            continue
        live_ok_count += 1
        posts.append(post)

    if expired:
        status = "expired"
    elif live_ok_count > 0:
        status = "ok"
    elif posts:
        # 全部请求仅因网络/接口异常失败，不能误判为 Cookie 过期
        status = "error"
    else:
        status = "ok"
    return {"cookie_status": status, "posts": posts}


def fetch_emoji_map(cookie=""):
    """拉取小黑盒表情表，键名与评论里的 [cube_doge] 对应。"""
    last_error = None
    payload = {}
    for _ in range(2):
        try:
            resp, payload = _signed_get(EMOJI_LIST_PATH, {}, cookie, timeout=40)
            if str(payload.get("status") or "") == "ok":
                break
            last_error = payload.get("msg") or payload.get("status") or "表情接口异常"
        except Exception as exc:
            last_error = exc
            payload = {}
    else:
        raise RuntimeError(last_error or "表情接口请求失败")

    mapping = {}
    groups = ((payload.get("result") or {}).get("emoji_groups") or [])
    for group in groups:
        pack = str(group.get("group_code") or "").strip()
        for emoji in group.get("emojis") or []:
            code = str(emoji.get("code") or "").strip()
            img = str(emoji.get("img") or "").strip()
            if pack and code and img.startswith("https://"):
                mapping[f"{pack}_{code}"] = img
    if not mapping:
        raise RuntimeError("表情表为空")
    return mapping


def _emoji_filename(url):
    name = str(url or "").split("?", 1)[0].rstrip("/").split("/")[-1]
    if re.match(r"^[A-Za-z0-9._-]+$", name):
        return name
    digest = hashlib.md5(str(url).encode("utf-8")).hexdigest()
    return digest + ".png"


def _download_emoji_file(url, dest_path):
    headers = dict(HEADERS)
    headers["Referer"] = "https://www.xiaoheihe.cn/"
    resp = _SESSION.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    if not resp.content:
        raise RuntimeError("表情图片为空")
    with open(dest_path, "wb") as f:
        f.write(resp.content)


def load_local_emoji_map(previous_map=None):
    """表情已经落在本地，监控时只复用上次的对照表，不再请求小黑盒表情接口。"""
    local_map = {}
    for key, path in (previous_map or {}).items():
        filename = os.path.basename(str(path or ""))
        if not key or not re.match(r"^[A-Za-z0-9._-]+$", filename):
            continue
        dest_path = os.path.join(EMOJI_DIR, filename)
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
            local_map[str(key)] = "emojis/" + filename
    print(f"小黑盒本地表情: {len(local_map)} 个")
    return local_map


def sync_emoji_assets(cookie=""):
    """兼容旧调用：改为只读取本地表情，不再访问表情接口。"""
    return load_local_emoji_map()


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
