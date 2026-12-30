import os
import sys
import json
import html
import re
import time
import fcntl
import socket
import smtplib
import subprocess
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlparse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.header import Header
import requests
from bs4 import BeautifulSoup
import xhh

# ====== 监控配置 ======
STEAM_WORKSHOP_ID = "3863382855"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = "data.json"
STATE_FILE = "state.json"
LOCK_FILE = ".monitor.lock"
LOG_FILE = "monitor.log"
HISTORY_KEEP_DAYS = 3
HISTORY_LIMIT = 2000
STATE_ID_LIMIT = 500
COMMENT_LIMIT = 300
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_KEEP_BYTES = 512 * 1024

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def load_dotenv(path):
    """读取项目目录下的 .env。已存在的环境变量优先，避免覆盖系统配置。"""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'").strip('"')
            if key and key not in os.environ:
                os.environ[key] = value


def acquire_lock():
    """防止 5 分钟任务重叠。锁文件句柄需在进程存活期间保持打开。"""
    lock_fp = open(os.path.join(BASE_DIR, LOCK_FILE), "w")
    try:
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("已有监控任务在运行，本次跳过")
        sys.exit(0)
    return lock_fp


def _run_git(args):
    result = subprocess.run(
        ["git", *args],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
    )
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if stdout:
        print(stdout)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {stderr or stdout}")
    return result


def rotate_monitor_log():
    """crontab 通常把输出追加到 monitor.log。超过上限时只留末尾一段，避免日志无限涨。"""
    log_path = os.path.join(BASE_DIR, LOG_FILE)
    if not os.path.exists(log_path):
        return
    try:
        size = os.path.getsize(log_path)
    except OSError:
        return
    if size <= LOG_MAX_BYTES:
        return
    try:
        with open(log_path, "rb") as f:
            f.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            tail = f.read()
        newline = tail.find(b"\n")
        if newline != -1 and newline + 1 < len(tail):
            tail = tail[newline + 1 :]
        with open(log_path, "wb") as f:
            f.write(tail)
        print(f"monitor.log 已裁剪，保留末尾 {len(tail)} 字节")
    except OSError as exc:
        print("monitor.log 裁剪失败:", exc)


def git_commit_and_push():
    """把看板数据推回 GitHub，供 Pages 继续展示。仅在 GIT_AUTO_PUSH=true 时启用。"""
    if os.environ.get("GIT_AUTO_PUSH", "").strip().lower() != "true":
        return

    _run_git(["add", DATA_FILE, STATE_FILE])
    diff = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=BASE_DIR,
    )
    if diff.returncode == 0:
        print("data.json / state.json 无变化，跳过提交")
        return

    _run_git(["commit", "-m", "chore: update mod stats & comments [skip ci]"])
    # 先 rebase 再推送。autostash 避免服务器上未提交的脚本改动挡住同步。
    _run_git(["pull", "--rebase", "--autostash", "origin", "master"])
    _run_git(["push", "origin", "master"])
    print("已推送 data.json / state.json 到 GitHub")


# 保证 crontab 从任意目录启动时，也能读到项目内的 JSON 和 .env
os.chdir(BASE_DIR)
load_dotenv(os.path.join(BASE_DIR, ".env"))


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path, data):
    """原子写入 JSON，避免 Nginx 恰好在写入瞬间读到半截文件。"""
    target = os.path.abspath(path)
    tmp_path = f"{target}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def _prefer_ipv4():
    """国内机器的 IPv6 解析经常指向错误地址，Steam 接口固定走 IPv4。"""
    import urllib3.util.connection as urllib3_connection
    urllib3_connection.allowed_gai_family = lambda: socket.AF_INET


def _proxy_settings():
    base = os.environ.get("PROXY_BASE", "").strip().rstrip("/")
    token = os.environ.get("PROXY_TOKEN", "").strip()
    return base, token


def _request_via_proxy(method, url, **kwargs):
    """配置了中转时，把目标地址交给 Cloudflare Workers，避免直连超时。"""
    base, token = _proxy_settings()
    timeout = kwargs.pop("timeout", 30)
    headers = kwargs.pop("headers", None)
    data = kwargs.pop("data", None)
    if not base or not token:
        request = requests.get if method == "GET" else requests.post
        return request(url, headers=headers, data=data, timeout=timeout)

    proxied = f"{base}/?token={quote(token, safe='')}&url={quote(url, safe='')}"
    request = requests.get if method == "GET" else requests.post
    try:
        # 失败信息里不能带 token，否则会写进 monitor.log
        return request(proxied, headers=headers, data=data, timeout=timeout)
    except Exception as exc:
        raise RuntimeError(f"中转请求失败: {exc.__class__.__name__}") from None


def proxy_get(url, **kwargs):
    return _request_via_proxy("GET", url, **kwargs)


def proxy_post(url, **kwargs):
    return _request_via_proxy("POST", url, **kwargs)


def _collect_inline_emoji_images(html_body):
    """邮件里的表情改走本地附件，避免客户端拉不到小黑盒 CDN。"""
    images = []
    seen = set()
    for cid in re.findall(r'src="cid:([^"]+)"', html_body or ""):
        if cid in seen or not re.match(r"^[A-Za-z0-9._-]+$", cid):
            continue
        path = os.path.join(BASE_DIR, "emojis", cid)
        if os.path.isfile(path):
            images.append((cid, path))
            seen.add(cid)
    return images


def send_email(subject, body, html_body=None):
    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    to_addr = os.environ.get("NOTIFY_TO")

    if not all([host, user, password, to_addr]):
        print("未配置完整的 SMTP 环境变量，跳过发邮件。通知内容：\n", subject, "\n", body)
        return False

    if html_body:
        inline_images = _collect_inline_emoji_images(html_body)
        if inline_images:
            # related 才能把本地表情作为内嵌图片带进邮件
            msg = MIMEMultipart("related")
            alt = MIMEMultipart("alternative")
            alt.attach(MIMEText(body, "plain", "utf-8"))
            alt.attach(MIMEText(html_body, "html", "utf-8"))
            msg.attach(alt)
            for cid, path in inline_images:
                with open(path, "rb") as f:
                    img = MIMEImage(f.read())
                img.add_header("Content-ID", f"<{cid}>")
                img.add_header("Content-Disposition", "inline", filename=cid)
                msg.attach(img)
        else:
            msg = MIMEMultipart("alternative")
            msg.attach(MIMEText(body, "plain", "utf-8"))
            msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = Header(subject, "utf-8")

    try:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
        print("邮件发送成功:", subject)
        return True
    except Exception as e:
        print("邮件发送失败:", e)
        return False


def _dashboard_url():
    return (
        os.environ.get("DASHBOARD_URL", "").strip()
        or "http://120.24.174.48:8080/"
    )


def _format_num(value):
    try:
        if isinstance(value, bool):
            return str(value)
        if isinstance(value, int):
            return f"{value:,}"
        text = str(value).strip()
        if text and (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
            return f"{int(text):,}"
        return text or "-"
    except Exception:
        return str(value if value is not None else "-")


def _format_email_time(value):
    """邮件是静态内容，统一展示明确的绝对北京时间 YYYY-MM-DD HH:MM，避免出现“昨天/N分钟前”。"""
    text = str(value or "").strip()
    if not text:
        return ""
    point = _parse_history_time(text)
    if point:
        return point.strftime("%Y-%m-%d %H:%M")
    if text.isdigit() and len(text) in (10, 13):
        ts = int(text)
        if ts > 10**12:
            ts //= 1000
        if ts > 0:
            return datetime.fromtimestamp(
                ts, timezone(timedelta(hours=8))
            ).strftime("%Y-%m-%d %H:%M")
    # 兼容旧数据里可能残留的 Steam 中文 PST/PDT 时间字符串
    matched = re.search(
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(上午|下午)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(PST|PDT)?",
        text,
        re.IGNORECASE,
    )
    if matched:
        year, month, day = int(matched.group(1)), int(matched.group(2)), int(matched.group(3))
        mer = matched.group(4) or ""
        hour, minute = int(matched.group(5)), int(matched.group(6))
        second = int(matched.group(7) or 0)
        tz_name = (matched.group(8) or "PST").upper()
        if mer == "下午" and hour < 12:
            hour += 12
        elif mer == "上午" and hour == 12:
            hour = 0
        offset_hours = -7 if tz_name == "PDT" else -8
        dt = datetime(
            year, month, day, hour, minute, second,
            tzinfo=timezone(timedelta(hours=offset_hours)),
        )
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    return text


def _pretty_comment_time(value):
    """兼容旧函数名，邮件中统一输出绝对北京时间。"""
    return _format_email_time(value)


def _comment_plain_block(comment, indent="", is_new=False):
    author = comment.get("author") or "未知用户"
    if comment.get("is_author"):
        author += "（作者）"
    tag = "[新评论] " if is_new else ""
    time_text = _format_email_time(comment.get("time"))
    header = f"{indent}{tag}{author} · {comment.get('source') or 'Steam 创意工坊'}"
    if time_text:
        header += f" · {time_text}"
    lines = [header]
    if comment.get("reply_to"):
        lines.append(f"{indent}回复 {comment.get('reply_to')}")
    lines.extend([
        f"{indent}{comment.get('text') or ''}",
        f"{indent}查看原文：{comment.get('url') or ''}",
    ])
    return "\n".join(lines)


def _metric_delta(current, previous):
    try:
        return int(current) - int(previous)
    except (TypeError, ValueError):
        return None


def _format_delta(delta):
    if delta is None:
        return ""
    if delta > 0:
        return f"+{delta:,}"
    if delta < 0:
        return f"{delta:,}"
    return "0"


def _compare_delta_text(label, delta):
    if delta is None:
        return f"{label} -"
    return f"{label} {_format_delta(delta)}"


def _day_compare_label(point):
    """用具体日期（如 较12-28）替代易混淆的“较昨日”，隔天翻邮件也能一眼看懂。"""
    time_text = str((point or {}).get("time") or "")
    if len(time_text) >= 10 and time_text[4] == "-" and time_text[7] == "-":
        return f"较{time_text[5:10]}"
    return "较前日"


def _delta_color(delta):
    if delta is None or delta == 0:
        return "#64748b"
    return "#15803d" if delta > 0 else "#dc2626"


def _delta_pill_style(delta):
    if delta is None or delta == 0:
        return "background:#eef2f7;color:#64748b;"
    if delta > 0:
        return "background:#dcfce7;color:#15803d;"
    return "background:#fee2e2;color:#dc2626;"


def _safe_email_image(url):
    """邮件里只引用 Steam / 小黑盒静态资源，避免把不可信地址写进 HTML。"""
    url = (url or "").strip()
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    allowed_suffixes = (
        ".steamstatic.com",
        ".steamusercontent.com",
        ".max-c.com",
        ".heybox.hk",
        ".xiaoheihe.cn",
    )
    allowed_exact = {
        "steamstatic.com",
        "steamusercontent.com",
        "max-c.com",
        "heybox.hk",
        "xiaoheihe.cn",
    }
    if parsed.scheme == "https" and (
        host in allowed_exact or any(host.endswith(suffix) for suffix in allowed_suffixes)
    ):
        return html.escape(url, quote=True)
    return ""


def _stat_cell(label, value, day_label, day_delta, hour_delta, accent_color, sub_note=""):
    sub_html = (
        f'<div style="margin-top:7px;padding-top:6px;border-top:1px solid #e7edf5;font-size:11px;color:#64748b;line-height:1.4;">'
        f"{html.escape(sub_note)}</div>"
        if sub_note
        else ""
    )
    return (
        f'<td class="em-stack" valign="top" style="width:31%;padding:12px 11px 10px;background:#f8fafc;'
        f'border:1px solid #e5ebf3;border-top:3px solid {accent_color};border-radius:10px;box-sizing:border-box;">'
        f'<div style="font-size:12px;font-weight:600;color:#64748b;">{html.escape(label)}</div>'
        f'<div style="margin-top:4px;font-size:23px;font-weight:800;color:#0f172a;letter-spacing:-0.5px;line-height:1.15;">'
        f"{html.escape(_format_num(value))}</div>"
        f'<div style="margin-top:8px;font-size:11px;line-height:1.5;">'
        f'<div style="margin-bottom:4px;"><span style="display:inline-block;padding:1px 7px;border-radius:999px;font-weight:600;{_delta_pill_style(day_delta)}">'
        f"{html.escape(_compare_delta_text(day_label, day_delta))}</span></div>"
        f'<div><span style="display:inline-block;padding:1px 7px;border-radius:999px;font-weight:600;{_delta_pill_style(hour_delta)}">'
        f"{html.escape(_compare_delta_text('近1h', hour_delta))}</span></div>"
        f"</div>{sub_html}</td>"
    )


def _notifyable_comments(comments):
    """作者自己的回复只展示、不发提醒。"""
    return [comment for comment in (comments or []) if not comment.get("is_author")]


def _xhh_post_map(posts):
    mapped = {}
    for post in posts or []:
        link_id = str(post.get("link_id") or "")
        if link_id:
            mapped[link_id] = post
    return mapped


def _xhh_metric_compare_text(label, current, day_label, day_previous, hour_previous):
    day_delta = _metric_delta(current, day_previous)
    hour_delta = _metric_delta(current, hour_previous)
    return (
        f"{label} {_format_num(current)}"
        f"（{_compare_delta_text(day_label, day_delta)} | {_compare_delta_text('近1h', hour_delta)}）"
    )


def _xhh_plain_lines(posts, yesterday_posts=None, hour_posts=None, day_label="较前日"):
    yesterday_map = _xhh_post_map(yesterday_posts)
    hour_map = _xhh_post_map(hour_posts)
    lines = []
    for post in posts or []:
        title = post.get("title") or post.get("link_id") or "小黑盒帖子"
        if not post.get("ok"):
            lines.append(f"{title}：暂无数据")
            continue
        link_id = str(post.get("link_id") or "")
        yesterday = yesterday_map.get(link_id) or {}
        hour_ago = hour_map.get(link_id) or {}
        parts = [
            _xhh_metric_compare_text("浏览", post.get("views"), day_label, yesterday.get("views"), hour_ago.get("views")),
            _xhh_metric_compare_text("点赞", post.get("likes"), day_label, yesterday.get("likes"), hour_ago.get("likes")),
            _xhh_metric_compare_text("评论", post.get("comments"), day_label, yesterday.get("comments"), hour_ago.get("comments")),
        ]
        lines.append(f"{title}：{' | '.join(parts)}")
    return lines


def _xhh_html_block(posts, yesterday_posts=None, hour_posts=None, day_label="较前日"):
    if not posts:
        return ""
    yesterday_map = _xhh_post_map(yesterday_posts)
    hour_map = _xhh_post_map(hour_posts)
    ok_posts = [p for p in posts if p.get("ok")]
    summary_text = ""
    if ok_posts:
        total_v = sum(int(p.get("views") or 0) for p in ok_posts)
        total_l = sum(int(p.get("likes") or 0) for p in ok_posts)
        total_c = sum(int(p.get("comments") or 0) for p in ok_posts)
        summary_text = (
            f'<span style="font-size:12px;font-weight:500;color:#64748b;">'
            f"共 {len(ok_posts)} 篇 · 总浏览 {_format_num(total_v)} · 总赞 {_format_num(total_l)} · 总评 {_format_num(total_c)}"
            f"</span>"
        )

    cards = []
    for post in posts:
        title = html.escape(post.get("title") or post.get("link_id") or "小黑盒帖子")
        url = html.escape(post.get("url") or "", quote=True)
        title_html = (
            f'<a href="{url}" style="color:#0f172a;text-decoration:none;font-weight:700;">{title}</a>'
            if url
            else f'<span style="color:#0f172a;font-weight:700;">{title}</span>'
        )
        if not post.get("ok"):
            cards.append(
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                'style="margin-top:8px;background:#f8fafc;border:1px solid #e5ebf3;border-radius:10px;">'
                '<tr><td style="padding:10px 12px;font-size:13px;color:#64748b;">'
                f"{title_html}<div style=\"margin-top:4px;font-size:12px;\">暂无数据</div></td></tr></table>"
            )
            continue

        link_id = str(post.get("link_id") or "")
        yesterday = yesterday_map.get(link_id) or {}
        hour_ago = hour_map.get(link_id) or {}

        def metric_html(label, value, day_previous, hour_previous, accent):
            day_delta = _metric_delta(value, day_previous)
            hour_delta = _metric_delta(value, hour_previous)
            return (
                f'<td style="width:33.3%;padding:8px 6px 0 0;vertical-align:top;">'
                f'<div style="font-size:11px;color:#64748b;">'
                f'<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:{accent};margin-right:4px;vertical-align:1px;"></span>'
                f"{html.escape(label)}</div>"
                f'<div style="margin-top:2px;font-size:16px;font-weight:700;color:#0f172a;">{html.escape(_format_num(value))}</div>'
                f'<div style="margin-top:3px;font-size:11px;line-height:1.45;">'
                f'<div style="color:{_delta_color(day_delta)};font-weight:600;">{html.escape(_compare_delta_text(day_label, day_delta))}</div>'
                f'<div style="color:{_delta_color(hour_delta)};font-weight:600;">{html.escape(_compare_delta_text("近1h", hour_delta))}</div>'
                f"</div></td>"
            )

        cards.append(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="margin-top:8px;table-layout:fixed;background:#f8fafc;border:1px solid #e5ebf3;border-radius:10px;">'
            '<tr><td style="padding:11px 13px;word-break:break-word;">'
            f'<div style="font-size:13px;line-height:1.5;">{title_html}</div>'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:4px;table-layout:fixed;">'
            "<tr>"
            f"{metric_html('浏览', post.get('views'), yesterday.get('views'), hour_ago.get('views'), '#10b981')}"
            f"{metric_html('点赞', post.get('likes'), yesterday.get('likes'), hour_ago.get('likes'), '#f59e0b')}"
            f"{metric_html('评论', post.get('comments'), yesterday.get('comments'), hour_ago.get('comments'), '#3b82f6')}"
            "</tr></table></td></tr></table>"
        )

    return (
        '<tr><td class="em-pad" style="padding:14px 22px 16px;background:#ffffff;border-top:1px solid #eef2f7;">'
        '<div style="font-size:14px;font-weight:700;color:#0f172a;line-height:1.5;">'
        '<span style="display:inline-block;padding:2px 8px;border-radius:999px;background:#fff1e8;color:#ea580c;font-size:11px;font-weight:700;margin-right:6px;vertical-align:1px;">小黑盒</span>'
        "帖子数据概览</div>"
        f'<div style="margin-top:4px;margin-bottom:4px;">{summary_text}</div>'
        f"{''.join(cards)}</td></tr>"
    )


def _is_nested_comment(comment):
    if (comment or {}).get("reply_to"):
        return True
    root_id = str((comment or {}).get("root_id") or "")
    comment_id = str((comment or {}).get("id") or "")
    return bool(root_id and comment_id and root_id != comment_id)


def _comment_root_id(comment):
    return str((comment or {}).get("root_id") or (comment or {}).get("id") or "")


def _group_email_comment_threads(comments):
    """小黑盒楼中楼按主楼聚合，邮件里和看板一样合成一条。"""
    threads = []
    thread_map = {}
    for comment in comments or []:
        if not _is_xhh_comment(comment):
            threads.append({"root": comment, "replies": [], "latest": comment.get("time") or ""})
            continue
        root_id = _comment_root_id(comment)
        if root_id not in thread_map:
            thread_map[root_id] = {"root": None, "replies": [], "latest": ""}
            threads.append(thread_map[root_id])
        thread = thread_map[root_id]
        if not _is_nested_comment(comment) or comment.get("id") == root_id:
            thread["root"] = comment
        else:
            thread["replies"].append(comment)
        comment_time = str(comment.get("time") or "")
        if comment_time > str(thread.get("latest") or ""):
            thread["latest"] = comment_time
    for thread in threads:
        thread["replies"].sort(key=lambda item: str(item.get("time") or ""))
    return [thread for thread in threads if thread.get("root") or thread.get("replies")]


def _expand_xhh_email_comments(notify_comments, all_comments):
    """新来的楼中楼带上同楼主评论和回复，避免邮件里只剩一条孤立回复。"""
    notify_ids = {
        comment.get("id")
        for comment in notify_comments or []
        if comment.get("id")
    }
    wanted_roots = {
        _comment_root_id(comment)
        for comment in notify_comments or []
        if _is_xhh_comment(comment)
    }
    expanded = []
    seen_ids = set()
    for comment in list(notify_comments or []) + list(all_comments or []):
        comment_id = comment.get("id")
        if not comment_id or comment_id in seen_ids:
            continue
        if _is_xhh_comment(comment) and _comment_root_id(comment) not in wanted_roots:
            continue
        if not _is_xhh_comment(comment) and comment_id not in notify_ids:
            continue
        seen_ids.add(comment_id)
        expanded.append(comment)
    return expanded


def _email_avatar_color(name):
    palettes = ("#2563eb", "#0d9488", "#d97706", "#7c3aed", "#0284c7", "#e11d48")
    total = sum(ord(ch) for ch in str(name or ""))
    return palettes[total % len(palettes)]


def _email_avatar_html(comment, size=40):
    author_raw = comment.get("author") or "未知用户"
    avatar = _safe_email_image(comment.get("avatar"))
    radius = 8 if size <= 32 else 10
    if avatar:
        return (
            f'<img src="{avatar}" width="{size}" height="{size}" alt="" '
            f'style="display:block;width:{size}px;height:{size}px;border-radius:{radius}px;border:1px solid #e2e8f0;">'
        )
    letter = html.escape(author_raw[:1].upper() or "评")
    font_size = 13 if size <= 32 else 15
    bg = _email_avatar_color(author_raw)
    return (
        f'<div style="width:{size}px;height:{size}px;border-radius:{radius}px;background:{bg};'
        f'color:#ffffff;font-size:{font_size}px;font-weight:700;line-height:{size}px;text-align:center;">{letter}</div>'
    )


def _email_text_html(text, emoji_map=None):
    """把评论里的 [cube_doge] 转成表情图，其余文字做转义。"""
    raw = str(text or "")
    emoji_map = emoji_map or {}
    parts = []
    last = 0
    for matched in re.finditer(r"\[([A-Za-z0-9]+)_([^\[\]]+)\]", raw):
        parts.append(html.escape(raw[last:matched.start()]).replace("\n", "<br>"))
        token = matched.group(0)
        emoji_path = str(emoji_map.get(f"{matched.group(1)}_{matched.group(2)}") or "")
        filename = os.path.basename(emoji_path)
        local_file = os.path.join(BASE_DIR, "emojis", filename)
        if filename and os.path.isfile(local_file):
            parts.append(
                f'<img src="cid:{html.escape(filename, quote=True)}" width="22" height="22" alt="{html.escape(token)}" '
                f'style="width:22px;height:22px;vertical-align:-5px;margin:0 1px;">'
            )
        else:
            parts.append(html.escape(token))
        last = matched.end()
    parts.append(html.escape(raw[last:]).replace("\n", "<br>"))
    return "".join(parts)


def _email_comment_block(
    comment,
    is_reply=False,
    emoji_map=None,
    show_link=True,
    is_new=False,
):
    author_raw = comment.get("author") or "未知用户"
    author = html.escape(author_raw)
    badge = (
        '<span style="margin-left:6px;padding:1px 7px;border-radius:999px;background:#fef3c7;'
        'color:#b45309;font-size:11px;font-weight:700;">作者</span>'
        if comment.get("is_author")
        else ""
    )
    new_badge = (
        '<span style="margin-left:6px;padding:1px 7px;border-radius:999px;background:#dcfce7;'
        'color:#15803d;font-size:11px;font-weight:700;">新评论</span>'
        if is_new
        else ""
    )
    text = _email_text_html(comment.get("text") or "", emoji_map)
    raw_source = comment.get("source") or "Steam 创意工坊"
    time_text = html.escape(_format_email_time(comment.get("time")))
    url = html.escape(comment.get("url") or "", quote=True)
    reply_html = ""
    if comment.get("reply_to"):
        reply_html = (
            f'<div style="margin-top:3px;font-size:12px;color:#64748b;">'
            f'回复 <span style="color:#334155;font-weight:600;">{html.escape(comment.get("reply_to"))}</span></div>'
        )
    source_html = ""
    if not is_reply:
        if _is_xhh_comment(comment):
            tag_html = (
                '<span style="display:inline-block;padding:1px 7px;border-radius:6px;'
                'background:#fff1e8;color:#ea580c;font-size:11px;font-weight:700;">小黑盒</span>'
            )
            title = html.escape(str(raw_source).replace("小黑盒 · ", "").replace("小黑盒·", ""))
            title_html = (
                f'<span style="margin-left:6px;font-size:12px;color:#64748b;">{title}</span>'
                if title and title != "小黑盒"
                else ""
            )
        else:
            tag_html = (
                '<span style="display:inline-block;padding:1px 7px;border-radius:6px;'
                'background:#eff6ff;color:#2563eb;font-size:11px;font-weight:700;">Steam 工坊</span>'
            )
            title_html = ""
        link_inline = (
            f'<a href="{url}" style="margin-left:8px;color:#2563eb;text-decoration:none;font-size:12px;font-weight:600;">原文 ↗</a>'
            if url
            else ""
        )
        source_html = f'<div style="margin-top:5px;">{tag_html}{title_html}{link_inline}</div>'

    time_line = (
        f'<div style="margin-top:2px;font-size:11px;font-weight:600;color:#64748b;'
        f'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;">{time_text}</div>'
        if time_text
        else ""
    )
    link_html = ""
    if show_link and url and is_reply:
        link_html = (
            f'<div style="margin-top:8px;">'
            f'<a href="{url}" style="color:#2563eb;text-decoration:none;font-size:12px;font-weight:600;">查看原文 ↗</a>'
            f"</div>"
        )
    avatar_size = 30 if is_reply else 38
    return f"""
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">
        <tr>
          <td width="{avatar_size + 10}" valign="top" style="width:{avatar_size + 10}px;">{_email_avatar_html(comment, avatar_size)}</td>
          <td valign="top" style="word-break:break-word;overflow-wrap:anywhere;">
            <div style="font-size:{13 if is_reply else 14}px;font-weight:700;color:#0f172a;line-height:1.35;">
              {author}{badge}{new_badge}
            </div>
            {time_line}
            {source_html}
            {reply_html}
            <div style="margin-top:7px;font-size:{13 if is_reply else 14}px;line-height:1.72;color:#1e293b;word-break:break-word;overflow-wrap:anywhere;">{text}</div>
            {link_html}
          </td>
        </tr>
      </table>
    """


def _email_thread_card(thread, emoji_map=None, highlight_ids=None):
    highlight_ids = highlight_ids or set()
    head = thread.get("root") or (thread.get("replies") or [None])[0]
    replies = thread.get("replies") or []
    if thread.get("root"):
        reply_items = replies
        head_is_reply = False
    else:
        reply_items = replies[1:]
        head_is_reply = True

    head_is_new = bool(head and head.get("id") in highlight_ids)
    has_new_reply = any(reply.get("id") in highlight_ids for reply in reply_items)

    reply_html = ""
    if reply_items:
        blocks = []
        for index, reply in enumerate(reply_items):
            reply_is_new = bool(reply.get("id") in highlight_ids)
            row_bg = "background:#f0fdf4;border-radius:8px;padding:10px;" if reply_is_new else "padding:10px 4px;"
            border_top = "border-top:1px solid #e2e8f0;" if index and not reply_is_new else ""
            margin_top = "margin-top:6px;" if index and reply_is_new else ""
            blocks.append(
                f'<div style="{row_bg}{border_top}{margin_top}">'
                f"{_email_comment_block(reply, True, emoji_map, show_link=False, is_new=reply_is_new)}</div>"
            )
        reply_html = (
            '<div style="margin-top:12px;padding:6px 12px;background:#f8fafc;'
            'border:1px solid #e7edf5;border-left:3px solid #60a5fa;border-radius:10px;">'
            f"{''.join(blocks)}</div>"
        )

    card_border = "#86efac" if (head_is_new or has_new_reply) else "#e2e8f0"
    accent_bar = (
        "border-left:4px solid #22c55e;"
        if head_is_new
        else ("border-left:4px solid #3b82f6;" if has_new_reply else "")
    )
    return f"""
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 12px;table-layout:fixed;background:#ffffff;border:1px solid {card_border};{accent_bar}border-radius:12px;">
          <tr>
            <td style="padding:14px 15px;word-break:break-word;overflow-wrap:anywhere;">
              {_email_comment_block(head, head_is_reply, emoji_map, show_link=True, is_new=head_is_new)}
              {reply_html}
            </td>
          </tr>
        </table>
        """


def _history_xhh_posts(point):
    snapshot = (point or {}).get("xhh") or {}
    posts = []
    for link_id, metrics in snapshot.items():
        item = dict(metrics or {})
        item["link_id"] = str(link_id)
        posts.append(item)
    return posts


def _history_has_xhh(point):
    snapshot = (point or {}).get("xhh") or {}
    return isinstance(snapshot, dict) and bool(snapshot)


def _xhh_history_snapshot(posts, previous_snapshot=None):
    """抓取失败时沿用上次快照，避免历史里出现空洞，较上小时对不上。"""
    snapshot = dict(previous_snapshot or {})
    for post in posts or []:
        if post.get("ok") and post.get("link_id"):
            snapshot[str(post.get("link_id"))] = {
                "views": post.get("views"),
                "likes": post.get("likes"),
                "comments": post.get("comments"),
            }
    return snapshot


def build_cookie_expired_email(now_cn):
    """小黑盒 Cookie 过期提醒邮件，同时提供纯文本和 HTML。"""
    dashboard = _dashboard_url()
    safe_dash = html.escape(dashboard, quote=True)
    plain = (
        f"小黑盒 Cookie 已过期（检测时间：{now_cn} 北京时间）。\n\n"
        f"请前往监控看板点击「设置 / 更新 Cookie」重新粘贴浏览器 Cookie：\n{dashboard}"
    )
    html_body = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0;padding:0;background:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei','Segoe UI',sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7;padding:20px 10px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;table-layout:fixed;border-radius:16px;overflow:hidden;border:1px solid #e2e8f0;background:#ffffff;">
          <tr>
            <td style="padding:20px 24px;background:#7f1d1d;color:#ffffff;">
              <div style="font-size:11px;font-weight:700;letter-spacing:1.4px;color:#fecaca;">MOD MONITOR · ALERT</div>
              <div style="margin-top:6px;font-size:20px;font-weight:800;">小黑盒 Cookie 已过期</div>
              <div style="margin-top:6px;font-size:12px;color:#fee2e2;">检测时间：{html.escape(now_cn)}（北京时间）</div>
            </td>
          </tr>
          <tr>
            <td style="padding:22px 24px;color:#334155;font-size:14px;line-height:1.7;">
              <div>当前监控脚本已无法拉取小黑盒帖子浏览量与评论，在重新配置有效 Cookie 前不会重复发送此提醒。</div>
              <div style="margin-top:18px;">
                <a href="{safe_dash}" style="display:inline-block;padding:10px 18px;border-radius:10px;background:#2563eb;color:#ffffff;text-decoration:none;font-size:13px;font-weight:700;">前往监控看板更新 Cookie ↗</a>
              </div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return plain, html_body


def build_new_comment_email(
    now_cn,
    steam_info,
    comments,
    history=None,
    xhh_posts=None,
    comment_count=None,
    emoji_map=None,
    highlight_ids=None,
):
    """新评论邮件同时提供纯文本和 HTML，QQ 邮箱会优先显示 HTML。"""
    title = steam_info.get("title") or "Mod"
    history = history or []
    today = str(now_cn or "")[:10]
    yesterday_point = _find_yesterday_point(history, today) or {}
    hour_ago_point = _find_hour_ago_point(history, now_cn) or {}
    steam_day_label = _day_compare_label(yesterday_point)

    # 小黑盒快照可能缺记，对比时跳过没有帖子数据的历史点
    yesterday_xhh_point = _find_yesterday_point(history, today, require_xhh=True) or {}
    yesterday_xhh = _history_xhh_posts(yesterday_xhh_point)
    hour_xhh = _history_xhh_posts(
        _find_hour_ago_point(history, now_cn, require_xhh=True)
    )
    xhh_day_label = _day_compare_label(yesterday_xhh_point)

    highlight_set = set(highlight_ids or [])

    def plain_stat(label, key):
        current = steam_info.get(key)
        day_delta = _metric_delta(current, yesterday_point.get(key))
        hour_delta = _metric_delta(current, hour_ago_point.get(key))
        return (
            f"{label} {_format_num(current)}"
            f"（{_compare_delta_text(steam_day_label, day_delta)} | {_compare_delta_text('近1h', hour_delta)}）"
        )

    shown_count = len(comments or []) if comment_count is None else comment_count
    threads = _group_email_comment_threads(comments)
    plain_comment_blocks = []
    for thread in threads:
        head = thread.get("root") or (thread.get("replies") or [None])[0]
        replies = thread.get("replies") or []
        reply_items = replies if thread.get("root") else replies[1:]
        plain_comment_blocks.append(
            _comment_plain_block(head, is_new=bool(head and head.get("id") in highlight_set))
        )
        for reply in reply_items:
            plain_comment_blocks.append(
                _comment_plain_block(
                    reply,
                    indent="  ",
                    is_new=bool(reply.get("id") in highlight_set),
                )
            )

    dashboard = _dashboard_url()
    plain_parts = [
        f"{title}",
        f"检测时间：{now_cn}（北京时间）",
        "  |  ".join([
            plain_stat("订阅", "subscriptions"),
            plain_stat("收藏", "favorited"),
            plain_stat("浏览", "views"),
        ]),
        f"本次新评论 {shown_count} 条",
        "\n\n".join(plain_comment_blocks),
    ]
    xhh_lines = _xhh_plain_lines(xhh_posts, yesterday_xhh, hour_xhh, xhh_day_label)
    if xhh_lines:
        plain_parts.append("小黑盒帖子数据\n" + "\n".join(xhh_lines))
    plain_parts.append(f"实时监控看板：{dashboard}")
    plain = "\n\n".join(plain_parts)

    # KPI 派生副指标（留存率 / 收藏比 / 浏览转化率）
    subs_now = steam_info.get("subscriptions")
    favs_now = steam_info.get("favorited")
    views_now = steam_info.get("views")
    life_subs = steam_info.get("lifetime_subscriptions")
    subs_note = (
        f"累计 {_format_num(life_subs)} · 留存 {subs_now / life_subs * 100:.1f}%"
        if isinstance(subs_now, int) and isinstance(life_subs, int) and life_subs > 0
        else ""
    )
    favs_note = (
        f"收藏/订阅 {favs_now / subs_now * 100:.1f}%"
        if isinstance(favs_now, int) and isinstance(subs_now, int) and subs_now > 0
        else ""
    )
    views_note = (
        f"浏览转化率 {subs_now / views_now * 100:.1f}%"
        if isinstance(subs_now, int) and isinstance(views_now, int) and views_now > 0
        else ""
    )

    cover_url = _safe_email_image(steam_info.get("preview_url"))
    cover_cell = (
        f'<td width="64" valign="middle" style="padding-right:14px;">'
        f'<img src="{cover_url}" width="52" height="52" alt="" '
        f'style="display:block;width:52px;height:52px;border-radius:12px;border:1px solid rgba(255,255,255,0.22);"></td>'
        if cover_url
        else ""
    )

    cards = [_email_thread_card(thread, emoji_map, highlight_set) for thread in threads]
    safe_title = html.escape(title)
    safe_dash = html.escape(dashboard, quote=True)
    html_body = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    @media only screen and (max-width: 520px) {{
      .em-pad {{ padding-left: 14px !important; padding-right: 14px !important; }}
      .em-stack {{ display: block !important; width: 100% !important; }}
      .em-spacer {{ display: block !important; width: 100% !important; height: 8px !important; }}
    }}
  </style>
</head>
<body style="margin:0;padding:0;background:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei','Segoe UI',sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7;padding:20px 10px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;table-layout:fixed;border-radius:16px;overflow:hidden;border:1px solid #dde5f0;background:#ffffff;">
          <!-- Header -->
          <tr>
            <td class="em-pad" style="padding:18px 22px;background:#111827;color:#ffffff;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">
                <tr>
                  {cover_cell}
                  <td valign="middle" style="word-break:break-word;">
                    <div style="font-size:11px;font-weight:700;letter-spacing:1.2px;color:#93c5fd;line-height:1.5;">
                      STEAM WORKSHOP MONITOR
                      <span style="display:inline-block;margin-left:6px;padding:1px 9px;border-radius:999px;background:#1e3a8a;border:1px solid #3b82f6;color:#dbeafe;font-size:11px;font-weight:700;letter-spacing:0;vertical-align:1px;">新评论 {shown_count} 条</span>
                    </div>
                    <div style="margin-top:4px;font-size:18px;font-weight:800;line-height:1.3;color:#ffffff;">{safe_title}</div>
                    <div style="margin-top:6px;font-size:12px;color:#cbd5e1;">
                      检测时间 <span style="color:#fde68a;font-weight:600;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;">{html.escape(now_cn)}</span>（北京时间）
                    </div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Steam KPI Strip -->
          <tr>
            <td class="em-pad" style="padding:16px 22px 14px;background:#ffffff;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">
                <tr>
                  {_stat_cell("总订阅人数", subs_now if subs_now is not None else "-", steam_day_label, _metric_delta(subs_now, yesterday_point.get("subscriptions")), _metric_delta(subs_now, hour_ago_point.get("subscriptions")), "#3b82f6", subs_note)}
                  <td class="em-spacer" width="10" style="width:10px;font-size:0;line-height:0;">&nbsp;</td>
                  {_stat_cell("收藏数", favs_now if favs_now is not None else "-", steam_day_label, _metric_delta(favs_now, yesterday_point.get("favorited")), _metric_delta(favs_now, hour_ago_point.get("favorited")), "#f59e0b", favs_note)}
                  <td class="em-spacer" width="10" style="width:10px;font-size:0;line-height:0;">&nbsp;</td>
                  {_stat_cell("总浏览量", views_now if views_now is not None else "-", steam_day_label, _metric_delta(views_now, yesterday_point.get("views")), _metric_delta(views_now, hour_ago_point.get("views")), "#10b981", views_note)}
                </tr>
              </table>
            </td>
          </tr>

          <!-- Comments First -->
          <tr>
            <td class="em-pad" style="padding:4px 22px 10px;background:#ffffff;">
              <div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:10px;">
                新评论内容
                <span style="margin-left:6px;font-size:12px;font-weight:500;color:#64748b;">时间均为北京时间</span>
              </div>
              {''.join(cards)}
            </td>
          </tr>

          <!-- Xiaoheihe Summary -->
          {_xhh_html_block(xhh_posts, yesterday_xhh, hour_xhh, xhh_day_label)}

          <!-- Footer -->
          <tr>
            <td class="em-pad" style="padding:16px 22px 20px;background:#f8fafc;border-top:1px solid #e5ebf3;">
              <div style="font-size:12px;color:#64748b;line-height:1.5;">
                由 Mod 监控服务自动推送 · 所有时间均为北京时间 (UTC+8)
              </div>
              <div style="margin-top:10px;">
                <a href="{safe_dash}" style="display:inline-block;padding:8px 15px;border-radius:9px;background:#2563eb;color:#ffffff;text-decoration:none;font-size:12px;font-weight:700;">打开实时看板 ↗</a>
              </div>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return plain, html_body


def _format_steam_time(ts):
    """把 Steam 秒级时间戳转成北京时间，便于页面直接展示。"""
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _format_file_size(num_bytes):
    try:
        size = int(num_bytes or 0)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def fetch_steam_details(file_id):
    """通过 Steam 官方接口获取订阅数、收藏数、浏览量。

    该接口没有独立的语义化版本号（如 v0.1.0），只能拿到更新时间和文件大小，
    页面上用这两项作为当前版本标识。
    """
    url = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
    _prefer_ipv4()
    last_exc = None
    details = None
    for attempt in range(2):
        try:
            resp = requests.post(
                url,
                data={"itemcount": 1, "publishedfileids[0]": file_id},
                timeout=20,
            )
            resp.raise_for_status()
            items = ((resp.json() or {}).get("response") or {}).get("publishedfiledetails") or []
            if not items:
                raise RuntimeError("Steam 接口返回空的 publishedfiledetails")
            item = items[0]
            if int(item.get("result", 0) or 0) != 1:
                raise RuntimeError(f"Steam 接口返回异常 result={item.get('result')}")
            details = item
            break
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.5)
    if details is None:
        raise RuntimeError(f"获取 Steam 详情失败: {last_exc}")

    time_created = int(details.get("time_created", 0) or 0)
    time_updated = int(details.get("time_updated", 0) or 0)
    file_size = int(details.get("file_size", 0) or 0)
    return {
        "title": details.get("title", f"Mod {file_id}"),
        "subscriptions": int(details.get("subscriptions", 0)),
        "favorited": int(details.get("favorited", 0)),
        "views": int(details.get("views", 0)),
        "time_created": time_created,
        "time_updated": time_updated,
        "time_created_text": _format_steam_time(time_created),
        "time_updated_text": _format_steam_time(time_updated),
        "file_size": file_size,
        "file_size_text": _format_file_size(file_size),
        "preview_url": details.get("preview_url", ""),
        "lifetime_subscriptions": int(details.get("lifetime_subscriptions", 0) or 0),
        "lifetime_favorited": int(details.get("lifetime_favorited", 0) or 0),
        "content_hash": str(details.get("hcontent_file", "") or ""),
    }


def _steam_comment_time(node):
    """Steam 页面里会有空的 timestamp 占位节点，取真正带时间的那个。

    title 里是 PST 原文，页面和邮件统一转成北京时间。
    """
    for time_el in node.select(".commentthread_comment_timestamp"):
        raw_ts = (time_el.get("data-timestamp") or "").strip()
        if raw_ts.isdigit():
            china_time = _format_steam_time(raw_ts)
            if china_time:
                return china_time
        title = (time_el.get("title") or "").strip()
        text = time_el.get_text(strip=True)
        if title or text:
            return title or text
    return ""


def _first_srcset_url(value):
    """srcset 可能是单地址，也可能是 'url 1x, url 2x'，取第一张可用图。"""
    if not value:
        return ""
    first = value.split(",")[0].strip()
    return first.split(" ")[0].strip()


def _steam_comment_avatar(node):
    """头像在评论作者链接里。静态图有 src，动态头像往往只有 srcset。"""
    avatar_box = node.select_one(".commentthread_comment_avatar")
    if not avatar_box:
        return ""
    link = avatar_box.select_one("a")
    if not link:
        return ""
    img = link.select_one("img")
    if img:
        src = (img.get("src") or "").strip()
        if src:
            return src
        srcset_url = _first_srcset_url(img.get("srcset"))
        if srcset_url:
            return srcset_url
    source = link.select_one("source[srcset]")
    if source:
        return _first_srcset_url(source.get("srcset"))
    return ""


def _steam_comment_text(text_el):
    """Steam 评论用 <br> 分段，提取时保留换行，避免整段粘成一行。"""
    if not text_el:
        return ""
    for br in text_el.find_all("br"):
        br.replace_with("\n")
    lines = [line.strip() for line in text_el.get_text("").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _parse_steam_rating(soup):
    """从工坊页解析展示星级和评价人数。

    官方详情接口不返回评分，页面上的星星图文件名形如 4-star_large.png。
    评价不足时 Steam 可能不渲染星星，这时 stars 保持为空。
    """
    stars = None
    rating_count = None
    img = soup.select_one(".fileRatingDetails img")
    src = (img.get("src") or "") if img else ""
    star_match = re.search(r"/([1-5])-star", src)
    if star_match:
        stars = int(star_match.group(1))
    num_el = soup.select_one(".numRatings")
    if num_el:
        count_match = re.search(r"([\d,]+)", num_el.get_text(" ", strip=True))
        if count_match:
            rating_count = int(count_match.group(1).replace(",", ""))
    return {"stars": stars, "rating_count": rating_count}


def fetch_steam_comments(file_id):
    """抓取 Steam 创意工坊页面最新评论，并顺带解析星级。"""
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}&l=schinese"
    # 国内服务器直连 steamcommunity.com 会超时，评论页走中转
    resp = proxy_get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    rating = _parse_steam_rating(soup)
    comments = []
    for node in soup.select(".commentthread_comment"):
        cid = node.get("id", "")
        author_el = node.select_one(".commentthread_author_link")
        text_el = node.select_one(".commentthread_comment_text")
        badge_el = node.select_one(".commentthread_workshop_authorbadge")
        author = author_el.get_text(strip=True) if author_el else "未知用户"
        text = _steam_comment_text(text_el)
        ts = _steam_comment_time(node)
        if cid and text:
            comments.append({
                "id": cid,
                "source": "Steam 创意工坊",
                "author": author,
                "author_url": author_el.get("href", "") if author_el else "",
                "avatar": _steam_comment_avatar(node),
                "is_author": bool(badge_el),
                "text": text,
                "time": ts,
                "url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}",
            })
    return comments[:15], rating


def _ordered_unique_ids(ids):
    ordered = []
    seen = set()
    for cid in ids:
        if cid and cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered


def _previous_run_point(history):
    """邮件新增对比上一次检测。定时任务是 5 分钟一次，所以这里就是约 5 分钟前。"""
    if not history:
        return None
    return history[-1]


def _parse_history_time(time_text):
    text = str(time_text or "")[:16]
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(
            tzinfo=timezone(timedelta(hours=8))
        )
    except ValueError:
        return None


def _trim_history(history, keep_days=HISTORY_KEEP_DAYS):
    """只保留最近几天的趋势点。折线图和较昨日对比都只需要这段窗口。"""
    history = list(history or [])
    if not history:
        return []
    latest_time = None
    for item in reversed(history):
        latest_time = _parse_history_time(item.get("time"))
        if latest_time:
            break
    if not latest_time:
        return history[-HISTORY_LIMIT:]
    cutoff = latest_time - timedelta(days=keep_days)
    trimmed = []
    for item in history:
        point_time = _parse_history_time(item.get("time"))
        if point_time is None or point_time >= cutoff:
            trimmed.append(item)
    return trimmed[-HISTORY_LIMIT:]


def _find_yesterday_point(history, today, require_xhh=False):
    """取今天之前最后一条历史，作为较昨日对比点。"""
    yesterday_point = None
    for item in history or []:
        day = str(item.get("time") or "")[:10]
        if day and today and day < today:
            if require_xhh and not _history_has_xhh(item):
                continue
            yesterday_point = item
    return yesterday_point


def _find_hour_ago_point(history, now_text, require_xhh=False):
    """取一小时前最近的一条历史，作为较上小时对比点。"""
    now = _parse_history_time(now_text)
    if not now:
        return None
    target = now - timedelta(hours=1)
    hour_ago_point = None
    for item in history or []:
        point_time = _parse_history_time(item.get("time"))
        if point_time and point_time <= target:
            if require_xhh and not _history_has_xhh(item):
                continue
            hour_ago_point = item
    return hour_ago_point


def send_test_email(
    now_cn,
    steam_info,
    comments=None,
    history=None,
    xhh_posts=None,
    emoji_map=None,
):
    """测试邮件沿用新评论的 HTML 格式，方便直接核对样式。"""
    preview_comments = comments or []
    plain_body, html_body = build_new_comment_email(
        now_cn,
        steam_info,
        preview_comments,
        history,
        xhh_posts,
        emoji_map=emoji_map,
    )
    plain_body = "这是一封 Mod 监控测试邮件。\n\n" + plain_body
    ok = send_email("【Mod 监控】测试邮件", plain_body, html_body)
    print("测试邮件发送结果:", "成功" if ok else "失败")
    return ok


def _is_xhh_comment(comment):
    comment_id = str((comment or {}).get("id") or "")
    source = str((comment or {}).get("source") or "")
    return comment_id.startswith("xhh_") or source.startswith("小黑盒")


def _steam_comments_from_data(data):
    """Steam 抓取失败时，只回填上次的工坊评论，避免把小黑盒评论误当成 Steam。"""
    return [
        comment
        for comment in (data.get("recent_comments") or [])
        if not _is_xhh_comment(comment)
    ]


def _collect_xhh_comments(xhh_result):
    comments = []
    for post in (xhh_result or {}).get("posts") or []:
        post_title = post.get("title") or "帖子"
        post_url = post.get("url") or ""
        for comment in post.get("recent_comments") or []:
            item = dict(comment)
            item.setdefault("source", f"小黑盒 · {post_title}")
            item.setdefault("url", post_url)
            comments.append(item)
    return comments


def _is_backfill_comment(comment, previous_updated_at):
    """补抓到的旧楼中楼只入库，不按新评论发邮件。"""
    previous_updated_at = str(previous_updated_at or "")
    comment_time = str((comment or {}).get("time") or "")
    return bool(previous_updated_at and comment_time and comment_time < previous_updated_at)


def _comment_thread_key(comment):
    """Steam 评论各自成楼；小黑盒主楼和楼中楼共用 root_id。"""
    if _is_xhh_comment(comment):
        return _comment_root_id(comment)
    return str((comment or {}).get("id") or "")


def _trim_comments_keep_threads(comments, limit=COMMENT_LIMIT):
    """按整楼裁剪评论。宁可少留一楼，也不把楼中楼拆成半截。"""
    comments = list(comments or [])
    if len(comments) <= limit:
        return comments

    threads = []
    thread_map = {}
    for comment in comments:
        key = _comment_thread_key(comment)
        if not key:
            continue
        if key not in thread_map:
            thread_map[key] = []
            threads.append(key)
        thread_map[key].append(comment)

    def thread_latest(key):
        return max(str(item.get("time") or "") for item in thread_map[key])

    threads.sort(key=thread_latest, reverse=True)
    kept = []
    for key in threads:
        thread = thread_map[key]
        # 最新一楼即使超过上限也整楼保留，避免页面只剩半截回复
        if kept and len(kept) + len(thread) > limit:
            break
        kept.extend(thread)
        if len(kept) >= limit:
            break
    kept.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    return kept


def _trim_seen_ids(seen_ordered, current_ids, extra_limit=STATE_ID_LIMIT):
    """当前还能抓到的评论 ID 必须留下，否则下次会被当成新评论重复提醒。"""
    current_ordered = _ordered_unique_ids(current_ids)
    current_set = set(current_ordered)
    extras = [
        comment_id
        for comment_id in _ordered_unique_ids(seen_ordered)
        if comment_id not in current_set
    ]
    return extras[-extra_limit:] + current_ordered


def _merge_recent_comments(steam_comments, xhh_comments, limit=COMMENT_LIMIT):
    merged = list(steam_comments or []) + list(xhh_comments or [])
    merged.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    # 楼中楼要整楼展示，按楼裁剪，避免旧回复被拦腰截断
    return _trim_comments_keep_threads(merged, limit)


def _cleanup_saved_payload(data, state, steam_comments, xhh_comments):
    """每次落盘前清掉超出保留范围的历史、评论和已见 ID。"""
    data["history"] = _trim_history(data.get("history") or [])
    data["recent_comments"] = _trim_comments_keep_threads(data.get("recent_comments") or [])
    kept_ids = {
        comment.get("id")
        for comment in data["recent_comments"]
        if comment.get("id")
    }

    xhh_data = data.get("xhh") or {}
    for post in xhh_data.get("posts") or []:
        # 帖子里的评论只保留看板还在展示的那些，避免和 recent_comments 重复堆积
        post["recent_comments"] = [
            comment
            for comment in (post.get("recent_comments") or [])
            if comment.get("id") in kept_ids
        ]
    data["xhh"] = xhh_data
    data.pop("posts", None)

    if steam_comments:
        state["seen_ids"] = _trim_seen_ids(
            state.get("seen_ids") or [],
            [comment.get("id") for comment in steam_comments],
        )
    else:
        # 这次没拿到 Steam 评论时不要按空列表裁剪，避免恢复后重复提醒
        state["seen_ids"] = _ordered_unique_ids(state.get("seen_ids") or [])[-STATE_ID_LIMIT:]

    if xhh_comments:
        state["xhh_seen_ids"] = _trim_seen_ids(
            state.get("xhh_seen_ids") or [],
            [comment.get("id") for comment in xhh_comments],
        )
    else:
        # Cookie 失效或抓取失败时评论列表为空，这时裁剪会丢掉仍有效的已见 ID
        state["xhh_seen_ids"] = _ordered_unique_ids(state.get("xhh_seen_ids") or [])


def _notify_new_xhh_comments(
    now_cn,
    steam_info,
    data,
    state,
    xhh_comments,
    cookie_status,
    xhh_posts=None,
    previous_xhh_posts=None,
    emoji_map=None,
):
    """小黑盒新评论单独记 ID。第一次接入时只建档，避免把历史评论全部发邮件。"""
    seen_ordered = _ordered_unique_ids(state.get("xhh_seen_ids", []))
    seen_ids = set(seen_ordered)
    is_first_xhh = len(seen_ids) == 0
    # Cookie 失效时先不建档，否则下次恢复后会把历史评论全部当成新评论发出去
    if is_first_xhh and cookie_status != "ok" and not xhh_comments:
        print("小黑盒评论尚未建档，等待抓取成功")
        return []

    new_comments = []
    for comment in xhh_comments:
        comment_id = comment.get("id")
        if comment_id and comment_id not in seen_ids:
            seen_ids.add(comment_id)
            seen_ordered.append(comment_id)
            new_comments.append(comment)

    notify_comments = [
        comment
        for comment in _notifyable_comments(new_comments)
        if not _is_backfill_comment(comment, data.get("updated_at"))
    ]
    if notify_comments and not is_first_xhh:
        # 邮件展示整楼，但计数仍只统计这次真正要提醒的新评论，并高亮真正新增的回复
        email_comments = _expand_xhh_email_comments(notify_comments, xhh_comments)
        highlight_ids = {c.get("id") for c in notify_comments if c.get("id")}
        plain_body, html_body = build_new_comment_email(
            now_cn,
            steam_info,
            email_comments,
            data.get("history") or [],
            xhh_posts,
            comment_count=len(notify_comments),
            emoji_map=emoji_map,
            highlight_ids=highlight_ids,
        )
        send_email(
            f"【Mod 监控】小黑盒收到 {len(notify_comments)} 条新评论",
            plain_body,
            html_body,
        )
        print(f"小黑盒新评论: {len(notify_comments)}")
    elif new_comments and not is_first_xhh:
        print(f"小黑盒新增评论无需提醒: {len(new_comments)}")
    elif is_first_xhh:
        print(f"小黑盒评论首次建档: {len(seen_ordered)} 条")

    # 先记下全部已见 ID，落盘前再统一清理，避免当前评论被截断后重复提醒
    state["xhh_seen_ids"] = seen_ordered
    return new_comments


def _update_xhh_monitor(data, state):
    """抓取小黑盒帖子，并把 Cookie 状态写入看板数据。Cookie 本身不落盘到 data.json。"""
    previous = data.get("xhh") or {}
    try:
        result = xhh.fetch_all(
            previous_posts=previous.get("posts") or [],
            floor_child_nums=state.get("xhh_floor_child_nums") or {},
        )
    except Exception as exc:
        print("小黑盒抓取失败:", exc)
        result = previous or {"cookie_status": "missing", "posts": []}

    status = result.get("cookie_status") or "missing"
    if status == "expired":
        if not state.get("xhh_alert_sent"):
            now_cn = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
            alert_plain, alert_html = build_cookie_expired_email(now_cn)
            send_email(
                "【Mod 监控】小黑盒 Cookie 已过期",
                alert_plain,
                alert_html,
            )
            state["xhh_alert_sent"] = True
            print("已发送小黑盒 Cookie 过期提醒")
        else:
            print("小黑盒 Cookie 仍失效，已提醒过，本次不再发邮件")
    elif status == "ok":
        state["xhh_alert_sent"] = False
    elif status == "error":
        print("小黑盒接口临时异常，保留上次帖子数据且不误报 Cookie 过期")

    active_link_ids = {
        str(post.get("link_id") or "")
        for post in (result.get("posts") or [])
        if post.get("link_id")
    }
    floor_child_nums = {
        k: v
        for k, v in (state.get("xhh_floor_child_nums") or {}).items()
        if not active_link_ids or k in active_link_ids
    }
    for post in result.get("posts") or []:
        link_id = str(post.get("link_id") or "")
        current_nums = post.pop("floor_child_nums", None)
        if link_id and isinstance(current_nums, dict):
            floor_child_nums[link_id] = current_nums
    state["xhh_floor_child_nums"] = floor_child_nums

    print(f"小黑盒 Cookie 状态: {status}，帖子 {len(result.get('posts') or [])} 条")
    return result


def main():
    lock_fp = acquire_lock()
    rotate_monitor_log()
    now_cn = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    state = load_json(STATE_FILE, {"seen_ids": []})
    seen_ids_ordered = _ordered_unique_ids(state.get("seen_ids", []))
    seen_ids = set(seen_ids_ordered)
    is_first_run = len(seen_ids) == 0

    data = load_json(DATA_FILE, {
        "updated_at": "",
        "steam": {},
        "history": [],
        "recent_comments": [],
    })

    steam_ok = True
    prev_steam = data.get("steam") or {}
    try:
        steam_info = fetch_steam_details(STEAM_WORKSHOP_ID)
    except Exception as e:
        print("Steam 详情抓取失败:", e)
        steam_ok = False
        steam_info = prev_steam
        if not steam_info:
            raise
    steam_rating = None
    try:
        steam_comments, steam_rating = fetch_steam_comments(STEAM_WORKSHOP_ID)
    except Exception as e:
        print("Steam 评论抓取失败:", e)
        # 接口限流时保留上次评论，避免页面被清空
        steam_comments = _steam_comments_from_data(data)

    # 详情接口不含星级；页面抓取失败时沿用上次评分，避免看板上的星星被清空
    if steam_rating is not None:
        steam_info["stars"] = steam_rating.get("stars")
        steam_info["rating_count"] = steam_rating.get("rating_count")
    else:
        if prev_steam.get("stars") is not None:
            steam_info["stars"] = prev_steam["stars"]
        if prev_steam.get("rating_count") is not None:
            steam_info["rating_count"] = prev_steam["rating_count"]

    # 检测新评论
    new_comments = []
    for c in steam_comments:
        if c["id"] not in seen_ids:
            seen_ids.add(c["id"])
            seen_ids_ordered.append(c["id"])
            new_comments.append(c)

    previous_xhh_posts = ((data.get("xhh") or {}).get("posts") or [])
    xhh_result = _update_xhh_monitor(data, state)
    xhh_comments = _collect_xhh_comments(xhh_result)
    xhh_posts = xhh_result.get("posts") or []

    emoji_map = xhh.load_local_emoji_map(data.get("emoji_map") or {})

    # 首次运行时不发历史评论轰炸，只记录当前已存在的 ID
    notify_comments = _notifyable_comments(new_comments)
    if notify_comments and not is_first_run:
        highlight_ids = {c.get("id") for c in notify_comments if c.get("id")}
        plain_body, html_body = build_new_comment_email(
            now_cn,
            steam_info,
            notify_comments,
            data.get("history") or [],
            xhh_posts,
            emoji_map=emoji_map,
            highlight_ids=highlight_ids,
        )
        send_email(
            f"【Mod 监控】收到 {len(notify_comments)} 条新评论（订阅 {steam_info['subscriptions']}）",
            plain_body,
            html_body,
        )
    elif new_comments and not is_first_run:
        print(f"Steam 新评论均为作者回复，跳过邮件: {len(new_comments)}")

    _notify_new_xhh_comments(
        now_cn,
        steam_info,
        data,
        state,
        xhh_comments,
        xhh_result.get("cookie_status") or "missing",
        xhh_posts,
        previous_xhh_posts,
        emoji_map,
    )

    # 手动触发测试邮件时，无视是否有新评论
    if os.environ.get("TEST_EMAIL", "").strip().lower() == "true":
        send_test_email(
            now_cn,
            steam_info,
            steam_comments[:3],
            data.get("history") or [],
            xhh_posts,
            emoji_map,
        )

    # 追加历史趋势，只保留最近 3 天，折线图也按这个窗口展示
    history = data.get("history", [])
    previous_xhh_snapshot = {}
    for item in reversed(history):
        if _history_has_xhh(item):
            previous_xhh_snapshot = item.get("xhh") or {}
            break
    if steam_ok and isinstance(steam_info.get("subscriptions"), int):
        history.append({
            "time": now_cn,
            "subscriptions": steam_info["subscriptions"],
            "favorited": steam_info["favorited"],
            "views": steam_info["views"],
            # 记下小黑盒当时的数据，看板才能算“较昨日 / 较上小时”
            "xhh": _xhh_history_snapshot(xhh_posts, previous_xhh_snapshot),
        })
    elif history:
        # Steam 详情偶发失败时不写伪造的 Steam 曲线点，仅更新最后一条快照的小黑盒数据
        print("Steam 详情本次未更新，跳过新增趋势点")
    history = _trim_history(history)

    data["updated_at"] = now_cn
    data["steam"] = steam_info
    data["history"] = history
    data["recent_comments"] = _merge_recent_comments(steam_comments, xhh_comments)
    data["xhh"] = xhh_result
    data["emoji_map"] = emoji_map
    state["seen_ids"] = seen_ids_ordered
    _cleanup_saved_payload(data, state, steam_comments, xhh_comments)

    save_json(DATA_FILE, data)
    save_json(STATE_FILE, state)
    print(
        f"[{now_cn}] 完成！订阅: {steam_info['subscriptions']}，"
        f"Steam 新评论: {len(new_comments)}（提醒 {len(_notifyable_comments(new_comments))}），"
        f"小黑盒评论: {len(xhh_comments)}"
    )
    # 线上看板读服务器本地 data.json，不再每 5 分钟提交，避免 Git 历史膨胀
    lock_fp.close()


if __name__ == "__main__":
    main()
