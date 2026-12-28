# Mod 订阅与评论监控看板

监控 Steam 创意工坊模组「旧时代遗物 / Relic Archive」（ID `3863382855`）的订阅、收藏、浏览量，以及工坊评论和关联小黑盒帖子。

GitHub Actions 每 15 分钟运行一次 `monitor.py`，把结果写入 `data.json`，并由 GitHub Pages 展示看板。

## 本地文件

- `.github/workflows/monitor.yml`：定时任务
- `monitor.py`：抓取数据、对比新评论、写 JSON
- `index.html`：静态看板
- `data.json` / `state.json`：由脚本自动生成

## 启用步骤

1. 配置邮箱通知 Secrets：仓库 Settings → Secrets and variables → Actions，添加：
   - `SMTP_HOST`：例如 QQ 邮箱 `smtp.qq.com`
   - `SMTP_PORT`：`465`
   - `SMTP_USER`：发件人邮箱
   - `SMTP_PASS`：SMTP 授权码，不是登录密码
   - `NOTIFY_TO`：接收提醒的邮箱
2. 开启 GitHub Pages：Settings → Pages → Deploy from a branch，分支选 `main`，目录选 `/ (root)`。
3. 打开 Actions → Mod & Posts Monitor → Run workflow，手动跑一次。如需验证邮箱，可勾选 `test_email` 发送测试邮件。
4. 看板地址：https://yuszeng.github.io/myModLookWeb/

首次运行只会记录当前评论 ID，不会把历史评论全部发邮件。之后发现新评论才会通知。
