import os
import json
import smtplib
import hashlib
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.header import Header
import requests
from bs4 import BeautifulSoup

# ====== 监控配置 ======
STEAM_WORKSHOP_ID = "3863382855"
XIAOHEIHE_POSTS = [
    {"id": "201173110", "url": "https://www.xiaoheihe.cn/app/bbs/link/201173110"},
    {"id": "201285292", "url": "https://www.xiaoheihe.cn/app/bbs/link/201285292"},
    {"id": "201335432", "url": "https://www.xiaoheihe.cn/app/bbs/link/201335432"},
]

DATA_FILE = "data.json"
STATE_FILE = "state.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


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


def send_email(subject, body):
    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASS")
    to_addr = os.environ.get("NOTIFY_TO")

    if not all([host, user, password, to_addr]):
        print("未配置完整的 SMTP 环境变量，跳过发邮件。通知内容：\n", subject, "\n", body)
        return

    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = Header(subject, "utf-8")

    try:
        with smtplib.SMTP_SSL(host, port, timeout=15) as server:
            server.login(user, password)
            server.sendmail(user, [to_addr], msg.as_string())
        print("邮件发送成功:", subject)
    except Exception as e:
        print("邮件发送失败:", e)


def fetch_steam_details(file_id):
    """通过 Steam 官方接口获取订阅数、收藏数、浏览量"""
    url = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
    resp = requests.post(url, data={"itemcount": 1, "publishedfileids[0]": file_id}, timeout=15)
    resp.raise_for_status()
    details = resp.json()["response"]["publishedfiledetails"][0]
    return {
        "title": details.get("title", f"Mod {file_id}"),
        "subscriptions": int(details.get("subscriptions", 0)),
        "favorited": int(details.get("favorited", 0)),
        "views": int(details.get("views", 0)),
        "time_updated": details.get("time_updated", 0),
    }


def _steam_comment_time(node):
    """Steam 页面里会有空的 timestamp 占位节点，取真正带时间的那个。"""
    for time_el in node.select(".commentthread_comment_timestamp"):
        title = (time_el.get("title") or "").strip()
        text = time_el.get_text(strip=True)
        if title or text:
            return title or text
    return ""


def fetch_steam_comments(file_id):
    """抓取 Steam 创意工坊页面最新评论"""
    url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}&l=schinese"
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    comments = []
    for node in soup.select(".commentthread_comment"):
        cid = node.get("id", "")
        author_el = node.select_one(".commentthread_author_link")
        text_el = node.select_one(".commentthread_comment_text")
        author = author_el.get_text(strip=True) if author_el else "未知用户"
        text = text_el.get_text(" ", strip=True) if text_el else ""
        ts = _steam_comment_time(node)
        if cid and text:
            comments.append({
                "id": cid,
                "source": "Steam 创意工坊",
                "author": author,
                "text": text,
                "time": ts,
                "url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}",
            })
    return comments[:15]


def fetch_xiaoheihe_post(post_id, url):
    """尽力抓取小黑盒网页标题、评论数及可见评论（容错处理反爬）"""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return {
                "id": post_id,
                "url": url,
                "status": f"HTTP {resp.status_code}",
                "title": f"小黑盒帖子 {post_id}",
                "comments": [],
            }

        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else f"小黑盒帖子 {post_id}"
        comments = []
        # 兼容常见评论节点选择器
        for el in soup.select("[class*='comment-item'], [class*='reply-item']")[:10]:
            text = el.get_text(" ", strip=True)
            if len(text) > 2:
                cid = "xhh_" + hashlib.md5(f"{post_id}:{text}".encode("utf-8")).hexdigest()[:12]
                comments.append({
                    "id": cid,
                    "source": f"小黑盒 {post_id}",
                    "author": "社区玩家",
                    "text": text[:300],
                    "time": "",
                    "url": url,
                })
        # 小黑盒页面是前端渲染，静态 HTML 通常拿不到评论正文
        if comments:
            status = "ok"
        elif title and title != "小黑盒 - 八千万游戏玩家社区":
            status = "页面已访问（可能需登录/动态渲染）"
        else:
            status = "页面已访问（评论需动态渲染，暂未解析到正文）"
        return {
            "id": post_id,
            "url": url,
            "status": status,
            "title": title if title != "小黑盒 - 八千万游戏玩家社区" else f"小黑盒帖子 {post_id}",
            "comments": comments,
        }
    except Exception as e:
        return {
            "id": post_id,
            "url": url,
            "status": f"抓取异常: {e}",
            "title": f"小黑盒帖子 {post_id}",
            "comments": [],
        }


def main():
    now_cn = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    state = load_json(STATE_FILE, {"seen_ids": []})
    seen_ids = set(state.get("seen_ids", []))
    is_first_run = len(seen_ids) == 0

    data = load_json(DATA_FILE, {
        "updated_at": "",
        "steam": {},
        "history": [],
        "posts": [],
        "recent_comments": [],
    })

    # 1. Steam 数据
    steam_info = fetch_steam_details(STEAM_WORKSHOP_ID)
    steam_comments = fetch_steam_comments(STEAM_WORKSHOP_ID)

    # 2. 小黑盒帖子
    xhh_posts = []
    xhh_comments = []
    for p in XIAOHEIHE_POSTS:
        res = fetch_xiaoheihe_post(p["id"], p["url"])
        xhh_posts.append({
            "id": res["id"],
            "title": res["title"],
            "url": res["url"],
            "status": res["status"],
        })
        xhh_comments.extend(res["comments"])

    all_comments = steam_comments + xhh_comments

    # 3. 检测新评论
    new_comments = []
    for c in all_comments:
        if c["id"] not in seen_ids:
            seen_ids.add(c["id"])
            new_comments.append(c)

    # 首次运行时不发历史评论轰炸，只记录当前已存在的 ID
    if new_comments and not is_first_run:
        lines = [
            f"检测时间：{now_cn}",
            f"当前订阅：{steam_info['subscriptions']} | 收藏：{steam_info['favorited']} | 浏览：{steam_info['views']}",
            "",
            f"发现 {len(new_comments)} 条新评论：",
            "-" * 40,
        ]
        for c in new_comments:
            lines.append(f"[{c['source']}] {c['author']} {c['time']}")
            lines.append(c["text"])
            lines.append(f"链接: {c['url']}\n")
        send_email(
            f"【Mod 监控】收到 {len(new_comments)} 条新评论（订阅 {steam_info['subscriptions']}）",
            "\n".join(lines),
        )

    # 4. 追加历史趋势（保留最近 2000 条记录，足够画一个多月）
    history = data.get("history", [])
    history.append({
        "time": now_cn,
        "subscriptions": steam_info["subscriptions"],
        "favorited": steam_info["favorited"],
        "views": steam_info["views"],
    })
    history = history[-2000:]

    data["updated_at"] = now_cn
    data["steam"] = steam_info
    data["history"] = history
    data["posts"] = xhh_posts
    data["recent_comments"] = all_comments[:40]

    # 控制 state 文件体积
    state["seen_ids"] = list(seen_ids)[-2000:]

    save_json(DATA_FILE, data)
    save_json(STATE_FILE, state)
    print(f"[{now_cn}] 完成！订阅: {steam_info['subscriptions']}，新评论: {len(new_comments)}")


if __name__ == "__main__":
    main()
