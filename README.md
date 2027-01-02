# smzdm-monitor

什么值得买（SMZDM）好价监控与 Telegram 推送工具：

- **GitHub Actions 定时监控**：每 1 小时抓取精选/发现好价流，并按需低频搜索监控关键词；把候选交给大模型核价，符合条件时推送 Telegram 提醒。
- **Cloudflare Worker Telegram 机器人**：接收 Telegram 消息（增删改查监控清单、立即查价），更新仓库里的 `watchlist.json` 并触发一次 GitHub Actions 工作流。
- **通知渠道**：好价提醒和有效的即时查价结果发送到 Telegram 会话（`TG_CHAT_ID`）；A/B 路均抓取为空时按 24 小时冷却发送一次异常提醒，不发送空行情通知。

## 目录结构

```
smzdm_monitor.py            # 入口：python smzdm_monitor.py [--self-test]
smzdm_watch/
  app.py                    # 监控主流程、提示词、消息格式化、异常告警
  llm.py                    # 硅基流动 / 智谱 GLM / DeepSeek 统一调用、SSE 解析、路由降级
  smzdm.py                  # 什么值得买抓取、HTML 解析、关键词粗筛
  notify.py                 # Telegram 消息分片与发送（失败抛错）
  watchlist.py              # watchlist.json 读写、校验、通知记录清理
  runtime.py                # 单轮任务时间预算（SOFT_DEADLINE_SECONDS）
  http_client.py            # requests 会话配置（重试/连接池）
  selftest.py               # 离线自检
cf_worker.js                # Cloudflare Worker（Telegram Webhook）
watchlist.json              # 监控清单与已通知记录（由 Actions/Worker 自动更新）
scripts/vscode-push.py      # 本地一键提交并推送 GitHub / Gitea
tests/                      # pytest 离线测试
requirements.txt            # 运行依赖（固定版本）
requirements-dev.txt        # 测试依赖
```

## 配置

### GitHub Actions Secrets

在工作流运行步骤中注入：

| Secret | 必需 | 说明 |
| --- | --- | --- |
| `GLM_API_KEY` | 是（至少一个模型 Key） | 智谱 GLM API Key，监控模型路由首选 `glm47` |
| `SILICONFLOW_API_KEY` | 否 | 硅基流动 API Key，监控模型路由兜底 `sf_glm` / `sf_qwen` |
| `TG_BOT_TOKEN` | 是 | Telegram Bot Token |
| `TG_CHAT_ID` | 是 | 接收提醒的 Telegram Chat ID |
| `SMZDM_COOKIE` | 否 | 什么值得买 Web 搜索 Cookie，用于降低触发验证码概率 |
| `SMZDM_SIGN_KEY` | 否 | 可选 App API 签名 key；与 `SMZDM_USER_AGENT` 同时配置时优先走 App API，失败自动回退 Web 抓取 |
| `SMZDM_USER_AGENT` | 否 | 可选 App API `User-Agent`（需与平台及版本匹配） |
| `SMZDM_CLIENT_PLATFORM` | 否 | 可选 App API 平台（`iphone` / `android`，默认 `iphone`） |
| `SMZDM_APP_VERSION` | 否 | 可选 App API 版本号（默认 `11.1.70`） |
| `SMZDM_BROWSER` | 否 | 无头浏览器路径（默认自动探测 Chrome/Chromium/Edge），搜索触发 WAF 校验时用于执行 JS 验证 |
| `SEARCH_INTERVAL_SECONDS` | 否 | B 路关键词搜索间隔，默认 60 秒 |
| `SOFT_DEADLINE_SECONDS` | 否 | 单轮任务软截止时间，默认 1500 秒（25 分钟） |

监控模型路由（`MONITOR_ROUTE`，`smzdm_watch/llm.py`）：`glm47`（智谱免费 `glm-4.7-flash`）→ `sf_glm`（硅基流动 `zai-org/GLM-5.3-Flash`）→ `sf_qwen`（硅基流动 `Qwen/Qwen3-8B`），不接入 `ds`（节省 DeepSeek 余额）。Worker 指令解析路由（`COMMAND_ROUTE`，`cf_worker.js`）：`glm47` → `ds`（`deepseek-flash`）→ `sf_glm` → `sf_qwen`。某模型未配置 Key、限流或故障时会自动跳到下一个可用模型；免费模型列表与额度以对应控制台为准。

### Cloudflare Worker

在 Cloudflare Worker 中配置 Secrets：

| Secret | 必需 | 说明 |
| --- | --- | --- |
| `TG_BOT_TOKEN` | 是 | Telegram Bot Token |
| `TG_CHAT_ID` | 是 | 只处理来自该 Chat ID 的消息 |
| `GITHUB_TOKEN` | 是 | 需要仓库 Contents: Read & Write 和 Actions: Write 权限 |
| `GITHUB_REPO` | 是 | 仓库路径，例如 `yourname/smzdm-monitor` |
| `GITHUB_BRANCH` | 否 | 分支名，默认 `main` |
| `TG_WEBHOOK_SECRET` | 否 | `setWebhook` 时设置的 `secret_token` |
| `GLM_API_KEY` | 是（至少一个） | 指令解析首选 `glm47`（`glm-4.7-flash`） |
| `DEEPSEEK_API_KEY` | 否 | 指令解析备用 `ds`（`deepseek-flash`，仅 Worker 使用） |
| `SILICONFLOW_API_KEY` | 否 | 指令解析兜底 `sf_glm`（`zai-org/GLM-5.3-Flash`）/ `sf_qwen`（`Qwen/Qwen3-8B`） |

部署 `cf_worker.js` 后，把 Telegram Webhook 指向 Worker 地址并设置相同的 `secret_token`（显式加入 `callback_query` 以支持内联按钮回调；不传 `allowed_updates` 时 Telegram 默认也包含 `callback_query`）：

```bash
curl "https://api.telegram.org/bot<TG_BOT_TOKEN>/setWebhook" \
  -d "url=https://<worker>.<subdomain>.workers.dev" \
  -d "secret_token=<TG_WEBHOOK_SECRET>" \
  -d 'allowed_updates=["message","callback_query"]'
```

> 若之前设置 Webhook 时从未显式传过 `allowed_updates`，Telegram 默认已包含 `callback_query`，部署新版 Worker 后无需重设；若曾显式传过不含 `callback_query` 的 `allowed_updates`，需重新执行上面的 `setWebhook`。

## 使用方式

Telegram 中直接给 Bot 发消息：

- `/add 酷态科10号` / `/add 红米K80 2500以内`：由 Worker 调用模型识别标准子型号，原词固定为第 1 项（去重后候选顺延编号），以 Telegram Inline Keyboard 按钮勾选（可多选）后点「确认收录」写入监控并回查一次当前价；也可直接回复编号（如 `1`、`1 2`、`2,3`、`全部`）或「取消」
- `/watch 4T NAS 机械硬盘 900元左右`：创建泛需求关键词监控，并立即返回一次当前相关行情（带代表链接，按参考价标注是否在预算内）；以后所有相关好价都会推送（不要求同一型号）
- `/check 索尼XM5`：直接触发一次当前行情快照查询（结果发送到 Telegram，不加入监控）
- `/list` / `/del 绿联70W`（模糊匹配，忽略空格/全半角/大小写）/ `/clear` / `/help`
- 斜杠指令的价格条件由文本规则解析：`900左右/上下` 为参考价自动浮动，`900以内/以下/不超过900` 为严格上限
- 也可直接发自然语言，如 `红米 K80 2500以内`（严格上限）、`酷态科6air 65左右`（自动浮动判断）

`watchlist.json` 结构：

```json
{
  "items": [
    {"name": "酷态科 6 Air", "match_mode": "model", "ref_price": null, "mode": "auto", "added_at": "2026-12-15"},
    {"name": "4T NAS 机械硬盘", "match_mode": "keyword", "ref_price": null, "mode": "auto", "added_at": "2026-12-18"}
  ],
  "notified": {
    "https://www.smzdm.com/p/123456/": {"title": "商品名", "price": "63.9元", "at": "2026-12-16 12:00"}
  }
}
```

- `notified` 记录已推送成功的爆料 URL、报价与时间（保留 30 天），在 Telegram 发送成功后**立即写入**，发送失败不会记录；同一链接 24 小时内仅当新报价严格低于已记录价格时才会重新送审/通知，超过 24 小时可重新参与。
- 24 小时冷却规则：每个监控项 24 小时内只保留最低价推送，只有出现严格更低的价格才会再次推送；同价或更高价不会重复通知。
- 通知策略：录入/查价时若查到有效报价会返回一次当前行情，没有有效报价时明确回复“目前商品无好价爆料”；后续定时监控只有出现新的有效好价才推送，不会每轮发送空通知；若本轮 A/B 路抓取全部为空，会发送一次抓取异常提醒并在 24 小时内不重复提醒；删除监控请手动发送“删掉 xxx”或清空清单。
- 时效过滤：仅保留 72 小时内且能解析出爆料时间的爆料（兼容跨年 `YY-MM-DD` 时间格式），时间缺失或无法解析的旧帖会被剔除；推送前会尝试抓取命中项的好价详情页（`__NUXT_DATA__` 与购买步骤 DOM），补全商品图、优惠原文、商家、值率、领券链接及直达购买/评论链接，按单条图文卡片发送（`sendPhoto`，无图或失败自动回退 `sendMessage` HTML 卡片）。

## 本地开发

```bash
py -3 -m pip install -r requirements.txt -r requirements-dev.txt
PYTHONDONTWRITEBYTECODE=1 py -3 -m pytest -q
py -3 smzdm_monitor.py --self-test
node --test tests/cf_worker.test.mjs
```

本地运行不会生成日志/报错文件：日志只输出到终端 stderr，不写文件；pytest 缓存默认关闭（`-p no:cacheprovider`），入口脚本也已禁用 `__pycache__`。

本地运行监控（需先设置环境变量）：

```bash
py -3 smzdm_monitor.py
```

VS Code 中按 `Ctrl+Shift+B` 可运行 `scripts/vscode-push.py` 一键提交并推送；加 `--skip-gitea` 可跳过 Gitea 备份远程。

## 运行机制说明

- 每轮任务先抓取 A 路好价流：配置 `SMZDM_SIGN_KEY` 与 `SMZDM_USER_AGENT` 时优先走 App API 核心榜单（`综合榜-全部`、`综合榜-电脑数码`），否则或失败时回退到 Web 精选页 + 发现 JSON 流。若本地候选不足 3 条（或为泛需求关键词），再按 `SEARCH_INTERVAL_SECONDS` 间隔执行 B 路关键词搜索（最多 15 次），同样优先 App API、失败回退 Web 搜索与无头浏览器。`match_mode == "keyword"` 的泛查询会先清洗“大于等于/以上/以内/左右/寸”等条件词并规范空格（如 `电视 4K 大于等于55寸` → `电视 4K 55`），清洗后的关键词用于 B 路搜索与本地粗筛 token。
- 筛选阶段支持三项增强：App API 候选自动附带社区热度（值/不值/评论/收藏）供大模型核价；`mode == "strict"` 且纯数值价格 `<= ref_price`、无风险词并通过型号/变体校验的条目可免 LLM 直推（模型故障时仍会推送）；被上限（+20% 内）或模型拦下的接近候选会输出 `[near-miss]` 日志便于复盘。
- 关键词粗筛只负责从好价流里圈出少量候选；配件/定金/型号是否匹配等语义判断全部交给大模型。
- 所有等待与重试都受 `SOFT_DEADLINE_SECONDS` 约束，避免超过工作流超时被强制终止；B 路搜索/等待会至少预留 300 秒给后续 LLM 核价。
- 本地校验与推送脚本 `scripts/vscode-push.py` 在提交前会拦截未被 `.gitignore` 覆盖的缓存/临时文件，并在推送前依次执行 `py_compile`、`--self-test`、`pytest`（已安装时）和 `cf_worker.js` 语法检查（本机有 node 时）。
- TG `/add` 录入采用交互式型号确认：Worker 调用模型识别标准子型号（可结合 DeepSeek 联网参考），把原词作为第 1 项、去重后的候选顺延编号写入 `watchlist.json` 的 `pending`（10 分钟过期），并发送带 `☐ / ☑` 勾选按钮的内联键盘；点击按钮通过 `callback_query` 实时切换选中态与「确认收录 (N)」计数，确认后把选中项各自作为独立 `[型号]` 条目去重写入监控（保留 `meta` 等已有字段）并逐项触发 `check_item` 回查一次当前价。`/watch` 泛需求监控会立即写入清单并触发 `search_request` 返回当前相关行情预览。
- `watchlist.json` 通过 GitHub API / git 提交并发更新：工作流使用 `concurrency` 串行化，Worker 遇到 `sha` 冲突会自动重新读取并重试最多 3 次。
