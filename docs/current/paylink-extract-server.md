# 外部提链服务器（Paylink Extraction Server）

16 种目录支付方式中，14 种（`paypal`、`pix`、`ideal`、`kakao` 等）经
`sms_tool/pay_link/extract_server.py` 调用**外部提链服务器**取链接（也可由 Seashore
适配器按配置接管）；`upi` 自 2026-12-23 起走进程内 `native_upi` 适配器
（`sms_tool/upi_link`，不依赖外部提链服务器）；`team_trial`（GPT Team 5 席位试用）
走原生 `team_trial_direct` 适配器。本文是 `extract_server` 适配器的契约归属：
服务从哪来、HTTP 长什么样、失败怎么读。

（`docs/audits/scans/scan-2026-10-01-protocol-registration-payment-link.md` 记录过
当时「不移植远程 CDK 提链、保持本地自持」的决定；本地提取器退役后该记录只作历史
快照，以本文为准。）

## 1. 仓库只包含客户端：API Base 与 CDK 从哪来

- 本仓库**不含提链服务端实现**，也不附带任何可用的 `api_base` 或 `cdk`。
- `api_base` 必须指向一个实现第 2 节 HTTP 契约的服务；`cdk` 是该服务发给你的凭据。
- 文档、示例配置与界面里出现的 `https://paylink.example.test` 之类地址**都是占位
  示例**，仓库没有官方推荐的服务商、购买入口或联系方式。
- 因此只有两条路：自己按第 2 节部署一个兼容服务，或自行寻找能提供该契约的第三方
  并按其约定购买 CDK。费用、配额、并发上限、售后都由对方决定，本仓库不代收、不结算、
  也不对任何第三方作担保。
- 两者缺一的表现：默认 `mode=only` 且 **fail-closed** —— 缺 `api_base` 或 `cdk`
  返回 `extract_server_not_configured`（HTTP 501 语义）；显式 `mode=off` 时经
  `registry.py` 返回 `extract_server_disabled`。这两条都是配置没到位，不是账号或
  网络故障，见 [faq.md](faq.md) 第 9 条。

### 公开信息核实（2026-12）

- 本仓库和参考项目 `myfanhua/turb-gpt-free-register` 都**没有**公开推荐的服务商、
  购买链接或价格表：两者都以空白默认值发布 `EXTRACT_LINK_API_BASE` / `EXTRACT_LINK_CDK`。
- 参考项目自带的服务是**非公开的**，它唯一对外渠道是 README 里的 TG 交流群。它的配置页把 CDK
  标注为「创建提链任务和监听任务事件使用；成功提链扣 1 次」——那是它自家服务的计费口径，
  不是本仓库对任何第三方的承诺。
- 网上能搜到的其他「提链 / PayPal 链接生成」第三方 API（例如 Nerver 的
  `/api/v1/paypal`）路径与请求体均与本契约不同，**不能直接填进 `api_base`**；要用只能包一层
  适配，或按第 2 节自建。
- 本仓库不背书、不代收、不提供上述任何第三方服务；上面的核实只为了避免把占位域名当可用服务。
- **Seashore**（<https://seashore.lol/publisher>）是已写入本仓库的独立适配器：它是 UPI 扫码任务
  撮合平台，登录/提交/任务均走自己的 `/api/publisher/*` 接口，**不是** `/api/v1/extract`，不能
  填 `api_base`。契约、配置与限制见第 6 节。
  注意：Seashore 分支写在 `extract_server_runner` 里，因此只对路由到 `extract_server` 的方法生效；
  `upi` 现在走 `native_upi`（进程内），不再自动经过 Seashore，除非在目录/适配器层显式改路由。

## 2. HTTP 契约（自建服务需要实现的部分）

### 2.1 提链：`POST {api_base}{endpoint}`

`endpoint` 默认 `/api/v1/extract`（`config.example.json` 与桌面端字面量同值，由
`tests/governance/test_extract_server_facts.py` 钉住，改默认值要同时改三处）。

请求头（两个鉴权头都带，服务端认任一即可）：

```text
Authorization: Bearer <cdk>
X-CDK-Token: <cdk>
Content-Type: application/json
Accept: application/json
```

请求体（JSON）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `cdk` | 是 | 与前两个鉴权头同值 |
| `type` | 是 | 链接类型，取 `extract_link_type` / 支付方式名 / `default_type` |
| `payment_method` | 是 | 归一化后的目录支付方式名，如 `paypal`、`pix` |
| `access_token` | 是 | 目标账号的 ChatGPT Access Token（JWT） |
| `workers` | 是 | 并发额度提示，默认 3，来自 `EXTRACT_LINK_WORKERS` |
| `proxy` | 否 | 仅 `pass_proxy=true` 且本次有代理时出现；服务端应经它出网 |
| `country` | 否 | `target_country` |
| `billing_country` | 否 | `checkout_country` |
| `currency` | 否 | 计价币种 |
| `plan_type` | 否 | 套餐类型 |
| `blik_code` | 否 | BLIK 6 位码（缺失时客户端先报 `blik_code_required`） |
| `paypal_generation_type` | 否 | PayPal 链路生成方式 |
| `operation_id` | 否 | 幂等/账目关联 ID |
| `email` / `account_id` | 否 | 来自 `auth_context`，仅在有值时出现 |

响应（任意 2xx + JSON 对象）。字段可以平铺，也可以放在 `data` 或 `result` 之下
（嵌套键只补顶层缺失的键）：

| 负责 | 可接受键 |
| --- | --- |
| 成功判定 | `ok` 或 `success`（缺省时按是否取到链接/二维码判定） |
| 链接 | `url` / `pay_url` / `payment_url` / `checkout_url` / `long_url` / `approve_url` / `provider_redirect_url` / `link` / `upi_uri` |
| 二维码 | `qr_data` / `pix_qr_code` / `qr_code` / `qr_url` 或 `qr_path` |
| 链接列表 | `extracted_links` / `links`，元素为字符串或含上述键的对象 |
| 回传字段 | `status`、`link_type`、`currency`、`amount`、`cs_id`、`order_id`、`task_id`、`target_country`、`message` |
| 失败响应 | `ok=false`，或既无链接也无二维码；`error` / `detail` / `message` 说明原因，`error_code` / `code` 为机器码，可选 `retryable` |

客户端不做任何链接改写：`url` 原样进结果；`message` 以及所有被回显的字符串里的
`cdk`/`access_token` 会被替换成 `[REDACTED]`。

### 2.2 CDK 配额（可选契约）：`GET {api_base}/api/cdk?code=<cdk>`

同样的两个鉴权头，无请求体。2xx 返回任意 JSON 对象，客户端原样放进结果的 `quota` 键。

这是**诊断接口，不是提链流程的前置条件**：不实现它的服务会返回 404，客户端报
`extract_server_http_error` 而不做任何回退。用于批量开跑前确认 CDK 有效、额度够用：

- 桌面端：**支付链接提取**窗口的「查询 CDK 额度」按钮（读已保存的服务器地址与 CDK，结果写到窗口状态栏）。
- CLI：

```bash
python -m sms_tool --extract-server-quota
```

## 3. 失败怎么读（`error_code` / `error_stage` / `retryable`）

| 阶段 | `error_code` | 触发 |
| --- | --- | --- |
| `extract_server_config` | `extract_server_not_configured` | 缺 `api_base` 或 `cdk` |
| `extract_server_config` | `extract_server_disabled` | `mode=off`（由 `registry.py` 报出） |
| `extract_server_config` | `extract_server_invalid_url` | `api_base` 不是 http/https URL |
| `extract_server_config` | `extract_server_method_not_allowed` | 该方式不在 `methods` 白名单内 |
| `extract_server_validation` | `missing_access_token` | AT 为空 |
| `extract_server_auth` | `extract_server_auth_failed` | 服务端 401/403（CDK 无效） |
| `extract_server_request` | `extract_server_timeout` | 单请求超时（默认 60s），可重试 |
| `extract_server_request` | `extract_server_transport_error` | 连接/传输失败，可重试 |
| `extract_server_request` | `extract_server_rate_limited` | 服务端 429，可重试 |
| `extract_server_request` | `extract_server_unavailable` | 服务端 5xx，可重试 |
| `extract_server_request` | `extract_server_http_error` | 其余非 2xx（含配额查询 404） |
| `extract_server_response` | `extract_server_invalid_response` | 空响应或非 JSON，可重试 |
| `extract_server_response` | `extract_server_rejected` | 服务端明确拒绝（或它自报的 `error_code`） |

## 4. 模式、优先级与 CDK 计费

- `mode`：`only`（默认，严格走服务器，失败不兜底）、`off`（完全不调用，报
  `extract_server_disabled`）、`prefer`（当前与 `only` 等价 —— 本地提取器已退役，
  `EXTRACT_SERVER_FALLBACK_CODES` 只是保留的词汇表，没有本地适配器可回退）。
- 配置优先级（高 → 低）：单次调用参数 → 环境变量 `EXTRACT_LINK_*` →
  配置块 `protocol_payments.extract_link_server`。可用环境变量：`EXTRACT_LINK_API_BASE`、
  `EXTRACT_LINK_CDK`、`EXTRACT_LINK_MODE`、`EXTRACT_LINK_ENDPOINT`、`EXTRACT_LINK_TYPE`、
  `EXTRACT_LINK_WORKERS`、`EXTRACT_LINK_TIMEOUT`、`EXTRACT_LINK_PASS_PROXY`、
  `EXTRACT_LINK_VERIFY_TLS`。
- **CDK 的计费方式、配额与适用方法由服务端决定**，本仓库不定义也不假设：客户端只会
  限制 `workers`（默认 3）与单请求超时（默认 60s），并提供 `--extract-server-quota`
  读取剩余额度（若服务端实现了 2.2）。
- CDK 是凭据：只走请求头，不进日志、文档、issue 或提交；桌面端以密文输入框保存。

## 5. 归属与门禁

| 事实 | 归属 |
| --- | --- |
| HTTP 契约、错误码、默认值 | `sms_tool/pay_link/extract_server.py` |
| 方式白名单与 `off` 门 | `sms_tool/pay_link/registry.py` |
| CLI 入口（`--extract-server-quota`） | `sms_tool/commands/payment.py`、`sms_tool/cli_parsers/payment.py` |
| 配置示例与桌面设置项 | `config.example.json`、`SmsWorkbench/Services/SettingsCatalog.cs` |
| 桌面端入口（「查询 CDK 额度」按钮） | `SmsWorkbench/ViewModels/PaymentBatchViewModel.cs`、`SmsWorkbench/Services/PaymentBatchReportParser.cs` |
| 端点/超时/并发在 Python 与桌面端不漂 | `tests/governance/test_extract_server_facts.py` |

## 6. Seashore 一条龙（独立适配器，非 `/api/v1/extract` 契约）

Seashore（<https://seashore.lol/publisher>）是 UPI 扫码任务撮合平台：用 CDK 登录发布者
中心，提交 Access Token，平台自己提链并派单给工作者扇 UPI 码。它**不能**当本仓库的
`extract_link_server.api_base`，而是独立适配器 `sms_tool/pay_link/seashore.py`。

### 6.1 接口（来自站点公开的前端 bundle，未用真实 CDK 验证）

API 基址默认 `https://seashore.lol`，路径前缀 `/api`：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/publisher/cdk/session` | 登录：`{code: <cdk>, turnstile_token}` → `{token, kind, remaining_uses, uses_total, uses_held, uses_consumed, ...}` |
| GET | `/api/publisher/me` | 余额与提交状态（`Authorization: Bearer <token>`） |
| POST | `/api/publisher/onestop/submit` | 一条龙提交：`{tokens: [<AT>]}` → `{accepted, items:[{index,accepted,reason_code,reason}]}` |
| GET | `/api/publisher/onestop/tasks` | 任务列表：`{tasks:[{id,email,status,chain_ok,pay_link,failed_reason,...}]}` |

任务状态：`waiting_chain`、`buying`、`paying`、`verifying`、`pay_ok`、`chain_failed_1`、
`chain_failed_2`、`pay_failed`、`cancelled`。适配器在 `chain_ok` 且返回 `pay_link`
时把它当作提链结果（`status=link_ready`）；`pay_ok` 为 `completed`；其余终态报
`seashore_<status>`。

**登录受 Cloudflare Turnstile 保护**（站点 runtime 带 `turnstileSiteKey`）。无人
自动化很可能直接被拦：需把已解出的 token 填入 `SEASHORE_TURNSTILE_TOKEN` 或配置的
`turnstile_token`；缺失且服务端要求时，适配器报 `seashore_turnstile_required`。

### 6.2 配置与开关

配置块 `protocol_payments.seashore_server`（示例见 `config.example.json`）：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `false` | 开启后，`methods` 里的方式不再走 `extract_link_server`，或由 Seashore 接管 |
| `api_base` | `https://seashore.lol` | 站点基址 |
| `cdk` | 空 | 必需；`PBK-XXXX-…`（发布者/一条龙）或 `TEAM-XXXX-…`（TEAM 自动开通，见 6.3）形式（桌面设置页以密文输入） |
| `turnstile_token` | 空 | 可选的已解 Turnstile token |
| `methods` | `["upi"]` | 适用方式；空列表 = 所有方式 |
| `timeout_seconds` | `30` | 单次 HTTP 超时（最小 5） |
| `wait_seconds` | `180` | 提交后等 `pay_link` 的轮询预算；0 = 只提交不等待 |
| `poll_interval_seconds` | `5` | 轮询间隔 |

环境变量：`SEASHORE_API_BASE`、`SEASHORE_CDK`、`SEASHORE_TURNSTILE_TOKEN`、
`SEASHORE_ENABLED`、`SEASHORE_TIMEOUT`、`SEASHORE_WAIT_SECONDS`、
`SEASHORE_POLL_INTERVAL_SECONDS`（优先级：单次参数 > 环境变量 > 配置块）。

入口：

- 路由：`sms_tool/pay_link/registry.py` 的 `extract_server_runner` 先查
  `resolve_seashore_config(...).applies_to(method)`；命中时走 `extract_link_via_seashore`，
  否则继续走原 `extract_link_via_server`（默认 `enabled=false`，不影响现有行为）。
- 配额：`python -m sms_tool --seashore-quota`（桌面端在支付链接提取窗口的「查询 Seashore 额度」
  按钮，读已保存配置）。
- 桌面设置：**设置 → 网络与支付 → Seashore 一条龙**（启用/地址/CDK/超时/等待秒）。

### 6.3 TEAM CDK（`TEAM-` 前缀，官方文档接口）

除上述“发布者/一条龙”CDK（`PBK-`/`YTL-`）外，站点还发行 **TEAM CDK**
（<https://seashore.lol/team-api>）：它直接提交 AT 自动开通 ChatGPT Team，**不返回支付链接**，
认证方式也不同：

- 直接把 TEAM CDK 放进 `Authorization: Bearer TEAM-...`，**无登录会话、无 Turnstile**；
- `GET /api/publisher/me` 返回 `kind: "team"`、`uses_total`/`uses_used`/`uses_held`/`uses_consumed`、
  `remaining_uses` 和全站卡池 `card_pool {available_cards, queued_tasks, available_slots}`；
- `POST /api/publisher/team/tasks`：单条 `{access_token}` 或批量 `{access_tokens: [...]}`
  （单次最多 1000 条，按 `chatgpt_account_id` 去重，暂扣 1 次额度，只有成功才扣）；
- `GET /api/publisher/team/tasks`：任务列表（最近 200 条）+ `failure_summary` + `card_pool` + `summary`；
- `GET /api/publisher/team/tasks/{public_id}`、`POST /api/publisher/team/tasks/{public_id}/cancel`。

任务状态：`queued`/`waiting`/`waiting_card` → `running` →
`needs_reconcile`/`manual_review` → `succeeded`/`failed`/`cancelled`（失败会自动退还额度）。
失败分类：`no_promo`、`unsupported_rail`、`blocked`、`session_conflict`、`rate_limited`、
`generic_decline`、`card_pool_exhausted`、`account_card_limit`、`card_invalid`、`at_invalid`、
`captcha_failed`、`network_error`。

适配器入口（`seashore_login` 对 TEAM CDK 短路返回 `token = cdk`，后续用 `Bearer cdk` 调用）：

- `query_seashore_quota()` / `--seashore-quota`：TEAM CDK 也可用（额度含 `card_pool`）。
- `submit_seashore_team_tasks(tokens)`、`list_seashore_team_tasks()`：TEAM 提交与任务列表。
- TEAM CDK **不会**被 `applies_to(method)` 路由到 `extract_link_via_seashore`
  （`SeashoreConfig.is_team` 为真时 `applies_to` 恒为 false）。

### 6.4 适配器错误码

`seashore_not_configured`、`seashore_invalid_url`、`seashore_auth_failed`（401/403 或
`invalid_cdk`/`cdk_disabled`/`cdk_kind_mismatch`/`invalid_kind`）、
`seashore_turnstile_required`（`turnstile_*`）、`seashore_rate_limited`（429/`rate_limited`）、
`seashore_unavailable`（5xx）、`seashore_http_error`、`seashore_timeout`、
`seashore_transport_error`（可重试）、`seashore_invalid_response`、`seashore_rejected`
（`cdk_exhausted`/`insufficient_uses`/`submissions_paused`/`outside_submit_window` 等）、
`seashore_missing_tokens`、`seashore_<任务终态>`。CDK 与会话 token 在错误文本中
统一替换为 `[REDACTED]`。

> 说明：6.1 的发布者（`PBK-`/`YTL-`）接口/字段是从站点公开的前端 bundle（2026-12）
> 读出来的，站点未发布它们的官方 API 文档；6.3 的 TEAM API 是站点官方文档（`/team-api`）。
> 2026-12 已用真实 TEAM CDK 实跑验证了 `/api/publisher/me` 与 `/api/publisher/team/tasks`
> （返回 `kind: "team"`）；发布者（submit/tasks）仍未用真实 `PBK-`/`YTL-` CDK 实跑过。
> 服务端改版后以实际为准，需同步更新 `sms_tool/pay_link/seashore.py` 与
> `tests/payment/test_seashore.py`。


## Third-party provider HTTP sessions

Both third-party provider clients (`pay_link/extract_server.py` for the CDK
extract server and `pay_link/seashore.py` for Seashore) use plain `requests`
with the system TLS store through the shared per-thread pool owner
`pay_link/provider_http.py::pooled_session`. This is intentional: those hosts
are not Cloudflare-fronted OpenAI targets, so they do not use `payment.wire` /
`curl_cffi` or the browser-fingerprint stack. Each provider keeps its own
`threading.local` slot (extract server pool 8/16, Seashore pool 4/8), so a test
patch on one provider's session never leaks into the other.
