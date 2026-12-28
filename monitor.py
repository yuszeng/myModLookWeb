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
HISTORY_LIMIT = 2000
STATE_ID_LIMIT = 500
PLAYWRIGHT_TIMEOUT_MS = 20000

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
        return False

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


def _xiaoheihe_comment_id(post_id, author, text):
    raw = f"{post_id}:{author}:{text}".encode("utf-8")
    return "xhh_" + hashlib.md5(raw).hexdigest()[:12]


def _normalize_xiaoheihe_title(title, post_id):
    title = (title or "").strip()
    if not title or title == "小黑盒 - 八千万游戏玩家社区":
        return f"小黑盒帖子 {post_id}"
    return title


def _build_xiaoheihe_comments(post_id, url, raw_comments):
    comments = []
    seen_texts = set()
    for item in raw_comments:
        text = (item.get("text") or "").strip()
        # 过滤空内容和重复评论；短评也保留，避免漏掉“顶”“好看”这类正文
        if not text or text in seen_texts:
            continue
        seen_texts.add(text)
        author = (item.get("author") or "").strip() or "社区玩家"
        comments.append({
            "id": _xiaoheihe_comment_id(post_id, author, text),
            "source": f"小黑盒 {post_id}",
            "author": author,
            "text": text[:300],
            "time": (item.get("time") or "").strip(),
            "url": url,
        })
        if len(comments) >= 15:
            break
    return comments


def fetch_xiaoheihe_post_static(post_id, url, fallback_reason=""):
    """静态请求回退：小黑盒页面是前端渲染，通常只能拿到标题和访问状态。"""
    prefix = f"{fallback_reason}；" if fallback_reason else ""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return {
                "id": post_id,
                "url": url,
                "status": f"{prefix}HTTP {resp.status_code}",
                "title": f"小黑盒帖子 {post_id}",
                "comments": [],
            }

        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else f"小黑盒帖子 {post_id}"
        comments = []
        # 兼容常见评论节点选择器；静态 HTML 多数情况下拿不到正文
        for el in soup.select("[class*='comment-item'], [class*='reply-item']")[:10]:
            text = el.get_text(" ", strip=True)
            if text:
                comments.append({
                    "author": "社区玩家",
                    "text": text[:300],
                    "time": "",
                })
        comments = _build_xiaoheihe_comments(post_id, url, comments)
        if comments:
            status = f"{prefix}ok（静态回退）"
        elif title and title != "小黑盒 - 八千万游戏玩家社区":
            status = f"{prefix}页面已访问（可能需登录/动态渲染）"
        else:
            status = f"{prefix}页面已访问（评论需动态渲染，暂未解析到正文）"
        return {
            "id": post_id,
            "url": url,
            "status": status,
            "title": _normalize_xiaoheihe_title(title, post_id),
            "comments": comments,
        }
    except Exception as e:
        return {
            "id": post_id,
            "url": url,
            "status": f"{prefix}抓取异常: {e}",
            "title": f"小黑盒帖子 {post_id}",
            "comments": [],
        }


def _extract_xiaoheihe_page(page):
    """从已渲染页面提取标题和可见评论。选择器按小黑盒帖子页常见结构编写。"""
    return page.evaluate(
        """() => {
            const titleEl = document.querySelector(
                '.section-title__content, .bbs-content__title, .hb-bbs-link h1, h1'
            );
            const title = ((titleEl && titleEl.innerText) || document.title || '').trim();
            const items = [];
            const pushItem = (author, text, time) => {
                const cleanText = (text || '').replace(/\\s+/g, ' ').trim();
                if (cleanText) {
                    items.push({
                        author: (author || '').trim(),
                        text: cleanText,
                        time: (time || '').trim(),
                    });
                }
            };

            document.querySelectorAll('.link-comment__comment-item').forEach((node) => {
                const authorEl = node.querySelector('.info-box__username');
                const contentEl = node.querySelector('.comment-item__content');
                const timeEl = node.querySelector(
                    '.info-box__time, .comment-item__time, .comment-item__create-time'
                );
                pushItem(
                    authorEl ? authorEl.innerText : '',
                    contentEl ? contentEl.innerText : '',
                    timeEl ? timeEl.innerText : ''
                );
                node.querySelectorAll('.comment-children-item, .children-item').forEach((reply) => {
                    const replyAuthor = reply.querySelector('.children-item__comment-creator');
                    const replyText = reply.querySelector('.children-item__comment-content');
                    pushItem(
                        replyAuthor ? replyAuthor.innerText : '',
                        replyText ? replyText.innerText : '',
                        ''
                    );
                });
            });

            // 页面结构变化时，退回到更宽泛的可见评论节点
            if (!items.length) {
                document.querySelectorAll(
                    '.comment-item__content, .children-item__comment-content'
                ).forEach((el) => pushItem('', el.innerText, ''));
            }
            return { title, items };
        }"""
    )


def _scrape_xiaoheihe_post_with_page(page, post_id, url):
    page.goto(url, wait_until="domcontentloaded", timeout=PLAYWRIGHT_TIMEOUT_MS)
    try:
        page.wait_for_selector(
            "#page-bbs-link, .hb-bbs-link, .link-comment, .section-title__content",
            timeout=PLAYWRIGHT_TIMEOUT_MS,
        )
    except Exception:
        # 页面骨架未出现时仍尝试提取，失败则交给上层回退
        pass
    try:
        page.wait_for_selector(
            ".link-comment__comment-item, .comment-item__content, .link-comment",
            timeout=8000,
        )
    except Exception:
        # 没有评论或评论区加载慢时不视为整次任务失败
        pass

    extracted = _extract_xiaoheihe_page(page) or {}
    comments = _build_xiaoheihe_comments(post_id, url, extracted.get("items") or [])
    title = _normalize_xiaoheihe_title(extracted.get("title"), post_id)
    if comments:
        status = "ok"
    elif title != f"小黑盒帖子 {post_id}":
        status = "页面已渲染（暂未解析到可见评论）"
    else:
        status = "页面已渲染（暂未解析到标题和评论）"
    return {
        "id": post_id,
        "url": url,
        "status": status,
        "title": title,
        "comments": comments,
    }


def fetch_xiaoheihe_posts():
    """优先用 Playwright 渲染小黑盒页面；失败时回退静态抓取，不影响 Steam 流程。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        reason = f"Playwright 不可用: {e}"
        print(reason, "，回退静态抓取")
        return [
            fetch_xiaoheihe_post_static(p["id"], p["url"], reason)
            for p in XIAOHEIHE_POSTS
        ]

    results = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--disable-dev-shm-usage", "--no-sandbox", "--disable-gpu"],
            )
            context = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                locale="zh-CN",
                extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]},
            )
            page = context.new_page()
            page.set_default_timeout(PLAYWRIGHT_TIMEOUT_MS)
            try:
                for post in XIAOHEIHE_POSTS:
                    try:
                        results.append(
                            _scrape_xiaoheihe_post_with_page(page, post["id"], post["url"])
                        )
                    except Exception as e:
                        reason = f"Playwright 抓取失败: {e}"
                        print(f"小黑盒 {post['id']} {reason}，回退静态抓取")
                        results.append(
                            fetch_xiaoheihe_post_static(post["id"], post["url"], reason)
                        )
            finally:
                context.close()
                browser.close()
        return results
    except Exception as e:
        reason = f"Playwright 启动或渲染失败: {e}"
        print(reason, "，回退静态抓取")
        # 已成功抓到的帖子保留，其余帖子走静态回退
        done_ids = {item["id"] for item in results}
        for post in XIAOHEIHE_POSTS:
            if post["id"] not in done_ids:
                results.append(
                    fetch_xiaoheihe_post_static(post["id"], post["url"], reason)
                )
        return results


def _ordered_unique_ids(ids):
    ordered = []
    seen = set()
    for cid in ids:
        if cid and cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered


def send_test_email(now_cn, steam_info):
    """手动测试邮件：只汇报当前 Steam 核心数据，不依赖是否有新评论。"""
    body = "\n".join([
        "这是一封 Mod 监控测试邮件。",
        f"检测时间：{now_cn}",
        f"订阅数：{steam_info['subscriptions']}",
        f"收藏数：{steam_info['favorited']}",
        f"浏览量：{steam_info['views']}",
    ])
    ok = send_email("【Mod 监控】测试邮件", body)
    print("测试邮件发送结果:", "成功" if ok else "失败")
    return ok


def main():
    now_cn = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    state = load_json(STATE_FILE, {"seen_ids": []})
    seen_ids_ordered = _ordered_unique_ids(state.get("seen_ids", []))
    seen_ids = set(seen_ids_ordered)
    is_first_run = len(seen_ids) == 0

    data = load_json(DATA_FILE, {
        "updated_at": "",
        "steam": {},
        "history": [],
        "posts": [],
        "recent_comments": [],
    })

    # 1. Steam 数据：小黑盒抓取失败时也不能阻断这里
    steam_info = fetch_steam_details(STEAM_WORKSHOP_ID)
    try:
        steam_comments = fetch_steam_comments(STEAM_WORKSHOP_ID)
    except Exception as e:
        print("Steam 评论抓取失败:", e)
        steam_comments = []

    # 2. 小黑盒帖子：内部已做 Playwright 失败回退
    xhh_posts = []
    xhh_comments = []
    try:
        xhh_results = fetch_xiaoheihe_posts()
    except Exception as e:
        print("小黑盒抓取整体失败，跳过帖子数据:", e)
        xhh_results = [
            {
                "id": p["id"],
                "url": p["url"],
                "status": f"抓取异常: {e}",
                "title": f"小黑盒帖子 {p['id']}",
                "comments": [],
            }
            for p in XIAOHEIHE_POSTS
        ]

    for res in xhh_results:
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
            seen_ids_ordered.append(c["id"])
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

    # 手动触发测试邮件时，无视是否有新评论
    if os.environ.get("TEST_EMAIL", "").strip().lower() == "true":
        send_test_email(now_cn, steam_info)

    # 4. 追加历史趋势（保留最近 2000 条记录，足够画一个多月）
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
    data["posts"] = xhh_posts
    data["recent_comments"] = all_comments[:40]

    # 控制 state 文件体积，只保留最近 500 条评论 ID
    state["seen_ids"] = seen_ids_ordered[-STATE_ID_LIMIT:]

    save_json(DATA_FILE, data)
    save_json(STATE_FILE, state)
    print(f"[{now_cn}] 完成！订阅: {steam_info['subscriptions']}，新评论: {len(new_comments)}")


if __name__ == "__main__":
    main()
