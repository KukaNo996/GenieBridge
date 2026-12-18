# 灵桥 GenieBridge · 天猫精灵大模型技能网关

面向 **天猫精灵开放平台（iap.aligenie.com）自定义技能** 的后端 WebService：接收平台 Webhook 回调，解析请求协议 2.0 的意图与用户语句，按配置路由到指定的大模型 API（OpenAI 兼容协议，如 Agnes AI），并将模型回复整理为天猫精灵要求的响应格式；同时提供一个网页管理后台，用于管理多个大模型 API、默认/按技能路由、全局提示词与系统提示词，以及查看调用日志与 Token 统计。

> 设计核心：平台要求 **2 秒内响应**，超时会重试一次，两次失败则向用户播报"服务异常"。因此网关采用「短超时（默认 1.5 秒）+ 固定降级话术 + requestId 幂等」策略，并把敏感凭据全部隔离在环境变量与加密存储中。

![概览](docs/screenshots/overview.png)

| 模型 API 管理 | 路由与提示词 |
| --- | --- |
| ![模型 API](docs/screenshots/providers.png) | ![路由与提示词](docs/screenshots/routing.png) |

![调用日志](docs/screenshots/logs.png)

---

## 1. 功能特性

| 模块 | 能力 |
| --- | --- |
| 技能网关 `POST /skill/webhook` | 解析协议 2.0 请求（`request.input.value`、`intent.name`、`context.System.application.skillId`、`session.sessionId`、`userOpenId`）；始终返回合法协议响应（`returnCode="0"`） |
| 请求幂等 | 同一 `requestId` 10 分钟内只调用一次模型，平台超时重试直接复用结果（内存缓存 + 异步任务合并） |
| 时间预算 | 单次模型请求 `LLM_TIMEOUT_MS`（默认 1500 ms，可按 Provider 覆盖为 200–1800 ms）；整体硬截止 `HARD_DEADLINE_MS`（默认 1900 ms） |
| 降级保护 | 超时、连接失败、HTTP 4xx/5xx、空回复、未配置模型、非法请求体等场景，统一返回固定降级话术（`resultType=RESULT`、`executeCode=SUCCESS`、`returnCode="0"`），不向用户暴露内部错误 |
| 回复整形 | 清理 Markdown/列表/换行/表情符号，按字数上限（20–100，默认 90，即"小于 100 字"）截断并保留句末标点；空输入返回 `ASK_INF` 追问 |
| 多轮上下文 | 按 `sessionId` 保存最近 N 轮问答（默认 4 轮，可设 1–10）；全局一份系统提示词；`userOpenId` 仅以 SHA-256 假名（`tg_xxx`）传给模型 |
| 模型接入 | OpenAI 兼容 `POST {Base URL}/chat/completions`，`Authorization: Bearer <API Key>`；支持 `temperature`、`top_p`、`max_tokens`、`timeout_ms`；解析 `choices[0].message.content` 与 `usage` |
| 路由 | 全局默认模型 + 按 `skillId` 的技能级路由（优先匹配启用中的路由，否则回退默认模型；默认模型停用时走降级话术） |
| 管理后台 `/admin` | 概览仪表盘、模型 API 增删改查/启停/连通性测试、全局设置、技能路由、调用日志筛选/刷新/10 秒轮询；纯原生 HTML/CSS/JS，无构建步骤、无外部 CDN |
| 调用日志 | 记录时间、requestId、skillId、意图、命中模型、状态、耗时、HTTP 状态、Token 用量、错误码与摘要；按 `CALL_LOG_RETENTION_DAYS`（默认 3 天）自动清理；不记录密钥与完整请求体 |
| 认证文件 | `GET /aligenie/<hash>.txt` 输出放置于 `DATA_DIR/aligenie/` 的天猫精灵技能认证文件，带路径白名单正则防穿越 |
| 安全 | 模型密钥 AES-256-GCM 加密入库、接口/页面仅返回末 4 位掩码；管理会话 HttpOnly 签名 Cookie + CSRF 自定义头；登录失败限流；安全响应头与 CSP；日志正则脱敏；启动缺配置即失败 |

---

## 2. 协议依据与关键约束（官方文档核对）

| 项目 | 说明 |
| --- | --- |
| 回调方式 | 平台以 **HTTP(S) POST + JSON** 调用开发者在"后端服务 → 服务部署 → 自建 Web Service"中配置的 URL |
| 请求体（2.0） | `version:"2.0"`、`session{new, sessionId}`、`context.System{application{genieAppId, skillId}, user{userOpenId, accessToken, userUnionIds}, device{deviceOpenId}, apiAccessToken}`、`context.extendInfo`、`request{type:"IntentRequest", requestId, timestamp, input{type:"TEXT", value}, intent{name, slots{...}, confirmationStatus}}` |
| 响应体（2.0） | `returnCode`（`"0"` 表示成功）、`returnErrorSolution`、`returnMessage`、`returnValue{reply, resultType, executeCode}`；枚举 `resultType`：`RESULT` / `ASK_INF` / `CONFIRM`；`executeCode`：`SUCCESS` / `PARAMS_ERROR` / `EXECUTE_ERROR` / `REPLY_ERROR` |
| 超时与重试 | 平台要求 2 秒内返回；首次超时重试一次；两次均超时则播报服务异常。**必须幂等**（本网关按 `requestId` 缓存 10 分钟） |
| 回调地址规则 | 需公网可达；生产为 HTTPS 且证书有效。配置 Webhook URL 前，平台会访问 `https://<回调域名>/aligenie/<平台生成的hash文件名>.txt` 做认证文件回源校验；文件名和内容不可修改。本网关只按原文件名在 `/aligenie/{filename}` 输出 `DATA_DIR/aligenie/` 下的文件 |
| 入站鉴权 | 官方文档中 Webhook 回调**不使用** AK/SK 签名。平台提供：① 认证文件回源校验；② 可选"Webhook 鉴权"（上传 1024 位 RSA 公钥，平台加密请求体为 `queryMetaInfo + securityQuery`）；③ 可配置固定自定义 Request Header（可作为静态共享凭据，本网关用 `WEBHOOK_SHARED_SECRET` + `WEBHOOK_SHARED_SECRET_HEADER` 可选支持） |
| 关于 `accessKeyId/accessKeySecret` | 它们是技能应用平台控制台「后端服务 → 能力权限管理」中的 **Client ID / Client Secret**，用于开发者**主动调用天猫精灵云端 OpenAPI**（请求头 `x-acs-action`、`x-acs-version`、`x-acs-date`、`x-acs-signature-nonce`、`Host`、`Authorization`，或官方 SDK），**不是入站 Webhook 的验签凭据**。本网关当前不调用天猫精灵云端 OpenAPI，因此无需配置；如后续使用，请通过环境变量注入（见 `.env.example` 末尾注释），切勿写入代码或数据库 |
| 在线测试差异 | 在线测试请求不带 `device`/`user` 数据，且测试域与线上域 `intentId` 不同。本网关按 `skillId` + `intent.name` 识别，不依赖 `intentId`，并对缺失字段容错 |

> 你提供的附件 `4fd62aadb3fc4299c4cec07ce80bdd8d.txt` 经检查只有 64 字节 Base64 随机数据（非文档正文），因此以上约束以天猫精灵开放平台公开文档为准。技能未启用 Webhook 鉴权、不带屏，因此本期实现按明文 JSON 请求处理，未启用 RSA 解密、未实现屏显 `actions/TPL` 指令。

---

## 3. 架构与目录

```
天猫精灵平台 ──POST /skill/webhook──▶ FastAPI 网关（单容器）
                                        │ 1. 解析 2.0 请求 / 可选共享头校验
                                        │ 2. requestId 幂等缓存
                                        │ 3. skillId 路由 → Provider（解密密钥）
                                        │ 4. 组装 system + 上下文 + user
                                        │ 5. OpenAI 兼容 /chat/completions（≤1.5s）
                                        │ 6. 清洗/截断 → returnValue；异常→降级话术
                                        ▼
                              SQLite（或 Orkestr Postgres）＋ AES-GCM 密文密钥
管理后台 /admin ──/admin/api/*──▶ 同上服务（Cookie 会话 + CSRF 头）
```

```
tmall-llm-gateway/
├── app/
│   ├── main.py            # FastAPI 入口、生命周期、安全头、认证文件路由
│   ├── config.py          # 环境变量加载与强校验（fail-fast）
│   ├── db.py              # SQLAlchemy 引擎、全局设置、过期清理
│   ├── models.py          # providers / skill_routes / settings / call_logs / session_messages
│   ├── security.py        # AES-256-GCM、会话签名、日志脱敏
│   ├── llm.py             # OpenAI 兼容客户端、回复清洗与截断
│   ├── gateway.py         # Webhook 解析、幂等、路由、降级、日志
│   ├── admin_api.py       # 登录、模型 API、设置、路由、日志、统计
│   └── static/admin/      # 管理后台单页（index.html / style.css / app.js）
├── tests/smoke_test.py    # 端到端冒烟测试（本地 Mock 模型，58 项断言）
├── docs/screenshots/      # 界面截图
├── aligenie/              # 放置天猫精灵技能认证文件 <hash>.txt（随 Docker 镜像进入 DATA_DIR/aligenie）
├── Dockerfile
├── requirements.txt
├── .env.example
└── .gitignore
```

数据表：

| 表 | 说明 |
| --- | --- |
| `providers` | 名称、Base URL、模型、`api_key_enc`（AES-256-GCM 密文）、`api_key_last4`、`temperature/top_p/max_tokens/timeout_ms`、启用状态、备注 |
| `skill_routes` | `skill_id` 唯一 → `provider_id`、启用状态 |
| `settings` | `default_provider_id`、`system_prompt`、`reply_max_chars`、`context_max_turns`、`fallback_reply` |
| `call_logs` | 调用元数据、Token、错误码、摘要；默认保留 3 天 |
| `session_messages` | 多轮上下文临时消息（按 `sessionId`，随会话滑动保留最近 N 轮） |

---

## 4. 本地运行

要求 Python 3.11+（开发环境验证于 Python 3.13）。

```bash
cd tmall-llm-gateway
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 1) 生成密钥（不要把真实值提交到版本库）
python -c "import secrets,base64;print('SESSION_SECRET=' + secrets.token_urlsafe(48));print('APP_ENCRYPTION_KEY=' + base64.b64encode(secrets.token_bytes(32)).decode())"

# 2) 复制 .env.example 为 .env 并填入 ADMIN_USERNAME / ADMIN_PASSWORD / SESSION_SECRET / APP_ENCRYPTION_KEY
#    （.env 已被 .gitignore 忽略；应用只在本地启动时读取 .env，环境变量优先）

# 3) 启动
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

打开 `http://127.0.0.1:8000/admin` 登录管理后台；健康检查 `GET /healthz`。

运行端到端测试（不访问外网，启动本地 Mock 大模型）：

```bash
.venv/Scripts/python tests/smoke_test.py     # Windows
.venv/bin/python tests/smoke_test.py         # Linux/macOS
```

---

## 5. 环境变量

所有敏感值通过部署平台（Orkestr 环境变量面板）或本地 `.env` 注入，**不要写入代码、前端或版本库**。

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `ADMIN_USERNAME` | 是 | — | 管理后台账号 |
| `ADMIN_PASSWORD` | 是 | — | 管理后台密码（≥10 位；建议 16 位以上随机串） |
| `SESSION_SECRET` | 是 | — | 管理会话 HMAC 签名密钥（≥32 字节） |
| `APP_ENCRYPTION_KEY` | 是 | — | 模型密钥落库加密主密钥：base64 编码的 32 字节随机数（AES-256-GCM）。**部署后不要更改**，否则已存密钥无法解密 |
| `DATA_DIR` | 否 | `./data` | SQLite 文件与 `aligenie/` 认证文件目录 |
| `DATABASE_URL` | 否 | — | Postgres 连接串（Orkestr 添加 Postgres 插件后自动注入）；未设置则使用 `DATA_DIR/gateway.db`（SQLite） |
| `LLM_TIMEOUT_MS` | 否 | `1500` | 单次模型调用默认超时（200–1850） |
| `HARD_DEADLINE_MS` | 否 | `1900` | 网关整体硬截止（500–2000），超时直接返回降级话术 |
| `CALL_LOG_RETENTION_DAYS` | 否 | `3` | 调用日志保留天数（1–30） |
| `CONTEXT_TTL_MINUTES` | 否 | `60` | 多轮上下文消息保留时长 |
| `LOG_QUERY_TEXT` | 否 | `true` | 是否在日志中保存用户语句/回复摘要；设为 `false` 则完全不保留文本 |
| `WEBHOOK_SHARED_SECRET` | 否 | 空 | 若设置，则 `/skill/webhook` 要求请求头 `WEBHOOK_SHARED_SECRET_HEADER` 等于该值（需在天猫精灵 Webhook 配置中同步添加同名请求头） |
| `WEBHOOK_SHARED_SECRET_HEADER` | 否 | `X-Webhook-Token` | 共享密钥请求头名 |
| `COOKIE_SECURE` | 否 | `auto` | 会话 Cookie 的 Secure 属性：`auto`/`true`/`false` |
| `SESSION_TTL_HOURS` | 否 | `12` | 后台登录有效时长（1–72） |
| `FALLBACK_REPLY` | 否 | 内置话术 | 环境级兜底话术（后台"降级话术"设置优先） |

`.env.example` 末尾还预留了 `ALIGENIE_ACCESS_KEY_ID` / `ALIGENIE_ACCESS_KEY_SECRET` 注释说明，仅用于后续调用天猫精灵云端 OpenAPI，本网关当前不读取、不落库。

---

## 6. 管理后台使用说明

1. **模型 API**：点击"新增模型 API"。以 Agnes AI 为例：
   - 名称：`Agnes AI`
   - 接口地址：`https://apihub.agnes-ai.com/v1`（网关请求 `https://apihub.agnes-ai.com/v1/chat/completions`）
   - 模型名称：Agnes 控制台开通的对话模型 ID（`agnes-image-2.x` / `agnes-video-v2.0` 是图像/视频模型，不是对话模型；请填写实际用于文本对话的模型名）
   - API 密钥：仅提交一次，保存后页面只显示 `••••••••` + 末 4 位
   - 可选参数：`temperature`、`top_p`、`max_tokens`、超时（留空使用默认 1500 ms）；其中 `top_p` 留空时请求会自动补 `1.0`（兼容把 `top_p` 当必填的网关，如部分 DeepSeek 接入）
   - 列表行内「测试」会发送一条极短对话（后台诊断用 12 秒超时，不影响 Webhook 的 2 秒约束），返回连通结果与耗时
2. **路由与提示词**：
   - 默认模型 API：未命中技能路由时使用；未设置/停用则返回降级话术
   - 系统提示词：全局一份，所有技能共用；默认要求 ≤80 字纯文本口语化回答
   - 回复字数上限：20–100（默认 90）；多轮上下文轮数：1–10（默认 4）
   - 降级话术：建议 30 字以内；所有降级场景仍返回 `returnCode="0"` / `executeCode="SUCCESS"`
   - 技能级路由：填入天猫精灵技能 ID（从日志"技能 · 意图"列或平台 URL 中获取）并选择模型；优先级高于默认模型
3. **调用日志**：按全部/成功/降级/异常筛选，保留最近 3 天；记录摘要已脱敏，不含 API 密钥、Authorization 头或原始 `userOpenId`。

---

## 7. 接入天猫精灵（iap.aligenie.com）

1. 在技能应用平台创建/进入自定义技能（语音技能），配置意图与语料（可配置默认意图）。
2. **后端服务 → 服务部署**：选择"自建 Web Service"。
3. **下载认证文件**（每个技能一个 `<hash>.txt`，勿改文件名与内容），放到服务器的 `DATA_DIR/aligenie/` 目录。例如 Orkestr 上若 `DATA_DIR=/app/data`，则放到 `/app/data/aligenie/<hash>.txt`；验证 `https://<你的域名>/aligenie/<hash>.txt` 能返回文件内容。
4. 将回调 URL 配置为 `https://<你的域名>/skill/webhook`（覆盖所有意图时绑定同一地址即可；本网关不依赖 `intentId` 区分意图）。在 Hermes/意图层面需要单独绑定服务时，每个意图都填同一 URL。
5. 未启用"Webhook 鉴权"（RSA）时无需额外配置。若后续开启该功能，需要在网关侧扩展 RSA 私钥解密；若在平台为 Webhook 配置了固定自定义请求头（K:V），可把该值同步到 `WEBHOOK_SHARED_SECRET` 启用网关侧静态头校验。
6. 平台**不会**用 `accessKeyId/accessKeySecret` 对回调验签：AK/SK 仅用于你调用平台云端 OpenAPI，本网关无需配置。
7. 在线测试/真机调试：在线测试不带 `device`/`user` 数据，网关已容错；可在后台"调用日志"看到对应的 `requestId`、`skillId`、命中模型与耗时。

---

## 8. 部署到 Orkestr（console.orkestr.eu）

Orkestr 是欧盟托管的容器平台：连接 Git 仓库后自动识别框架并构建镜像，提供 `*.orkestr.run` HTTPS 域名，支持环境变量加密存储、Postgres/Redis 插件与自定义域名。免费档（Starter）参考配额：1 个项目、1 个环境、0.25 vCPU、512 MB 内存、1 GB 磁盘、1 个数据库插件（Postgres 或 Redis）。本项目为 FastAPI 单容器，内存占用约 100–150 MB，适配该规格。

部署步骤：

1. 将本项目推送到 GitHub/GitLab/Bitbucket/Codeberg 仓库（`.env`、`data/`、`.venv/` 已被忽略，不会被提交）。仓库中已包含 `Dockerfile`。
2. 登录 `https://console.orkestr.eu/dashboard` → Settings 连接 Git 提供商 → **New Project** 选择该仓库与分支。平台识别为 FastAPI；若询问端口，保持自动检测（Dockerfile 通过 `${PORT:-8000}` 监听平台注入的端口）。
3. 在该环境的 **Environment Variables** 中添加：
   - `ADMIN_USERNAME`、`ADMIN_PASSWORD`、`SESSION_SECRET`、`APP_ENCRYPTION_KEY`（后两项用第 4 节命令生成）
   - 可选：`LLM_TIMEOUT_MS=1500`、`HARD_DEADLINE_MS=1900`、`CALL_LOG_RETENTION_DAYS=3`
4. **数据库建议**：在项目中添加免费 **Postgres** 插件，平台注入的 `DATABASE_URL` 会被自动使用（代码自动把 `postgres://` / `postgresql://` 转为 `postgresql+psycopg://`）。不添加插件时回退 SQLite（文件位于容器内 `DATA_DIR`，**重新部署/重建容器可能丢失配置、日志与会话**，仅建议试用）。
5. 点击 **Deploy**，等待构建完成，访问 `https://<slug>.orkestr.run/healthz` 应返回 `{"status":"ok",...}`；访问 `/admin` 登录后台。
6. 将 `https://<slug>.orkestr.run/skill/webhook` 填入天猫精灵技能的自建 Web Service URL。
7. **认证文件持久化**：把从平台下载的 `<hash>.txt` 放入**仓库根目录 `aligenie/`**（该目录不包含在 `.gitignore` 中；认证文件是平台公开的校验内容，不是密钥，可随仓库提交）。`Dockerfile` 已包含 `COPY aligenie /app/data/aligenie`，重新部署后仍可通过 `https://<slug>.orkestr.run/aligenie/<hash>.txt` 访问；或直接通过环境变量 `DATA_DIR` 挂载持久卷。**部署后请先手动验证该 URL 返回的正是认证文件内容**，否则平台无法保存 Webhook 配置。本地非 Docker 运行时，把文件放到 `DATA_DIR/aligenie/`（默认 `./data/aligenie/`）。

> ⚠️ 两个需要在真实上线时重点验证的风险（由平台约束与 Orkestr 托管位置决定）：
> 1. **网络时延**：Orkestr 运行在德国 Falkenstein（EU），天猫精灵平台与模型服务位于中国/境外。平台 2 秒总预算内要完成"跨境回调 → 网关 → 模型 API → 返回"，实际可用时间可能比 1.5 秒更紧。建议上线前用真实设备观察日志耗时；必要时下调 `LLM_TIMEOUT_MS`（如 1200 ms）或选择更快的小模型，优先保证返回降级话术而不是超时"服务异常"。你也可以将同一镜像部署到境内/离模型更近的主机（支持 Docker 即可）。
> 2. **免费档资源与回收策略**：0.25 vCPU / 512 MB 下并发较高时单请求耗时可能上升；如平台对长期无访问的容器做休眠/回收，冷启动首包可能超过 2 秒。若出现超时率上升，升级套餐或保活。

本地使用 Docker 验证（可选）：

```bash
docker build -t tmall-llm-gateway .
docker run --rm -p 8000:8000 \
  -e ADMIN_USERNAME=admin -e ADMIN_PASSWORD='换成强口令' \
  -e SESSION_SECRET='...' -e APP_ENCRYPTION_KEY='...' \
  -e DATA_DIR=/app/data -v "$(pwd)/data:/app/data" \
  tmall-llm-gateway
```

---

## 9. 安全设计说明

| 风险 | 措施 |
| --- | --- |
| 模型 API 密钥泄露 | 仅通过后台写入，写入即用 AES-256-GCM（主密钥来自 `APP_ENCRYPTION_KEY` 环境变量）加密入库；列表/详情接口只返回 `••••••••` + 末 4 位；编辑时留空不覆盖；日志与错误信息经正则脱敏（Bearer、`sk-`、`api_key=` 及已知密钥原值） |
| 管理后台未授权访问 | 登录密码仅来自环境变量，常量时间比较；HttpOnly + SameSite=Lax 的 HMAC 签名 Cookie；写接口强制 `X-Requested-With: fetch` 防 CSRF；按 IP 登录失败限流（5 分钟 8 次）；CSP 禁止内联脚本与外部资源；不暴露 Swagger/OpenAPI 文档 |
| 伪造 Webhook 回调 | 平台未启用 RSA 鉴权时，依赖公网 HTTPS + 认证文件校验 + 可选静态共享请求头；接口无状态、不返回敏感信息；错误信息不外泄内部细节 |
| 密钥进入代码/前端 | 仓库只有 `.env.example` 占位符；前端不含任何密钥输入回显；`.gitignore` 排除 `.env`、`data/` |
| 隐私 | `userOpenId` 不落日志，传给模型时做 SHA-256 假名；`LOG_QUERY_TEXT=false` 可完全关闭文本摘要；上下文消息按 TTL 清理 |
| 资源滥用 | Webhook 请求体上限 64 KB；幂等缓存上限 2048 条；回复硬截断；日志保留 3 天；模型调用硬超时 |

---

## 10. 已知限制与后续扩展

- 仅实现语音意图请求（`IntentRequest`）与协议 2.0；带屏技能的自定义事件 `TPL.UserEvent`、屏显模板 `actions/gwCommands` 未实现（当前技能不带屏）。
- 平台"Webhook 鉴权"（RSA 1024 加密请求体）未实现解密分支；如后台开启该能力需扩展。`accessKeyId/accessKeySecret` 出站签名调用未实现（当前无云端 OpenAPI 调用需求）。
- 幂等缓存为进程内内存 + 单 worker 设计（Dockerfile 固定 `--workers 1`）；水平扩容多实例时需改为数据库/Redis 共享幂等。SQLite 模式下仅适合单实例。
- 上下文为按 `sessionId` 的纯文本消息记忆（不含槽位结构化状态），默认保留最近 4 轮、60 分钟 TTL；如平台 `sessionId` 变化或用户开始新会话则自动重新开始。
- "模型直答成功率" = `success / 近 24 小时总调用`，降级、异常、空输入（nodata）均计入分母；Token 用量仅统计模型接口 `usage` 字段，降级/异常调用不计 Token。
- 调用日志默认保留 3 天（按需求"尽量保留近 3 日"实现为 `CALL_LOG_RETENTION_DAYS=3` 定时清理）；Orkestr 免费档若使用 SQLite 且容器重建，日志与配置会丢失，生产请使用 Postgres 插件。
- 图片/视频类 Agnes 模型（`agnes-image-2.x`、`agnes-video-v2.0`）不适用于本网关的文本对话链路；如需"语音生成图片"，需要另行设计带屏展示或多轮协议扩展（当前技能不带屏，TTS 也无法播报图片）。

---

## 11. 默认参数一览

| 项 | 默认值 |
| --- | --- |
| 模型请求超时 | 1500 ms（Provider 可覆盖 200–1800 ms；受硬截止约束） |
| 网关硬截止 | 1900 ms |
| 幂等缓存 | 同一 `requestId` 10 分钟（最多 2048 条） |
| 回复字数上限 | 90 字（可设 20–100） |
| 多轮上下文 | 4 轮（可设 1–10）；消息保留约 120 分钟 |
| 调用日志保留 | 3 天 |
| 降级话术 | 抱歉，我刚刚没想好怎么回答，请稍后再问我一次。 |
| 默认系统提示词 | 你是天猫精灵的语音助手……控制在 80 个字以内；不使用 Markdown/列表/表情符号 |
| 默认模型参数 | `temperature`、`max_tokens` 留空则不传；`top_p` 留空时为请求补协议默认值 `1.0`（避免上游返回 `top_p is invalid or missing`） |
