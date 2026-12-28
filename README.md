# Mod 订阅与评论监控看板

监控 Steam 创意工坊模组「旧时代遗物 / Relic Archive」（ID `3863382855`）的订阅、收藏、浏览量，以及工坊评论。同时监控 `xhh_links.json` 里配置的小黑盒帖子。

当前由阿里云 ECS 每 5 分钟运行一次 `monitor.py`，看板由服务器 Nginx 直接提供。

## 本地文件

- `monitor.py`：抓取 Steam / 小黑盒数据、对比新评论、写 JSON
- `xhh.py`：小黑盒签名请求和 Cookie 校验
- `xhh_api.py`：更新 Cookie 的本地接口，默认监听 `127.0.0.1:8787`
- `xhh_links.json`：小黑盒监控页面列表
- `index.html`：静态看板
- `data.json` / `state.json`：由脚本自动生成
- `.env`：SMTP、中转和 `ADMIN_TOKEN`，不提交到 git
- `xhh_cookie.txt`：小黑盒 Cookie，不提交到 git

## 访问

- 看板：http://120.24.174.48:8080/
- Cookie 更新接口经 Nginx 反代为同域 `POST /api/xhh-cookie`，页面不要直接请求 8787

首次运行只会记录当前评论 ID，不会把历史评论全部发邮件。之后发现新评论才会通知。小黑盒 Cookie 失效时会发一封提醒，恢复正常后才会再次允许提醒。
