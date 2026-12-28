import os
import sys
import json
import html
import fcntl
import socket
import smtplib
import subprocess
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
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
HISTORY_LIMIT = 2000
STATE_ID_LIMIT = 500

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
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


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


def _comment_plain_block(comment):
    author = comment.get("author") or "未知用户"
    if comment.get("is_author"):
        author += "（作者）"
    return "\n".join([
        f"{author} · {comment.get('source') or 'Steam 创意工坊'}",
        comment.get("time") or "",
        comment.get("text") or "",
        f"查看原文：{comment.get('url') or ''}",
    ])


def _metric_delta(current, previous):
    try:
        return int(current) - int(previous)
    except (TypeError, ValueError):
        return None


def _format_delta(delta):
    if delta is None:
        return ""
    if delta > 0:
        return f"+{delta}"
    return str(delta)


def _delta_color(delta):
    if delta is None or delta == 0:
        return "#667085"
    return "#15803d" if delta > 0 else "#b91c1c"


def _safe_email_image(url):
    """邮件里只引用 Steam 静态资源，避免把不可信地址写进 HTML。"""
    url = (url or "").strip()
    if url.startswith("https://") and (
        ".steamstatic.com/" in url or ".steamusercontent.com/" in url
    ):
        return html.escape(url, quote=True)
    return ""


def _stat_cell(label, value, delta):
    delta_html = ""
    if delta is not None:
        delta_html = (
            f'<div style="margin-top:4px;font-size:12px;color:{_delta_color(delta)};">'
            f"新增 {_format_delta(delta)}</div>"
        )
    return (
        f'<td style="width:33%;padding:8px 0;font-size:13px;color:#667085;">'
        f"{html.escape(label)}<br>"
        f'<b style="font-size:20px;color:#1b1f2a;">{html.escape(str(value))}</b>'
        f"{delta_html}</td>"
    )


def build_new_comment_email(now_cn, steam_info, comments, previous=None):
    """新评论邮件同时提供纯文本和 HTML，QQ 邮箱会优先显示 HTML。"""
    title = steam_info.get("title") or "Mod"
    previous = previous or {}
    sub_delta = _metric_delta(steam_info.get("subscriptions"), previous.get("subscriptions"))
    fav_delta = _metric_delta(steam_info.get("favorited"), previous.get("favorited"))
    view_delta = _metric_delta(steam_info.get("views"), previous.get("views"))

    def plain_stat(label, key, delta):
        text = f"{label} {steam_info.get(key, '-')}"
        if delta is not None:
            text += f"（新增 {_format_delta(delta)}）"
        return text

    plain = "\n\n".join([
        f"{title}",
        f"检测时间：{now_cn}",
        "  |  ".join([
            plain_stat("订阅", "subscriptions", sub_delta),
            plain_stat("收藏", "favorited", fav_delta),
            plain_stat("浏览", "views", view_delta),
        ]),
        f"本次新评论 {len(comments)} 条",
        "\n\n".join(_comment_plain_block(c) for c in comments),
    ])

    cards = []
    for comment in comments:
        author_raw = comment.get("author") or "未知用户"
        author = html.escape(author_raw)
        badge = '<span style="margin-left:8px;padding:2px 8px;border-radius:999px;background:#fff4d6;color:#9a6b00;font-size:12px;">作者</span>' if comment.get("is_author") else ""
        text = html.escape(comment.get("text") or "").replace("\n", "<br>")
        source = html.escape(comment.get("source") or "Steam 创意工坊")
        time_text = html.escape(comment.get("time") or "")
        url = html.escape(comment.get("url") or "", quote=True)
        avatar = _safe_email_image(comment.get("avatar"))
        if avatar:
            avatar_html = (
                f'<img src="{avatar}" width="40" height="40" alt="" '
                f'style="display:block;width:40px;height:40px;border-radius:10px;">'
            )
        else:
            letter = html.escape(author_raw[:1] or "评")
            avatar_html = (
                f'<div style="width:40px;height:40px;border-radius:10px;background:#2f6fed;'
                f'color:#ffffff;font-size:16px;font-weight:700;line-height:40px;text-align:center;">{letter}</div>'
            )
        cards.append(f"""
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 12px;background:#ffffff;border:1px solid #e6e8ee;border-radius:12px;">
          <tr>
            <td style="padding:16px 18px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td width="52" valign="top">{avatar_html}</td>
                  <td valign="top">
                    <div style="font-size:15px;font-weight:700;color:#1b1f2a;">{author}{badge}</div>
                    <div style="margin-top:4px;font-size:12px;color:#7b8494;">{source}{f' · {time_text}' if time_text else ''}</div>
                  </td>
                </tr>
              </table>
              <div style="margin-top:12px;font-size:14px;line-height:1.7;color:#2c3340;">{text}</div>
              <div style="margin-top:12px;">
                <a href="{url}" style="color:#2f6fed;text-decoration:none;font-size:13px;">查看原文</a>
              </div>
            </td>
          </tr>
        </table>
        """)

    safe_title = html.escape(title)
    html_body = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#f4f6fa;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6fa;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;">
          <tr>
            <td style="padding:22px 24px;background:#1b2436;border-radius:16px 16px 0 0;color:#ffffff;">
              <div style="font-size:13px;letter-spacing:1px;color:#9eb6ff;">MOD MONITOR</div>
              <div style="margin-top:6px;font-size:20px;font-weight:700;">{safe_title}</div>
              <div style="margin-top:8px;font-size:13px;color:#c5cedd;">检测时间 <span style="color:#fdba74;">{html.escape(now_cn)}</span> · 新评论 {len(comments)} 条</div>
            </td>
          </tr>
          <tr>
            <td style="padding:16px 24px;background:#ffffff;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  {_stat_cell("订阅", steam_info.get("subscriptions", "-"), sub_delta)}
                  {_stat_cell("收藏", steam_info.get("favorited", "-"), fav_delta)}
                  {_stat_cell("浏览", steam_info.get("views", "-"), view_delta)}
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:4px 24px 20px;background:#ffffff;border-radius:0 0 16px 16px;">
              {''.join(cards)}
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
    resp = requests.post(url, data={"itemcount": 1, "publishedfileids[0]": file_id}, timeout=20)
    resp.raise_for_status()
    details = resp.json()["response"]["publishedfiledetails"][0]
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


def fetch_steam_comments(file_id):
    """抓取 Steam 创意工坊页面最新评论"""
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}&l=schinese"
    # 国内服务器直连 steamcommunity.com 会超时，评论页走中转
    resp = proxy_get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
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
    return comments[:15]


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


def send_test_email(now_cn, steam_info, comments=None, previous=None):
    """测试邮件沿用新评论的 HTML 格式，方便直接核对样式。"""
    preview_comments = comments or []
    plain_body, html_body = build_new_comment_email(
        now_cn, steam_info, preview_comments, previous
    )
    plain_body = "这是一封 Mod 监控测试邮件。\n\n" + plain_body
    ok = send_email("【Mod 监控】测试邮件", plain_body, html_body)
    print("测试邮件发送结果:", "成功" if ok else "失败")
    return ok


def _update_xhh_monitor(data, state):
    """抓取小黑盒帖子，并把 Cookie 状态写入看板数据。Cookie 本身不落盘到 data.json。"""
    previous = data.get("xhh") or {}
    try:
        result = xhh.fetch_all()
    except Exception as exc:
        print("小黑盒抓取失败:", exc)
        result = previous or {"cookie_status": "missing", "posts": []}

    status = result.get("cookie_status") or "missing"
    if status == "expired":
        if not state.get("xhh_alert_sent"):
            send_email(
                "【Mod 监控】小黑盒 Cookie 已过期",
                "小黑盒 Cookie 已过期，请前往监控面板更新。",
            )
            state["xhh_alert_sent"] = True
            print("已发送小黑盒 Cookie 过期提醒")
        else:
            print("小黑盒 Cookie 仍失效，已提醒过，本次不再发邮件")
    elif status == "ok":
        state["xhh_alert_sent"] = False

    print(f"小黑盒 Cookie 状态: {status}，帖子 {len(result.get('posts') or [])} 条")
    return result


def main():
    lock_fp = acquire_lock()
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

    steam_info = fetch_steam_details(STEAM_WORKSHOP_ID)
    try:
        steam_comments = fetch_steam_comments(STEAM_WORKSHOP_ID)
    except Exception as e:
        print("Steam 评论抓取失败:", e)
        # 接口限流时保留上次评论，避免页面被清空
        steam_comments = data.get("recent_comments") or []

    # 检测新评论
    new_comments = []
    for c in steam_comments:
        if c["id"] not in seen_ids:
            seen_ids.add(c["id"])
            seen_ids_ordered.append(c["id"])
            new_comments.append(c)

    # 首次运行时不发历史评论轰炸，只记录当前已存在的 ID
    if new_comments and not is_first_run:
        previous = _previous_run_point(data.get("history") or [])
        plain_body, html_body = build_new_comment_email(
            now_cn, steam_info, new_comments, previous
        )
        send_email(
            f"【Mod 监控】收到 {len(new_comments)} 条新评论（订阅 {steam_info['subscriptions']}）",
            plain_body,
            html_body,
        )

    xhh_result = _update_xhh_monitor(data, state)

    # 手动触发测试邮件时，无视是否有新评论
    if os.environ.get("TEST_EMAIL", "").strip().lower() == "true":
        send_test_email(
            now_cn,
            steam_info,
            steam_comments[:3],
            _previous_run_point(data.get("history") or []),
        )

    # 追加历史趋势（保留最近 2000 条记录，足够画一个多月）
    history = data.get("history", [])
    history.append({
        "time": now_cn,
        "subscriptions": steam_info["subscriptions"],
        "favorited": steam_info["favorited"],
        "views": steam_info["views"],
    })
    history = history[-HISTORY_LIMIT:]

    data["updated_at"] = now_cn
    data["steam"] = steam_info
    data["history"] = history
    data["recent_comments"] = steam_comments[:40]
    data["xhh"] = xhh_result
    data.pop("posts", None)

    # 控制 state 文件体积，只保留最近 500 条评论 ID
    state["seen_ids"] = seen_ids_ordered[-STATE_ID_LIMIT:]

    save_json(DATA_FILE, data)
    save_json(STATE_FILE, state)
    print(f"[{now_cn}] 完成！订阅: {steam_info['subscriptions']}，新评论: {len(new_comments)}")
    git_commit_and_push()
    lock_fp.close()


if __name__ == "__main__":
    main()
