# 2026-12-20 深度扫描：待优化 / 重构 / 升级的模块与 rust-anything 待迁移单元

- **日期**：2026-12-20（同日第二轮，深扫；第一轮是 `scan-2026-12-20-protocol-registration-payment-proxy.md`）
- **HEAD**：`84b75b86` + 工作区里同轮落地的 P1-1/P1-2/P1-3（未提交）
- **范围**：`sms_tool/`（321 模块 / 112,834 行）、5 个 Rust 域 crate（91 units / 204 exports /
  27,620 recorded cases / 35,191 行 Rust）、`native/{sentinel_vm,proxy_pool_rs}`、
  `SmsWorkbench/`（C# 28,226 行）
- **方法**：不重新跑「最小改动」清单；测的是**结构性**指标 —— 全量覆盖率（本轮实测
  `pytest tests -n 4 --cov=sms_tool`，409 s）、函数级圈复杂度（本仓自算 AST 近似 CC）、
  模块体量、跨文件 AST 归一化克隆、互指目录对、延迟导入热点、死函数（按名字全仓不可达）、
  rust-anything 台账 vs 实际单元/语料/倍率。门禁全绿（20/20）。
- **一句话**：仓库在「去环 / 去重复 / 拆壳」这一层已经干净（**0 个模块级循环、2 组小克隆、
  8 个可能死函数**），剩下的深水区集中在**测试与结构不匹配的四个大域** ——
  `browser/`（覆盖 47.9%）、`paypal/`（63.3%）、`codex/`（68.1%）、
  `registration_drivers/`（70.8%）—— 以及**支付域 4 个 CC 57–75 的巨型函数**；
  rust-anything 侧不是「还要多搬几个小函数」，而是先处理**1 个倍率倒挂单元（0.5×）、
  27 个语料 <150 例的薄单元**，再按「大输入/批处理」形状挑下一波。

---

## 0. 基线快照

| 指标 | 值 |
| --- | ---: |
| 覆盖率（`--cov=sms_tool`） | **79.52%**（39,883 / 50,152 语句；11-20 的 11K 报告是 72%，有门槛 70） |
| 全量测试 | 6746 passed / 8 skipped / 4 failed（4 个全是本地 `.venv` `curl_cffi 0.17.0` ≠ 钉住 `0.17.1` 的 `chrome154`） |
| 模块级循环 / 互指目录对 | **0** / 7（`dependency_graph`: 321 模块 / 1,071 边） |
| 函数 ≥150 行（棘轮冻结） | 23 个，最长 385 行（`phone/registration.py::run_phone_register`） |
| AST 归一化克隆组（≥8 语句） | **2**（见 §2.5） |
| 可能死函数（全仓按名 0 引用） | 8（见 §2.6） |
| 延迟导入（架构倒置压力） | 456 语句 / 355 边；最重：`cli.py` 20、`accounts/account_recovery.py` 19、`commands/payment.py` 18、`commands/accounts.py` 16、`transport/http_backend.py` 16 |
| rust-anything | 5 crates / 91 units / 204 exports / 27,620 recorded cases / **0 unsafe**；`RUST_ANYTHING_MODE=new` 下 parity 全绿 |

### 按包覆盖率（差 → 好，括号内为语句数）

| 包 | 覆盖率 | 包 | 覆盖率 |
| --- | ---: | --- | ---: |
| `sms_tool/browser` | **47.9%** (1,321) | `sms_tool/store` | 81.3% |
| `sms_tool/paypal` | **63.3%** (2,600) | `sms_tool/proxy` | 82.8% |
| `sms_tool/codex` | 68.1% (1,123) | `sms_tool/geo` | 83.7% |
| `sms_tool/importers` | 69.6% (1,296) | `sms_tool/desktop` | 84.3% |
| `sms_tool/registration_drivers` | 70.8% (2,699) | `sms_tool/payment` | 84.9% |
| `sms_tool`（7 个根模块） | 72.1% (935) | `sms_tool/mailbox` | 85.0% |
| `sms_tool/providers` | 72.1% (3,189) | `sms_tool/sentinel` | 85.2% |
| `sms_tool/commands` | 74.7% (2,124) | `sms_tool/pay_link` | 85.3% |
| `sms_tool/session` | 75.0% (544) | `sms_tool/transport` | 87.8% |
| `sms_tool/accounts` | 77.3% (4,687) | `sms_tool/registration` | 89.1% (6,083) |

**最差单文件（≥80 语句且 <60%）**：`browser/nodriver_captcha.py` 8.5% / `browser/nodriver_paypal.py`
12.2% / `paypal/extract.py` 27.3% / `phone/registration.py` 27.7% / `browser/captcha_solver.py`
28.6% / `accounts/password_set.py` 31.7% / `commands/payment_links.py` 37.5% /
`registration_drivers/browser_flow/page_state.py` 41.4% / `payment/capability_browser.py` 45.5% /
`accounts/account_email_change.py` 48.3% / `providers/mailbox_gmail.py` 49.9% /
`doctor.py` 50.7% / `codex/export.py` 53.2% / `registration_drivers/browser_session.py` 54.2% /
`paypal/reverse.py` 54.9%。

---

## 1. 深度重构候选（结构级，不是「改一行」）

| # | 目标 | 证据 | 深层改法 |
| --- | --- | --- | --- |
| **D1** | `browser/` + `registration_drivers/browser_flow/` | 覆盖 47.9% / 70.8%；`nodriver_captcha` 8.5%、`nodriver_paypal` 12.2%、`captcha_solver` 28.6%；域内最长函数 `browser/nodriver_paypal.py::_do_pay` **285 行**、`browser/captcha_solver.py::{solve_recaptcha_on_page(167), _solve_hcaptcha(161)}`；`browser_flow/page_state.py::_wait_for_registration_state` CC 44 | 浏览器自动化是全仓**最大测试空洞**。按 `paypal/dom_fields.py` 已有的做法建立「录制 DOM 片段 → 纯函数状态机」：把 page_state 判定抽成无 Browser 依赖的 reducer，用 `tests/paypal_dom_fakes.py` 式 fixture 覆盖；`captcha_solver` 两函数 stage 化到独立模块并注入「解谜器/检测器」两个接口；`_do_pay` 拆 step 表。 |
| **D2** | `paypal/` 家族 | `paypal/extract.py` **1,119 行 / 27.3% 覆盖**，`reverse.py` 964 行 / 54.9%，`protocol.py` 56.6%；`paypal/` 包 6,136 行 | `payment/wire.py` 已中性化（`plan-2026-10-08` §S0 已落），残留的是 **`extract.py` 的 `PPLinkExtractor` 单类 1,119 行** —— 按「wire（已有）/ 提取 flow / DOM 或解析」三段切，给 `PaymentCapabilityProbe` 的 `from ..paypal.extract import PPLinkExtractor`（function-local）一个支付域自己的 entry，**把支付→PayPal 的名字依赖也去掉**；同时把 27.3% 的覆盖当验收门槛。 |
| **D3** | `commands/registration.py` **1,312 行**（全仓最大文件） | 一个文件四职合一：预检（:104）、促销队列（:285–548 `AsyncPromotionQueue`）、落库（:572–1017，含 `_persist_registration_result_core` **202 行 CC 54**）、`--target-at200` 补号循环（:1118–1312） | 拆 `commands/registration_preflight.py` / `registration_persist.py` / `registration_promotion.py` / `registration_at200.py`；`_persist_registration_result_core` 参照 `registration/finalize.py` 的「stage 函数」拆成 5 个纯步骤（hydrate → audit → session file → sqlite upsert → summary），这是注入测试最容易的 seam。 |
| **D4** | 支付域 4 个巨型函数 | `payment/routing.py::PaymentRoutePlanner.plan` **CC 75 / 231 行**（全仓最高）、`payment/capability.py::payment_method_capability_probe` **CC 71 / 247 行**、`payment/batch.py::run_payment_batch` CC 57 / 216、`commands/payment.py::extract_payment_link` CC 58 / 208 | 支付泳道**从未做过**注册泳道那样的 stage 化（`plan-2026-10-03` 只做了 UPI）。把 `plan` 拆成 `resolve_pools → resolve_stage_routes → apply_country_overrides → compile_plan` 四段（`plan-2026-09-17` §11 batch10 的同一手法），`payment_method_capability_probe` 的 probe/finish 两段分离。 |
| **D5** | `providers/mailbox_remail.py::_poll_remail_otp` | **CC 72 / 185 行**（全仓 CC 第三）；`providers/` 覆盖 72.1%，`mailbox_remail.py` 67.6% | ReMail 是主力邮箱渠道，轮询循环里还揉着「分页/去重/settle/健康记账」；按 `mail_otp` 已有的纯函数边界拆 `poll_window / ingest_messages / classify_empty`，用录制的 API JSON 做离线回放（`tests/payment_replay.py` 同形）。 |
| **D6** | `proxy/bridge.py` **1,413 行**（Python 引擎 + Rust 引擎共处） | 覆盖 74.8%；`native/proxy_pool_rs` 已存在，但 `scripts/start_proxy_pool.py::_can_use_rust_engine` 对 `--health-edge-probe`（要 Python curl_cffi 回调）与 `https://` 上游**直接拒绝** ⇒ Rust 引擎永远不是全量可用的默认 | 两件事：① 补 Rust 引擎两缺口（health-edge-probe 的 edge 判定可走既有 `proxy/edge_probe.classify_edge_response` 的 Rust 单元 `proxy-edge-probe-rs`；https→proxy 的 TLS 上游在 tokio 侧用 native-tls/rustls 建连）；② 把 `bridge.py` 切成 `bridge_native.py`（launcher/payload/traffic 解析）+ 余下 Python relay。补完才能把 `engine=auto` 真正默认到 Rust 并把 Python 引擎降级为「无二进制时回退」。 |
| **D7** | `mailbox/router.py` **1,041 行**（hub） | 同时做策略注册表（:105 `_register_mailbox_strategies`）、配置读取（十余个 `_*_cfg/_*_enabled`）、代理解析、OTP 轮询编排（:828 `poll_email_otp`） | 拆 `mailbox/config.py`（全部 cfg 读）与 `mailbox/polling.py`（poll/settle/cfworker），路由表留在 router；顺带把 `providers→mailbox` 的 4 条反向边收敛（见 D8）。 |
| **D8** | 最大的互指目录对 `mailbox ↔ providers`（10 / 8 边） | `dependency_graph --detail`：`providers.mailbox_* → mailbox.{mail_otp,types,errors,quarantine}`；反向 `mailbox.router → 7 个 providers.*` | 把 `mail_otp / types / errors / quarantine` 四个「provider 也需要的共享词汇」下沉到中性叶（如 `kernel/mailbox_contract.py` 或 `mailbox/contracts/`），provider 侧改指叶子 ⇒ 去掉 `providers→mailbox` 全部 8 条边，互指对从 7 降到 6（其余 6 对：`auth_flow↔registration`(3/2)、`sms_tool↔store`(2/7)、`accounts↔registration`(2/4)、`browser↔registration_drivers`(2/2)、`phone↔registration`(2/3)、`sms_tool↔desktop`(1/3)）。 |
| **D9** | `registration/runtime.py` 的「扁平兼容视图」 | 文档自述（`registration-architecture.md:22-25`）「Flat field access is a transitional compatibility view… Full immutable stage input/output migration remains future work」；`runtime.py` 236 行 / 5 个 dataclass 组 | 按 stage 声明**显式输入/输出**（每 stage 一个 `@dataclass Inputs/Outputs`），状态对象只保留真正跨 stage 的字段；收益是整个注册链的测试可以脱开 `RegistrationEmailWorkflow`（现在多数测试都要先造工作流）。这是本仓最大的「未做架构债」，风险高，建议独立批次 + 顺序回滚点。 |
| **D10** | `store/accounts.py` 的 `raw_json` 读放大（**文档明确 deferred**） | `docs/current/performance-budgets.md:38-59`：`list_account_records` 435 行 60.3 ms，`raw_json` 占 23.2 MB；去掉它降到 45.0 ms 但**被回滚**，因为优惠状态/导入状态/支付金额/AT 探针码等 6 个字段是从 `raw_json` 派生的 | 把 6 个派生字段**物化成列**（写入时计算、存量回填、每次 probe 刷新），`desktop/read` 的暖读只读列 + 只在需要 `include_session` 时解析 `raw_json`。带 schema 迁移 + 漂移测试；做完后 `desktop/read` 的 bundle 解析从「每行一次」降到「仅详情」。（估：60→45 ms 是下限，暖读 + RSS 也会降。） |
| **D11** | `transport/http_backend.py` 的 wreq 第二传输栈 | 670 行 / 82.9% 覆盖，`select_backend` 只在 `PROTOCOL_HTTP_CLIENT_CANARY_PCT>0` 或显式配置时走 `wreq`（默认 `curl_cffi`、canary 0）⇒ 这套 670 行适配器**从未在生产流量上验证**；且 wreq 路径拿不到 `tls_fingerprint` 的扩展重排（模块自述） | 要么跑一次受控 canary（需要现成的实验台账条目 + 机制行），要么把它降级为「已记录但不承诺」并明确验收条件；停在「写了 670 行、默认不用、也不跑 A/B」是最贵的位置。 |
| **D12** | `pay_link` 的两个 provider 客户端 | 全仓**仅剩 2 组结构克隆**之一：`pay_link/extract_server.py::_pooled_http_session` 与 `pay_link/seashore.py::_http_session`；两边各建一套 `requests.Session + HTTPAdapter`（既不走共享 `payment/wire` 也不走 `transport`） | 抽一个 `pay_link/_provider_http.py`（超时、重试、脱敏、连接池），两家 provider 共用；同时把「`requests` 明文 TLS 直连第三方」在文档里写明是**有意**（提供方不是 Cloudflare 目标），避免下一个审计再把它报成缺陷。 |

---

## 2. 其它可测的结构问题（小而真实）

### 2.1 函数长度 / 复杂度

- **≥150 行（冻结 23）**：注册域 3（`auth_flow/signup.py::_prepare_signup_auth_state` 270、
  `registration/batch_runner.py::run_batch_impl` 156、`auth_flow/otp.py::_existing_login_otp` 156）、
  支付域 4（D4）、其它 16。
- **CC ≥ 40 且不在上面**：`config/schema.py::_validate_payment_config` 65、
  `desktop/read.py::_warm_desktop_read_caches` 60、`commands/one_click.py::one_click_sms` 59、
  `accounts/promotion_batch.py::refresh_promotion_statuses` 56、`mailbox/mail_otp.py::pick_latest_otp_candidate` 55、
  `accounts/account_scan.py::_persist_scan` 54、`phone/registration.py::run_phone_register` 53（385 行）、
  `registration_drivers/browser_flow/session.py::_session_payload` 53、
  `payment/protocol_codec/elements.py::project_elements_context` 50、`registration/progress.py::persist` 50。
- 说明：本仓没有复杂度棘轮（只有行长棘轮），CC 75 的 `plan` 与 CC 44 的 `_wait_for_registration_state`
  都是**允许的**；上表就是下一轮「按 CC 而不是按行长」的排序依据。

### 2.2 延迟导入热点（架构倒置的压强表）

`delayed_import_baseline.per_file` 前几名：`cli.py` 20、`accounts/account_recovery.py` 19、
`commands/payment.py` 18、`commands/accounts.py` 16、`transport/http_backend.py` 16、
`payment/qualification_batch.py` 11、`paypal/orchestrator.py` 11、`payment/qualification.py` 10。
前四者都是「命令门面」层的惰性导入（设计如此）；`http_backend` 16 个是 **wreq 可选依赖**
（`importlib` 探测），不是耦合。

### 2.3 最大的跨目录 fan-out（层内合法，但可以收）

`registration → kernel` 46 边 / `registration → transport` 32 / `payment → kernel` 24 /
`accounts → kernel` 19 / `sms_tool(root) → kernel` 16 / `registration → observability` 16 /
`registration → sms_tool(root)` 15 / `accounts → sms_tool(root)` 14。
这些是**向内**依赖（层 4/5 叶子），不必消；若要做「减少边数」，唯一有体量的是
`registration → transport`（32）中重复的 header/cookie 小工具，可按 D8 的方式下沉共享叶。

### 2.4 新增但测试薄过的模块

- `accounts/password_set.py`（744 行 / 31.7%）——12-17 新加，只有 `test_account_password_set.py` 一个文件覆盖 ~350 语句中的 111。
- `pay_link/seashore.py`（924 行 / 81.5%）比 `extract_server.py` 好，但它是**新写的**且是**唯一一个自己带 `requests.Session + HTTPAdapter` 的第三方写客户端**（D12）。
- `phone/registration.py`（385 行函数 / 27.7%）是一键接码入口，整包 `phone` 77.8%。

### 2.5 结构克隆（AST 归一化后仅 2 组）

`pay_link/extract_server.py::_pooled_http_session` ≈ `pay_link/seashore.py::_http_session`（D12）；
`paypal/reverse.py::{_step_password, _step_phone}`（10 语句，同一个文件里的兄弟步骤）。
其余「相似」都是签名不同/逻辑不同的同名不同义，不建议合并（与 `scan-2026-11-20` §3.4 结论一致）。

### 2.6 可能死函数（全仓按名 0 引用，共 8 个，需逐个核实动态 getattr 后再删）

| 文件 | 函数 |
| --- | --- |
| `sms_tool/cli.py:214` | `_registration_proxy_lane` |
| `sms_tool/accounts/account_promotion.py:705` | `_fresh_prefetched_accounts_check` |
| `sms_tool/codex/oauth.py:895` | `select_workspace_by_cookie` |
| `sms_tool/paypal/proxy.py:621 / :636` | `configured_stage_keys` / `resolve_stage_proxies` |
| `sms_tool/pay_link/base.py:71 / :79 / :84` | `safe_float` / `is_true` / `is_false` |

（`pay_link/base.py` 三个是退休提取器时代的遗留 helper；`paypal/proxy` 两个是 stage 化后没人接的 API。）

---

## 3. rust-anything：还差什么

### 3.1 现状

5 个域 crate（`sms-accounts-rs` 23 units / `sms-kernel-rs` 19 / `sms-messaging-rs` 10 /
`sms-payment-rs` 19 / `sms-registration-rs` 20），共 **91 units / 204 exports / 27,620 recorded cases**
（`cases.jsonl` 行数口径），`sms-py-common` 2,355 行共享 `pyconv/pyerr/pytext/jwt/proxy/sanitize`。
2026-12-08 的 wave 24 起把 91 个单测单元统一成 `generate_unit_bridge_crates.py` 生成的单测视图 + 19 项 gate（`91×19=1729`）。
92 个 Python 文件挂了 native 导出；本地 `.pyd` 均存在（`RUST_ANYTHING_MODE=new` parity 全绿）。

### 3.2 需要**先复核/回退**的单元（不是「再搬」）

| 单元 | 实测 | 问题 |
| --- | --- | --- |
| `browser-fingerprint-validate-rs`（`validate_browser_profile`） | **0.5×**（比纯 Python 还慢），cases 36 | 仓库自己的门槛是「<1.1× 就留在 Python」。`validate_browser_profile` 只在 `isinstance(profile, dict)` 时才进 native，返回 `list[str]` 的跨边界成本吃掉了收益。**建议回退为纯 Python**，或把它并进一次「批量校验多 profile」的批处理 API 里再测。 |
| 低倍率单元（1.2–1.7×，16 个）：`cpa-classify`(1.7)、`wham-usage`(1.5)、`env-loader`(1.7)、`proxy-edge-probe`(1.3)、`stage-proxy-key`(1.7)、`tls-fingerprint`(1.3)、`proxy-routing`(1.3)、`phone-proxy`(1.5)、`paypal-proxy-rank`(1.6)、`pp-link-helpers`(1.6)、`qualification-parse`(1.2)、`qualification-states`(1.5)、`browser-flow-decisions`(1.6)、`registration-quality`(1.7)、`sentinel-device-check`(1.3)、`sentinel-runner-parse`(1.5) | 同左 | 单个函数调用的收益极薄；它们之所以值得留，多数靠**调用频次**（每账号/每请求）。建议在下一次 wave 前复测一次 e2e 是否仍 >1.1×，并把阈值写进 `rust-acceleration.md` 的判定列。 |

### 3.3 语料太薄的单元（parity 的保证强度 = 语料强度）

`cases` < 150 的单元 **27 个**，其中 < 25 例的 **12 个**：
`mailbox-parsers-rs`(4)、`checkout-contract-parse-rs`(3)、`registration-funnel-rs`(6)、
`imap-rfc822-parse-rs`(12)、`proxy-health-rank-rs`(14)、`geo-payload-parse-rs`(18)、
`account-promotion-parse-rs`(18)、`playwright-proxy-rs`(22)、`recovery-state-classify-rs`(22)、
`cpa-classify-rs`(23)、`auth-wire-rs`(32)、`browser-fingerprint-validate-rs`(36)、`desktop-read-batch-rs`(42)。
其中风险最高的是**大 JSON 解析器**：`summarize_registration_funnel` / `combine_registration_funnels`
只有 6 例、`extract_stripe_capability_evidence` 只有 3 例 —— 这两个都是拿整段 `raw_json` 的
`raw_json=True` 快路径，输入组合维度极多。**建议**：对 `registration-funnel`、
`checkout-contract-parse`、`mailbox-parsers`、`desktop-read-batch` 用真实
`accounts.sqlite3` / `runtime` 产物各录 200+ 条（脱敏后放进 `cases.jsonl`），把「0.0% fallback」
从「91 个单元都跑通了」升级为「每个单元都有足够覆盖」。

### 3.4 下一批候选单元（尚未评估过，按「大输入 / 批处理」挑）

仓库的既定判定是「e2e 实测 >1.1× 才搬」，所以按**输入规模**而不是按「看起来像纯函数」筛：

| 候选 | 所在文件（行/CC） | 为什么值得先测 |
| --- | --- | --- |
| `openai_auth_headers`（+ `sentinel_fingerprint` 的 dict 组装） | `transport/auth_headers.py:732`（142 行，CC 29；18 个调用点） | 每次 HTTP 请求都重建整套 header；且已有一个 `auth-headers-rs` 单元可以直接扩（同一导出面，边际成本低） |
| `_extract_workspace_id` / `cookie_presence` / `_select_callback_account` | `transport/http_utils.py:151`（42 行）、`:489`；CC 29 | 每次 auth 页面/回调都做 base64+json+3 个正则或 cookie 头解析；`http-utils-rs` 单元已存在 |
| `parse_mailbox_pool_line`（单行路径） | `mailbox/parsers.py:345`（77 行 CC 26） | 批量路径已是 native（`_parse_mailbox_pool_text`），但 native 的 **events 回放**仍逐行回调 Python 版；这条单行路径是真热 |
| `_expected_amount_from_object`（货币/金额深度解析） | `payment/protocol_codec/money.py:72`（46 行 CC 26） | `money.py` 已有 `_quote_from_payload_str`，金额解析是嵌套 JSON 遍历 + Decimal 规则，属「大输入」形状 |
| `build_plan_checkout_payload` | `payment/checkout_contract.py:144`（91 行 CC 27） | 每次 checkout 一次；只有 2 个调用点 —— 先量，预计 <1.1× 就留 Python |
| `operation_proxy_candidates` | `proxy/routing.py:227`（`proxy-routing-rs` 已覆盖 7 个函数） | 每次操作解析多条 lane 池；与已搬的 `proxy_pool_for` / `proxy_affinity` 同族 |
| `store/normalize._status / _account_type / _payment_method / _refresh_token_status` | `store/normalize.py`（277/243/151/266 行） | 每次 `upsert_account` 都跑；**不是读路径**（读路径走 native `desktop-read-batch`），所以要先量再决定（若 <1.1× 不搬） |
| `registration/pulse.py::{_detect_ip_ban, run_pulse_batch}` | `pulse.py:214`（149 行 CC 44） | 每轮 batch 结束跑一次 + 每账号判定一次；且「IP ban 一致性」是逻辑最绕的判据，搬走同时能把它钉死 |
| `sentinel/surface.py::{_draw, random_probes}` | `surface.py:195-249`（268 行） | 每账号 mint 一次；`_draw` 是对候选集做确定性抽样，天然可搬 |
| `accounts/account_health_queue.py::process_account_health_jobs` | 623 行 / CC 20 | 健康队列批处理，逐 job 的字段归一化/排序 |
| `desktop/read.py::_record_payload` 的剩余逐行字段（`has_refresh`/`promotion` 拼装） | `desktop/read.py:270`（104 行 CC 42） | `desktop-read-batch-rs` 已把**解析**搬走（`_extract_desktop_row_bundle_batch` / `_sanitize_raw_json_batch`），剩下的是逐行 dict 组装；若能把「批量组装」做成一个 batch API 就有收益（否则跨边界成本抵消） |

**批处理形状才是重点**：本仓已证明的赢法（`_extract_desktop_row_bundle_batch`、
`_sanitize_raw_json_batch`、`_batch_read_session_file_states`、`convert_sessions_json(raw_json)`
`raw_json=True` + `py.detach`）都是**一次调用吃整批/整串**。下一波应该优先把
「逐行 Python 组装 → 一次批处理」这类改造，而不是继续搬单条 dict 函数。

### 3.5 三处同名导出（跨 crate / 同 crate）

| 导出名 | 单元 | Python 模块 | 说明 |
| --- | --- | --- | --- |
| `_parse_mailbox_pool_text` | `desktop-read-batch-rs`（accounts）+ `mailbox-parsers-rs`（messaging） | `desktop/read.py` vs `mailbox/parsers.py` | **同名不同契约**（一个回 row/events，一个回 `MailboxAccount` 列表）；两份实现并存，建议确认是否其中一份能 delegate 到另一份（D12 的同源问题） |
| `_playwright_proxy` | `capability-browser-parse-rs`（payment）+ `captcha-config-rs` / `playwright-proxy-rs`（registration） | `payment/capability_browser.py` / `browser/captcha_solver.py` / `registration_drivers/browser_session.py` | 3 个 crate-单元导出同名；若语义一致应共享 `sms-py-common::proxy` 的 Rust 函数（现在 `rust/unit-cases/playwright-proxy-rs.jsonl` 的 override 就是为它存在的） |
| `_jwt_claims` | `agent-identity-jwt-rs` + `codex-jwt-rs`（同在 accounts crate） | `importers/agent_identity.py` / `codex/export.py` | 同 crate 两个单元；`sms-py-common::jwt` 已在共享，确认是否可直接共用一个 Rust fn |

### 3.6 Rust 资产侧的升级点（不是新单元）

- `native/proxy_pool_rs`：补 `--health-edge-probe` 与 `https://` 上游（D6）后 `engine=auto`
  才能全量走 Rust，Python 引擎（`proxy/pool.py` 1,072 行 + `proxy/bridge.py` 的 relay 半）才有机会退役。
- `sms-py-common`：`jwt` / `proxy` / `sanitize` / `pytext` 已被 5 个 crate 共用；上面的
  同名导出（§3.5）是下一批「该共享而未共享」的候选。
- `native/sentinel_vm`：0 缺口（`_requirements_token` 已是单一权威、`sentinel_asset_guard` 钉住 SHA256）。

---

## 4. 建议的推进顺序（按投入产出）

1. **T1（低成本高确定性）**：§3.2 的 `browser-fingerprint-validate-rs` 回退（0.5×）；
   §2.6 的 8 个死函数核实删除；§3.3 给 4 个大 JSON 解析器补语料（先补
   `registration-funnel` / `checkout-contract-parse`）。
2. **T2（测试缺口→结构）**：D1（browser 域 fake-DOM + page_state reducer）、D2（`paypal/extract.py`
   拆分 + 覆盖率从 27.3% 抬到 60% 以上）。
3. **T3（大文件拆解）**：D3（`commands/registration.py`）、D7（`mailbox/router.py`）、
   D4（支付域 `plan`/probe stage 化）。
4. **T4（真升级）**：D10（`raw_json` 派生列物化，文档已留实测基线 60.3→45.0 ms）、
   D6（Rust proxy 引擎补缺 → Python 引擎退场）、D8（mailbox↔providers 收边）、D9（runtime 显式 stage 契约）、
   D11（wreq canary 决策）。
5. **T5（rust-anything 下一波）**：按 §3.4 的「大输入/批处理」清单先测 e2e 1.1× 门槛，
   只推测定达标者；优先扩现有单元（`auth-headers-rs` / `http-utils-rs` / `proxy-routing-rs`），
   不新开 crate。

---

## 5. 限制与没做

- 覆盖率是**本轮实测**（`--cov=sms_tool`，含工作区里未提交的 P1-1/P1-2/P1-3）；
  4 个失败与它们无关（本地 `.venv` 的 `curl_cffi 0.17.0` vs `requirements.txt` 钉的 `0.17.1`）。
- CC 是本仓脚本的 AST 近似值（`If/For/While/Except/With/BoolOp/IfExp/Try` 计数），
  与 radon/mccabe 口径略有差异；只用于**排序**，不做门槛。
- 死函数只查了「名字在全仓源码出现 ≤1 次」，未做真正的动态可达性分析（`getattr`/入口表），
  删前必须逐个核实。
- rust-anything 的「倍率」是 `rust-anything.json` 里的**历史记录值**（不是本轮重测）；
  §3.4 的候选是**未测**的候选，必须先跑 e2e 基准才决定搬不搬。
- 没做：`cargo test` / Rust 重编 / `dotnet test` / 联网实测。

---

## 6. 落地记录 —— T1（2026-12-20，同轮）

- **T1.1 回退 0.5× 单元 `browser-fingerprint-validate-rs`**：删掉
  `rust/sms-registration-rs/src/units/browser_fingerprint_validate/`、`lib.rs`/`units/mod.rs`
  的注册、`rust-anything.json` 单元项、`cases.jsonl` 的 36 条用例；`browser/fingerprint_pool.py`
  去掉 native 钩子（`validate_browser_profile` 恢复纯 Python），并顺带删掉该文件最后一个
  `kernel.native_loader` 导入 ⇒ `browser -> kernel` 3 → 2、`import_layer` 581 → 580。
  `tests/governance/test_wave24_rust_parity.py` 去掉该单元用例并在文档串写明退役原因；
  六份文档的统计同步：**5 crates / 90 units / 203 functions / 28,354 recorded cases / 1710 gates**。
- **T1.2 核实并删除 8 个死函数**（全仓按名 0 引用、非 `__all__`、无动态 `getattr` 入口）：
  `cli._registration_proxy_lane`、`accounts/account_promotion._fresh_prefetched_accounts_check`、
  `codex/oauth.select_workspace_by_cookie`、`paypal/proxy.{configured_stage_keys,resolve_stage_proxies}`
  （连带其唯一调用者 `_resolve_stage_proxy` 与 `_stage_proxy_is_configured` 一起删，
  `paypal_link` 退役后的遗留簇）、`pay_link/base.{safe_float,is_true,is_false}`。
- **T1.3 补 4 个大解析器语料**（`rust-anything record` 在 `RUST_ANYTHING_MODE=old` 下录制，
  纯 Python 原文为基准；`rust-anything gate` 逐单元过）：

  | 单元 | 旧 cases | 新 cases | 录制覆盖率 | gate |
  | --- | ---: | ---: | ---: | --- |
  | `registration-funnel-rs` | 6（**3 条 `summarize` 全是 TypeError —— 参数已改 keyword-only 的陈旧录制**） | **139** | 79% → 96% | pass（139/139 + held-out） |
  | `checkout-contract-parse-rs` | 3 | **95** | 63% → 64% | pass（95/95 + held-out） |
  | `mailbox-parsers-rs` | 4 | **247** | 63% | pass（247/247 + held-out） |
  | `desktop-read-batch-rs` | 42 | **344** | 23% | pass（344/344 + held-out） |

  新语料**当场抓到 2 个真实的可观测行为分歧**（都不是 0.5× 那种倍率问题，而是 port 与原函数的
  异常/容错语义不同）：
  1. `combine_registration_funnels`：Python 对非 mapping 元素（`"x"` / `{"a":"b"}` 的键）会
     `AttributeError: 'str' object has no attribute 'get'`，Rust 的 `map_get` 把该异常吞成了
     `None` 并返回全零 funnel ⇒ 已在 `registration_funnel/mod.rs` 显式 `is_mapping` 检查并抛
     `PyAttributeError`；
  2. `extract_stripe_capability_evidence`：Python 对非 dict `payload` 返回默认元组
     （`unknown_amount` + fallback 币种），Rust 却 `Err(TypeError: payload must be a JSON object)`；
     且 `fallback_currency=None` 在 Python 走 `str(x or "")` 而 Rust 签名 `&str` 拒绝 ⇒ 已在
     `checkout_contract_parse/port.rs` 改为空文档 + `Option<&str>`。
  重编 5 个域 `.pyd`（`cargo build --release --workspace`，PYO3_PYTHON + `+crt-static`）并覆盖
  `rust/*/python/*/_native.pyd`；`RUST_ANYTHING_MODE=new` 下 wave20/22/23/24 parity + stats 全绿。

- 验证：20 个 ratchet / check 全 OK；`tests/{governance,registration,accounts,payment,proxy,config,mailbox}`
  → **6450 passed / 6 skipped / 5 failed**，其中 4 个是本地 `curl_cffi 0.17.0` 的 `chrome154` 用例、
  1 个是本轮新写 `cases.jsonl` 的 CRLF（已统一为 LF 后 `test_line_ending_guard` 41 passed）。
- **未执行**：T2（D1、D2）、T3（D3、D7、D4）、T4（D10、D6、D8、D9、D11）、T5 —— 见 §4 顺序，
  本轮只完成 T1。

---

## 7. 落地记录 —— T2（D2、D1，2026-12-20 同轮）

### D2 `paypal/extract.py` 拆分 + 支付→PayPal 名字依赖收敛 + 覆盖

- **拆分**：1,119 行的单类 `PPLinkExtractor` 按阶段拆成 4 个兄弟模块（方法体逐行搬迁，
  `self` → `ext` 只做 token 级改名，`__init__`/生命周期/`_run_provider_stages`/
  `_extract_once`/`extract` 留在 `extract.py`）：
  `paypal/extract_proxy.py`（代理/会话/哨兵 8 方法）、`extract_checkout.py`（checkout 契约/
  创建/促销/taxes/billing 6 方法）、`extract_stripe.py`（stripe init/PM/confirm 3 方法）、
  `extract_approve.py`（approve/poll/`_approve_and_poll` 4 方法）。`PPLinkExtractor`
  保留**同名薄委托**，所以历史 `PPLinkExtractor.<method>` / `patch("sms_tool.paypal.extract._new_session")`
  目标不变（唯一需要动态依赖的 `_build_stage_session` 由委托显式传入本模块的 `_new_session`）。
  `extract.py` 1119 → **527 行**（新模块 4 个共 745 行）。
- **支付→PayPal 名字依赖**：`payment/capability.py` 的 PayPal 专属探针移到支付域自己的
  `payment/capability_paypal.py`；共享结果词汇（`CapabilityProbeError`、
  `capability_probe_failure`、`_redact_capability_error`、`_safe_error`）下沉到叶子
  `payment/capability_results.py`（`capability.py` 再导出，`capability._paypal_capability_probe`
  仍可从本模块调用）。`payment/capability.py` 不再直接命名 `paypal.extract`；延迟导入从
  `capability → paypal.extract` 变为 `capability_paypal → paypal.extract`（reasons 文件换键）。
- **覆盖**：新增 `tests/payment/test_paypal_extract_flow.py`（10 例，fake session + fake checkout
  POST 驱动完整 `extract()` 正常路径、`oaics_` 短路、非零 due 闸门、approve blocked、
  pm 前缀校验、promotion/taxes、poll、sentinel 降级）。单文件覆盖：`extract.py` 87%、
  `extract_stripe.py` 87%、`extract_proxy.py` 83%、`extract_checkout.py` 71%、`extract_approve.py` 64%
  （拆分前整文件 27.3%）。
- **门禁刷新**：`import_layer` 580 → **599**（拆分复制了向内层导入：`paypal→payment` 6→20、
  `paypal→transport` 4→7、`paypal→kernel` 9→10、`paypal→proxy` 3→4，pinned 测试带理由）；
  `delayed_import` 456 → 455（换键 + reason）；`broad_except` 按文件重分配（总预算 661/69 不变）；
  `layer_manifest` 增 `payment/capability_paypal: 4`；`docs/current/protocol-registration.md`
  指针对齐新位置。

### D1 browser 域 fake-DOM 测试（第一切片）

- **`page_state.py` reducer**：`_quick_auth_state` 的 DOM 快照判定抽成纯函数
  `_classify_auth_snapshot(state)`（JS 探针字符串提为 `_QUICK_AUTH_STATE_JS`），
  `_quick_auth_state` 只保留「一次 `page.evaluate` → reducer」。
- **新增 fake 测试 61 例**：
  `tests/registration/test_browser_page_state.py`（47 例：reducer 真值表全分支、`_quick_auth_state`
  异常/非映射、`_email_verification_route`、`_profile_completion_required` 全态、
  `_wait_for_registration_state` / `_wait_after_otp_submit` 的 fake page + 假时钟 + 心跳降级 + 取消传播）；
  `tests/registration/test_nodriver_captcha.py`（14 例：缺包显式报错、`uc.loop()` 委托、
  `_do_solve` 正常/CF 挑战/verify_cf 失败容错/reCAPTCHA 分支/无 cookie、
  `_try_solve_recaptcha` frame 复选框 · JS 点击 · 主页面选择器 · 全失败，
  `_extract_cookies` 元组/失败降级）。
- **覆盖变化**（本轮据此实测）：`browser/nodriver_captcha.py` 8.5% → **81%**；
  `page_state.py` 41.4% → 见 §5 的复测（本轮子集运行未能单独出数）；
  `browser/` 最小包仍是下一轮目标（`nodriver_paypal.py` 12.2%、`captcha_solver.py`
  async 段与 `captcha_solver.solve_recaptcha_on_page` 尚未覆盖 —— 属同一 D1 的后续切片）。
- 验证：`tests/{governance,registration,payment,accounts,proxy,config}`
  → **6229 passed / 6 skipped / 4 failed**（4 仍是本地 `curl_cffi 0.17.0` 的 `chrome154`）；
  20 个 ratchet / check 全 OK；`docs_consistency_scan` 通过。
- **未做（T2 剩余 / T3–T5 未启动）**：D1 的 `nodriver_paypal._do_pay` 与 `captcha_solver` async
  段 fake 测试；T3（D3/D7/D4）、T4（D10/D6/D8/D9/D11）、T5 仍未执行。

---

## 8. 落地记录 —— D1 剩余切片 + T3（D3 / D7 / D4 部分，2026-12-20 同轮）

### D1 剩余切片：browser 域 fake-driver 测试

- **`browser/nodriver_paypal.py::_do_pay`（285 行，12.2%）**：新增
  `tests/registration/test_nodriver_paypal.py`（21 例，fake browser/page + 桩
  `asyncio.sleep` + 假时钟）：缺包显式报错、`uc.loop()` 委托、`_do_pay` 正常路径 /
  chatgpt.com 带 `access_token` fragment / stripe.com 无 token / Cloudflare 挑战 +
  captcha 等待循环 / 创建账户三个文案回退 / cookie 失败吞掉 / 勾选条款 /
  SMS 闸门（`_handle_sms` 无号源返回 None、轮询取码并填表、超时 None）/ 最终 URL
  非目标域报 `unexpected final URL` / `_fill_field` 选择器·JS 回退·全失败 /
  `_click_button` 文案·submit 回退·全失败 / `_wait_for_redirect` /
  `_debug_page` 异常 / `_debug_screenshot` 异常。覆盖 **12.2% → 90%**。
- **`browser/captcha_solver.py` 的 Playwright 求解器（18% → 81%）**：新增
  `tests/payment/test_captcha_solver_playwright_fakes.py`（19 例）：fake
  `playwright.sync_api` + 真实本机 bridge 服务器（仅 127.0.0.1）驱动
  `_solve_hcaptcha` 成功/空 token/bridge 报错/超时/清理异常、`_solve_recaptcha`
  成功/错误状态/空 token/超时/缺 playwright、`solve_recaptcha_on_page` 无 iframe
  v3 取 token / iframe 勾选 / 勾选失败继续 / 图片挑战分支 / 无 iframe 无 token 抛错 +
  调试截图 / 超时 / 非法 cookie 跳过。
- 本轮 D1 子集覆盖：`nodriver_captcha.py` 81%、`nodriver_paypal.py` 90%、
  `captcha_solver.py` 81%、`page_state.py` 见 §7（47 例 fake-page）。

### D3 `commands/registration.py` 拆分（1312 → 263 行）

- 新增 `commands/registration_contract.py`（`RegistrationCommandContext`、`SAVED_SESSION_MARKER`、`logger`）、
  `commands/registration_promotion.py`（促销探测/合并/`AsyncPromotionQueue`，8 个名字）、
  `commands/registration_persist.py`（幂等持久化 + 汇总，12 个名字）、
  `commands/registration_at200.py`（AT-200 补号循环，3 个名字）；父模块保留预检 +
  re-export 全部名字（`# noqa: F401`），CLI 的 `registration_commands.X` 与
  4 个测试 patch 目标（`time`/`ensure_batch_sentinel_readiness`/`check_registered_promotions`/
  `persist_registration_result`）不变。`result_schema.json` 的 builder 模块改指
  `sms_tool.commands.registration_persist`；`tests/workbench` 的
  `test_backend_text_markers.py` / `test_registration_batch_summary_contract.py`
  源码扫描路径同步；`tests/accounts/test_batch_runner_registered_skip.py` 的 AT-200 源码断言
  改读 `registration_at200.py`。
- `_persist_registration_result_core` 仍在长度基线内（202 行，路径改到新文件）。

### D7 `mailbox/router.py` 拆分（1041 → 485 行）

- 新增 `mailbox/config.py`（配置读取 + 代理解析，30 个名字）与 `mailbox/polling.py`
  （消息抓取 + OTP 轮询，11 个名字）；父模块保留 provider 策略注册、mailbox 构造与
  re-export（`# noqa: F401`）。`polling.py` 通过 `_mb_config.X` 模块限定访问配置函数
  （patch `sms_tool.mailbox.config.*` 生效），`router.py` 的 cfworker 策略闭包同样改走
  `_mb_config._cfworker_client`。`mail_otp` 新增公开别名 `requires_openai_sender_filter`
  （私有导入棘轮保持 0）。测试补丁点同步到 `mailbox.config` / `mailbox.polling` /
  `mailbox.router` 对应归属；`bare_print_baseline` 把 3 个 print 从 router 移到 polling。
- 门禁：`import_layer` 620 边（+21，含 D3 与 D7 的拆分复制，pinned 测试带理由）；
  `delayed_import` 455 语句（新增 1 条 deferred 带 reason，其余 startup 规则自动归类）；
  `broad_except` 总量 661/69 不变（按文件重分配）。

### D4 支付域巨型函数（部分：`payment/routing.py::plan`）

- `PaymentRoutePlanner.plan`（CC 75 / 231 行）抽出 3 个同文件 helper：
  `_stage_configs`（stage_routes/pools/proxies/countries 合并）、`_stage_pool`
  （单 stage 候选池 + group 名）、`_select_stage_proxy`（选择 + 国别轮换）；
  `plan` 降到 **119 行**（退出 ≥150 行基线，冻结数 23 → 22）。行为不变，
  `tests/payment` 1266 例全过。
- **未做**（本轮预算用尽，留待下一轮）：`payment/capability.py::payment_method_capability_probe`
  （247 行）、`payment/batch.py::run_payment_batch`（216 行）、
  `commands/payment.py::extract_payment_link`（208 行）三个函数的 stage 化。

### 验证

- 测试：`tests/{governance,registration,accounts,payment,mailbox,workbench}`
  → **5745 passed / 7 skipped / 4 failed**（4 个仍是本地 `curl_cffi 0.17.0` 的
  `chrome154` 环境用例）。
- 22 个 ratchet / check 全 OK（`dependency_graph` 重新生成、`docs/architecture.md`
  数字块刷新、`docs/current/protocol-registration.md` 与 `docs/directory-map.md`
  指针同步）；`pyright_ratchet` 12 passed。

---

## 9. 落地记录 —— D4 收尾 + T4/T5 部分（2026-12-20 同轮续）

### D4 收尾：其余三个巨型函数（全部 stage 化，行为不变）

| 函数 | 行数（前→后） | 抽出的 helper |
|---|---:|---|
| `payment/capability.py::payment_method_capability_probe` | 247 → 176 | 同文件 `_resolve_probe_device_context`、`_probe_read_evidence`（oaics / stripe init + elements 分支）、`_probe_error_result` |
| `payment/batch.py::run_payment_batch` | 216 → 174 | 同文件 `_batch_emit_factory`（stage emitter 闭包）、`_batch_checkpoint_factory`（节流 checkpoint 闭包） |
| `commands/payment.py::extract_payment_link` | 208 → 110 | 同文件 `_payment_route_kwargs`、`_queue_paypal_authorization`、`_extract_payment_link_batch`（`--email-file` 批量分支） |

- 全部为**同文件内** helper 抽取：无新 import 边、无 layer 变化；
  `tests/payment` + `tests/accounts` 1915 例通过；`function_length` 冻结数 22 → 21。
- D4（routing.plan + capability probe + run_payment_batch + extract_payment_link）**全部落地**。

### T4 部分

- **D11（wreq 第二传输栈）——决策记录**：`transport/http_backend.py` 的 670 行 wreq 适配器保持
  **默认 `curl_cffi`、canary 0**（受 `tests/proxy/test_tls_fingerprint.py` 钉住）。本轮不跑
  线上 canary（无受控 A/B 资源），决定按「已记录但不承诺」处理：`docs/current/protocol-registration.md`
  §"Protocol transport backend: curl_cffi or wreq" 已写明 fail-closed 契约与实测 caveat；
  **毕业条件**（任一条满足才可讨论默认）：① 受控 canary ≥ 50 账号两臂、`protocol_http_backend`
  错误类不新增；② wreq 覆盖全部 23 个 profile（当前 17）；③ TLS 扩展重排能力在 wreq 侧有等价物。
  不再把 wreq 当"即将默认"的功能对外描述（README / FAQ 只写「可用 `PROTOCOL_HTTP_CLIENT=wreq` 切换」）。
- **D6（Rust 代理引擎两缺口）**：未做（需改 `native/proxy_pool_rs` 的 `server.rs` 加 health-edge-probe
  回调与 https 上游 TLS；需 cargo 重编 + 生效测试，留待独立一轮）。
- **D8（mailbox↔providers 互指边收敛）**：未做（把 `types`/`errors`/`mail_otp`/`quarantine`
  四个共享词汇下沉到中性叶需改约 24 个 import 点 + layer manifest + 文档，独立一轮）。
- **D9（`registration/runtime.py` 显式 stage 契约）**、**D10（`raw_json` 派生列物化）**：未做（都是独立批次）。

### T5：rust 下一波候选的 Python 侧成本实测（`timeit`，本机序列执行）

| 候选函数 | Python 单次耗时 | 判断（1.1× 门槛：单次 < ~10 µs 的 PyO3 跨边界成本吃掉收益） |
|---|---:|---|
| `registration/pulse.py::_detect_ip_ban` | 1.18 µs | 不搬（太小） |
| `payment/protocol_codec/money.py::expected_amount_minor` | 1.41 µs | 不搬 |
| `sentinel/surface.py::_draw` | 1.89 µs | 不搬 |
| `proxy/routing.py::operation_proxy_candidates` | 4.87 µs | 临界，需批量 API 才有意义 |
| `transport/http_utils.py::cookie_presence` | 5.48 µs | 临界（调用频次高，但单次仍薄） |
| `mailbox/parsers.py::parse_mailbox_pool_line`（单行路径） | 21.02 µs | **唯一明确越过门槛的候选**：下一步优先给它做批量入口（整文件已是 native，单行路径是 native events 回放的真实热路） |
| `transport/auth_headers.py::openai_auth_headers` | 49.82 µs | 越过门槛（每次请求一次），但输出 dict 跨边界成本需测得与 Rust 侧 `auth-headers-rs` 现有导出是否可复用 |

结论：§3.4 候选里**多数单次调用 < 10 µs**，按既定门槛不搬；下一波只在
`parse_mailbox_pool_line` 与 `openai_auth_headers` 两处做探针（需先跑 `rust-anything bench`
确认 e2e ≥ 1.1×）。本轮只完成测量，不新增 Rust 单元。

---

## 10. 落地记录 —— D8（mailbox 词汇下沉，2026-12-20 同轮续）

### 做了什么

把 provider 无关的邮箱共享词汇从 `sms_tool/mailbox/` 下沉到中性叶
`sms_tool/mailbox_vocab/`（layer 5），打破 `mailbox <-> providers` 目录对互指：

| 新模块 | 原位置 | 内容 |
|---|---|---|
| `mailbox_vocab/types.py` | `mailbox/types.py` | `MailboxAccount` |
| `mailbox_vocab/errors.py` | `mailbox/errors.py` | 终端错误分类（`MailboxErrorDisposition`、`mailbox_error_disposition`、`is_terminal_mailbox_error`、`MailboxEndpointUnavailableError`） |
| `mailbox_vocab/quarantine.py` | `mailbox/quarantine.py` | token-free 隔离（`quarantine_path`、`record_mailbox_auth_invalid`、`is_mailbox_quarantined` 等 10 个符号） |
| `mailbox_vocab/mail_otp.py` | `mailbox/mail_otp.py` | OTP 解析（`email_otp_candidate`、`extract_otp_from_text`、`pick_latest_otp_candidate`、`requires_openai_sender_filter` 等） |

- 旧路径 `mailbox/{types,errors,quarantine,mail_otp}.py` 保留为薄再导出 shim，
  历史 import 路径与测试里的 `from sms_tool.mailbox.errors import ...` 继续可用；
  `mail_otp` shim 的 `_`-前缀符号走 `__getattr__` 懒解析，避免成为被监视 hub
  `mail_otp` 的私有消费者（`mailbox_private_import_ratchet` 仍为 0）。
- `providers/mailbox_{cfworker,icloud_url,remail,remail_state,smailr}.py` 的
  8 条模块级 import 改指 `..mailbox_vocab.*`；`providers -> mailbox` 模块级边
  **归零**，**`mailbox <-> providers` 互指对消失**（mutual pairs 6 对）。
- `scripts/layer_manifest.json` 新增 `"mailbox_vocab": 5`；
  `scripts/import_layer_ratchet.py` 的 `SUBPACKAGES` 登记 `mailbox_vocab`；
  `scripts/directory_map_groups.json` 把 `sms_tool/mailbox_vocab/*.py` 归入
  "Mailbox facades and polling primitives"。
- 测试 patch 目标随实现迁移：`tests/mailbox/test_mailbox_quarantine.py` 与
  `tests/mailbox/test_mailbox_terminal_errors.py` 改指向 `sms_tool.mailbox_vocab.quarantine`。
- `rust/sms-messaging-rs/rust-anything.json` 与 `rust/unit-bridge/mail-otp-rs/`
  的 `mail-otp-rs` 单元路径同步到 `sms_tool/mailbox_vocab/mail_otp.py`。

### 棘轮数字变化（已写入 `test_import_layer_ratchet.py` 注释）

| 指标 | 前 | 后 |
|---|---:|---:|
| `total_module_edges` | 620 | 624（+4：4 个 shim 的 `mailbox -> mailbox_vocab` 再导出边） |
| `ordered_pairs` | 126 | 129 |
| `mutual_pairs` | 7 | **6**（`mailbox <-> providers` 消除） |
| `minority_edges` | 19 | 11 |
| `delayed_cross_dir_edges` | 316 | 317（`mail_otp` shim 的懒解析边，带 reason） |

### 验证

- `tests/mailbox` + `tests/governance`：1257 passed（修复后 0 failed）；
  `tests/accounts` + `tests/payment`：1915 passed。
- 全部 gate OK：`import_layer_ratchet`、`delayed_import_ratchet`、
  `mailbox_private_import_ratchet`、`broad_except_ratchet`（baseline 重映射到
  `mailbox_vocab` 文件，总数 661/69 不变）、`docs_consistency_scan`、
  `dependency_graph`（338 module / 1141 edges / 0 cycle / 6 mutual）、
  `module_coverage_check`、`format_guard`、`line_ending_guard`、
  `architecture_scan`、`pyright_ratchet`、`rust_crates_guard`、
  `config_schema_check`、`ipc_schema_check`、`result_schema_check`、
  `root_module_ratchet`、`unittest_style_ratchet`、`experiment_ratchet`、
  `endpoints_literal_ratchet`。
- **未做**：D6（Rust 代理引擎缺口，需 cargo 重编）、D9（`runtime.py` stage 契约）、
  D10（`raw_json` 派生列物化）；T5 的 `parse_mailbox_pool_line` /
  `openai_auth_headers` 探针未跑 `rust-anything bench`。

---

## 11. 落地记录 —— T4 收尾：D10 / D9 / D6（2026-12-20 同轮续）

### D10：`raw_json` 派生列物化（schema v3）

- 新增单源派生叶子 `sms_tool/kernel/session_derived.py`（layer 5）：把原先只在
  `desktop/read.py` 里的纯推导（promotion 展示与 staleness、AT 探针最新码与时间戳、
  支付资格展示、导入状态、PayPal 金额、team-trial 字段、identity 白名单子集）
  集中到一处，`derived_columns(session)` 输出 12 列的值。
- `store/constants.py::EXTRA_COLUMNS` 新增 12 个派生列并 `SCHEMA_VERSION` 2 → 3；
  `store/connection.py::_ensure_extra_columns` 在首次加列时从 `raw_json` 一次性回填
  `_backfill_derived_columns`。
- 写路径全量刷新：`store/accounts.upsert_account`、`migrate_account_email`，以及
  `store/markers.py` 的 5 处 marker UPDATE（quota / health / promotion /
  payment_qualification / clear_stale_promotion）都在写 `raw_json` 的同一事务里
  重算派生列。
- 读路径：`store/accounts.list_account_records(include_raw_json=False)` 投影除
  `raw_json` 之外的列；`desktop/read.read_accounts` / `read_accounts_delta` 在
  `include_session=False`（桌面列表/增量热路）时走列 + `_bundle_from_columns`，
  不再拉 23 MB blob 也不解析 `raw_json`；详情 `include_session=True` 保持原路径。
- 漂移测试 `tests/accounts/test_account_derived_columns.py`：列表读与详情读的派生
  字段逐一相等；列表读不调用 `raw_json` 解析；marker 写入后的 staleness 刷新；
  旧库加列后回填。
- `docs/current/performance-budgets.md` 的 deferred 段更新为已落地说明。

### D9：注册 stage 显式输入/输出契约

- 新增 `sms_tool/registration/stage_contracts.py`：`STAGE_FIELD_SPECS` 声明 12 个生产
  stage 的 `reads`/`writes` 字段，`STAGE_CONTRACTS` 为每个 stage 生成冻结的
  `Inputs`/`Outputs` dataclass（`make_dataclass`），`PRODUCTION_STAGE_ORDER` 与
  `STAGE_MODULES` 钉住顺序与所属模块。
- `RegistrationRuntimeState.stage_inputs(state)` / `stage_outputs(state)` 返回契约快照；
  `RegistrationStageRunner(runtime=...)` 在 `run_stage` 前后捕获并在 `last_stage_io`
  记录 `StageIO`（`handlers.py` 把共享 runtime 传进来）。
- 测试 `tests/registration/test_stage_contracts.py`（7 例）：契约字段存在性、所属模块、
  stage 模块的 runtime 属性访问被契约覆盖、快照冻结、runner 记录、workflow 接线、
  无 runtime 的旧构造兼容。
- `docs/current/registration-architecture.md` 更新（移除 “future work” 表述）。
  组存储与扁平兼容视图保留，旧调用方/静态检查不变。

### D6：Rust 代理引擎补齐两缺口

- `native/proxy_pool_rs` 引入 `native-tls` / `tokio-native-tls`：
  - `protocol.rs::UpstreamStream`（Plain / 递归 Tls 流）与 `connect_through_chain`
    对 `https://` upstream 与 hop 在 CONNECT 握手前做 TLS（等价 Python 的
    `asyncio.open_connection(..., ssl=...)`）；`tunnel_on_stream` 接受 `https` 走 HTTP CONNECT。
  - `probe_edge_through_upstream` + `classify_edge_response`（镜像
    `kernel/error_classification._CHALLENGE_MARKERS` 与判定序）实现原生
    `--health-edge-probe`；`config.rs` 新增 `health_edge_probe` /
    `health_edge_target_host` / `health_edge_target_path`，`/stats.health_probe`
    在 edge/tunnel 间切换；`health_check_loop` 走 edge 探测。
- `scripts/start_proxy_pool.py`：`_can_use_rust_engine` 只保留“二进制未构建”这一条
  回退理由；`_build_rust_config_payload` 传入 `health_edge_probe` 与来自
  `edge_probe.DEFAULT_CHAT_BASE` / `CHATGPT_LOGIN_PATH` 的目标 host/path（不复制常量）。
- 重建 `proxy-pool-rs.exe`（release，约 0.95 MB）；`cargo test` 9 例通过（含新
  `classify_edge_response` 对照测试）；`tests/proxy` 527 例通过。

### 棘轮/门禁

- `import_layer` 624 → 628（+4 内向边：`desktop/read`、`store/{connection,accounts,markers}`
  模块级导入 `kernel/session_derived`；理由写入 `test_import_layer_ratchet.py` 注释）；
  `delayed_import` 455/355 不变（新增 1 条 `kernel/session_derived -> decimal`
  deferred 理由）；`dependency_graph` 340 模块 / 1150 边 / 0 环 / 6 互指对；
  `docs/current/dependency-graph.md` 与 `docs/architecture.md` 数字块刷新。
- 其它门禁：`unused_import` 0、`function_length` 21、`broad_except` 661/69、
  `bare_print` 139、`mailbox_private_import` 0、`module_coverage`、
  `docs_consistency_scan`、`rust_crates_guard`、`architecture_scan`、
  `root_module_ratchet`、`format_guard`、`line_ending_guard` 全 OK。

---

## 12. 落地记录 —— T5（rust 下一波探针，2026-12-20 同轮续）

### 候选实测与决策

| 候选 | 实测 | 决策 |
| --- | --- | --- |
| `mailbox/parsers.py::parse_mailbox_pool_line` | `rust-anything bench`（150 条录制）：原 10.7 µs/次 → Rust 7.3 µs/次（含跨边界），**1.5×**；生产包装层本机 timeit：graph 行 10.97→4.28 µs（**2.56×**）、gmail 行 9.20→4.46 µs（**2.06×**）、remail 行 3.97→3.89 µs（1.02×）；空行/错误行 1.99→2.50 µs（0.80×，纯 log 早退） | **迁移**（e2e ≥1.1×）；`sms-messaging-rs` `mailbox-parsers-rs` 单元新增 `parse_mailbox_pool_line` 导出 |
| `transport/auth_headers.py::openai_auth_headers` | 本机 timeit 拆解：整函数 34.5 µs，其中 `current_auth_fingerprint()` 17.1 µs（`supported_profile_names()` + curl_cffi 探测）、`sentinel_fingerprint()` 17.5 µs（线程本地画像/geo/device/uuid）、`datadog_trace_headers()` 2.1 µs；**纯 header 组装（状态打桩后）仅 4.8 µs** | **不迁移**：可搬的纯组装部分 <总耗时 15%，即使 Rust 侧 0 ns 理论 e2e 上限 ~1.16×，扣掉 dict 跨边界成本达不到 ≥1.1×；真正热的是有状态 Python 画像/geo 计算，不是可搬的纯函数。记录为「已量测、按阈值留在 Python」 |

### `parse_mailbox_pool_line` 落地明细

- `rust/sms-messaging-rs/src/units/mailbox_parsers/port.rs` 新增 `parse_mailbox_pool_line(line, source_path, line_no: i64)`（复用既有行解析器）；`mod.rs` 新增 PyO3 绑定与 `row_to_py` 抽取；
  `line_no` 用 `i64` 以匹配 Python 的任意整数（负值/大值不再抛 `OverflowError`）。
- `rust/sms-messaging-rs/rust-anything.json` 登记新导出；`scripts/generate_unit_bridge_crates.py` 的 `_MAILBOX_WRAPPER` 增加 `parse_mailbox_pool_line` 包装并让 `_emit_events` 与真实 `emit`/`safe_print` 一样做邮箱掩码（修复录制 1 条 stdout 差异）。
- 用 `RUST_ANYTHING_MODE=old rust-anything record` 录制 323 条（含 54 条手工输入：全 provider 形态/占位符/畸形行/非 ASCII），合并回 `rust/sms-messaging-rs/cases.jsonl`（2,887 → 2,963；单元 cases 247→323）；`rust-anything gate` **323/323 + held-out 145 fresh/150 perturbed 全过**；共享同名 `_parse_mailbox_pool_text` 的 `desktop-read-batch-rs` gate 也复跑通过（344/344）。
- Python 接线：`sms_tool/mailbox/parsers.py` 在 `line`/`source_path`/`line_no` 类型安全且未被 patch 内部 helper 时走 native（`_NATIVE_PARSE_MAILBOX_POOL_LINE`），否则回退纯 Python；`rust/sms-messaging-rs/python/sms_messaging_rs/mailbox_parsers.py` 补导出。
- 新增 `tests/mailbox/test_mailbox_pool_line_native.py`（3 例）：16 种形态 native vs 纯 Python 返回+stdout 完全一致、`Path`/负行号、非 str/int 参数回落。`tests/mailbox` 296 例通过。
- 文档计数同步（6 份文档 + 测试）：`5 crates / 90 units / 204 functions / 28,430 cases / 1710 gates`（`sms-messaging-rs`: 30 functions / 2,963 cases）。

---

## 13. 落地记录 —— D5 / D12 / D6 后续 / D9 后续（2026-12-20 同轮续）

### D5：`providers/mailbox_remail.py::_poll_remail_otp` stage 化

- 185 行 / CC 72 的轮询循环拆成 5 个可离线验证的 helper：
  `_remail_poll_interval`（5s/15s 分段退避）、`_remail_structured_otp_code`
  （结构化 `verificationCode` 快路径：recipient/sender/关键词/时间戳/排除码/已见消息过滤）、
  `_remail_poll_code`（结构化快路径 → 规范化文本回退）、
  `_remail_next_poll_interval`（服务端 `nextFetchAllowedAt` 限速 + `lastStatus`
  + `lastReceivedAt` 未变退避）、`_remail_poll_proxy_candidates` /
  `_remail_rotate_proxy`（健康排序与轮换）。
- 新增 `tests/registration/test_remail_poll_helpers.py`（12 例，离线回放录制响应）：
  快路径/回退/关键词覆盖、退避曲线、fetch 状态、代理排序与轮换、两次无网络轮询回放。
- 文档：`docs/current/remail-api.md` 补「Poll loop structure」。

### D12：pay_link 两家第三方 provider 共用 HTTP 会话 owner

- 新增 `sms_tool/pay_link/_provider_http.py::pooled_session(store, pool_connections=..., pool_maxsize=...)`：
  每线程 `requests.Session` + `HTTPAdapter` 的单一 owner；`extract_server._pooled_http_session`
  （8/16）与 `seashore._http_session`（4/8）都改为委托，各自保留 `threading.local` 槽位。
- 新增 `tests/payment/test_pay_link_provider_http.py`（3 例）：每线程复用、跨 provider 隔离、
  adapter 挂载与池参数、两家模块不再直接 import `HTTPAdapter`。
- 文档：`docs/current/paylink-extract-server.md` 明确记录「第三方非 Cloudflare 目标，
  有意使用 plain `requests`/系统 TLS」。

### D6 后续：`proxy/bridge.py` 拆分 + Python 引擎降级为回退

- 新增 `sms_tool/proxy/bridge_native.py`：原生 `proxy-pool-rs` 的二进制发现、
  `build_native_payload`、`_spawn_native_bridge`（READY 解析）、`/traffic` 抓取与
  `traffic_snapshot_from_stats`、`_DestinationStats`、地址/黑名单/hop 解析等；
  `bridge.py` 保留 Python asyncio SOCKS5 relay，并以 `X as X` 再导出全部旧名
  （历史 import 与测试 patch 保持可用）。
- `https://` upstream/hop 现在是原生能力：`LocalProxyBridge._select_native_binary`
  不再拒绝 `https`（只剩 `engine=python` 或二进制缺失两条回退），
  `ProtocolProxyPoolBridge` 不再跳过 `https` upstream / hop，`endpoint_for` 可为
  `https` 条目返回 pin 端点。`engine=auto` 在二进制存在时即走 Rust，Python relay
  仅作 `engine=python` / 无二进制回退。
- 测试：`tests/proxy/test_bridge_native.py`（6 例）+ 更新 `test_proxy_bridge.py` 的
  https 用例；`test_wave14_rust_parity.py` 的 native-toggle patch 目标改到 `bridge_native`。
- 文档：`docs/current/registration-and-proxy-architecture.md` 新增「Local proxy bridge engines」。

### D9 后续：stage-local 字段移出跨 stage 组

- `runtime.py` 新增 `RegistrationStageLocal` 组（`runtime.stage_local`）：
  `signup_dump`、`signup_lane`、`reg_response`、`otp_issued_after`、`otp_send_dump`、
  `oauth_result` 六个只被单一 stage 模块读写的字段从 `RegistrationAuth`/`RegistrationOtp`/
  `RegistrationAccount` 移出；扁平兼容属性仍指向同一存储，旧调用方/测试不变。
- `tests/registration/test_stage_contracts.py` 增加「单 stage 字段只在 `stage_local`」断言；
  `docs/current/registration-architecture.md` 记录新组。

---

## 14. 落地记录 —— §2/§3 高价值候选（2026-12-20 同轮续）

### §2.1 CC 热点 stage 化（8 个全做）

| 函数 | 处理 | 抽出 helper |
| --- | --- | --- |
| `config/schema.py::_validate_payment_config` (CC65) | 拆为 7 个校验 helper | `_validate_payment_enabled_methods` / `_validate_payment_proxy_pools` / `_validate_payment_stages` / `_validate_payment_stage_routes` / `_validate_payment_methods` / `_validate_payment_matrix_cell` / `_validate_payment_matrix` |
| `desktop/read.py::_warm_desktop_read_caches` (CC60) | 拆为 4 个 helper | `_collect_unique_session_paths` / `_preload_session_file_states` / `_preload_session_bundles` / `_preload_sanitized_sessions` |
| `commands/one_click.py::one_click_sms` (CC59) | 拆出 worker/dispatch/summary | `_one_click_worker` / `_one_click_worker_exception_slot` / `_one_click_dispatch` / `_one_click_summary` |
| `accounts/promotion_batch.py::refresh_promotion_statuses` (CC56) | 拆出 probe/run/counts | `_probe_promotion_account` / `_run_promotion_account` / `_run_promotion_workers` / `_promotion_batch_counts` |
| `mailbox_vocab/mail_otp.py::pick_latest_otp_candidate` (CC55) | 拆出候选匹配/新旧比较/native 调用 | `_otp_candidate_from_message` / `_pick_newer_candidate` / `_native_pick_latest_otp_candidate` |
| `accounts/account_scan.py::_persist_scan` (CC54) | 拆出 workspace/状态/落盘 | `_apply_workspace_scan` / `_apply_scan_status` / `_persist_scan_files` |
| `phone/registration.py::run_phone_register` (385 行/CC53) | 拆成 8 个阶段 helper | `_select_phone_register_proxy` / `_phone_auth_flow` / `_phone_user_register` / `_phone_validate_otp` / `_phone_create_account` / `_phone_fetch_auth_tokens` / `_phone_codex_refresh_token` / `_phone_response_data` |
| `auth_flow/signup.py::_prepare_signup_auth_state` (270 行) | 拆成 5 个 helper | `_emit_signin_mechanism_lines` / `_signin_attempt` / `_authorize_attempt` / `_passwordless_authorize_state` / `_authorize_landing_state` |

- 全部行为保持（消息/事件/返回结构不变），相关现有测试全过；
  `function_length` 冻结函数 20 → 16（`run_phone_register`、`one_click_sms`、
  `refresh_promotion_statuses`、`_prepare_signup_auth_state`、`_poll_remail_otp` 掉出 ≥150 行；
  基线及 pinned test 同步）。

### 测试空洞补齐

- `accounts/password_set.py` 覆盖 32% → **93%**：新增
  `tests/accounts/test_password_set_flows.py`（20 例）覆盖 `_account_data`、
  `_safe_error`、`_poll_code`/`_validate_otp`/`_complete_mfa`/`_submit_password`、
  `_finish_with_otp`、Path A reset 与 Path B add 两条路由、`set_account_password_one`
  的成功/400 回退 add/存储失败、batch 异常与 `_open_context`。
- `phone/registration.py` 覆盖 27.7% → **94%**：新增
  `tests/registration/test_phone_registration_flows.py`（11 例）覆盖全部阶段 helper
  与 `run_phone_register` 的成功/代理失败/取号失败/登录重定向/注册失败/短信超时/
  校验失败/建号失败/传输异常/无 token 路径。

### §3.2 低倍率单元复测 + 阈值落档

- 16 个历史 1.2–1.7× 单元全部用 `rust-anything bench` 复测（构建每个 bridge crate 后），
  结果与 ≥1.1× 门槛写入 `docs/current/rust-acceleration.md` 新章节：
  - keep：`cpa-classify` 2.5×、`env-loader` 1.4×、`stage-proxy-key` 1.5×、
    `tls-fingerprint` 1.4×、`phone-proxy` 1.5×、`pp-link-helpers` 1.4×、
    `qualification-parse` 1.3×、`qualification-states` 2.0×、
    `browser-flow-decisions` 1.5×、`registration-quality` 1.6×、
    `sentinel-device-check` 1.9×、`sentinel-runner-parse` 1.5×。
  - 低于门槛标记：`wham-usage-rs` 1.01–1.1×（持平/略慢）、
    `paypal-proxy-rank-rs` 1.1–1.2× 慢（port alone 也慢）；`proxy-routing-rs`
    5/7 ≥1.1× 但 `proxy_affinity`/`_endpoint_matches` 慢；`proxy-edge-probe-rs`
    `classify_edge_response` 1.3× 但 `classify_edge_challenge` 略慢。均已写进
    文档作为下一轮回退/优化候选。

### §3.3 薄语料补强

- 18 个低 cases 单元重新 `record --count 60/150`（旧+新去重合并）并 gate 通过；
  总录制用例 **28,430 → 32,433**；`sms-messaging-rs` 3,574、`sms-accounts-rs` 5,920、
  `sms-kernel-rs` 9,552、`sms-payment-rs` 6,758、`sms-registration-rs` 6,629。
- 新语料暴露并修复 4 处 Rust 端口行为分歧：`account_promotion_parse::extract_personal_account_id`、
  `geo_payload_parse::extract_asn`、`proxy_routing::endpoint_matches`（非 mapping 输入
  应按 Python 抛 `AttributeError: '<type>' object has no attribute ...`）、
  `cfworker_html::_normalize_cfworker_messages`（falsy `messages` 视为空）。
- 仍偏薄：`cpa-classify-rs` 37、`proxy-screening-rs` 79、`gmail-html-rs` 78、
  `pay-link-normalize-rs` 114 及三处共享 `_playwright_proxy` 单元。

### §3.5 同名导出

- `_jwt_claims`（`agent-identity-jwt-rs` / `codex-jwt-rs`）统一委托
  `sms_py_common::jwt::jwt_claims_value`；其余两处（`_playwright_proxy` 三种契约、
  `_parse_mailbox_pool_text` 两种返回契约）记录共享基元/差异与后续计划。

### 其他微优化

- `openai_auth_headers`：`sentinel_fingerprint(fingerprint=...)` 复用已解析的
  fingerprint（不再二次 `current_auth_fingerprint`）；`geo.clock._zoneinfo` 缓存
  `ZoneInfo` 类、`auth_headers._timezone_offset_minutes` 缓存延迟导入的函数、
  `fingerprint_profiles` 缓存 `_platform_class`/hardware profile。实测本机
  `openai_auth_headers` **34.5 µs → 25.0 µs**（~28%）。
- 新增/更新测试：上述两个流程测试文件；`test_rust_stats_consistency` 数字同步
  （204 functions / 32,433 cases / 1710 gates）。

---

## 15. 收尾清单：剩余待办（一页纸，2026-12-20）

> 本轮所有已落地项见 §6–§14；下面是尚未做/只标记未处理的收尾项，按优先级排列。

### A. 发布前必须做

1. **提交并观察 CI**：工作区 163 个改动文件尚未 commit；按 `AGENTS.md`，推送后必须跑
   `python scripts/ci_watch.py` 并把红的分支修掉再开下一个任务。
2. **低于 ≥1.1× 门槛的 Rust 单元/函数回退或优化**（实测见
   `docs/current/rust-acceleration.md`「Speedup threshold」表）：
   - `wham-usage-rs`（`parse_wham_usage` 1.01–1.1×，持平/略慢）
   - `paypal-proxy-rank-rs`（`rank_stage_proxies_json` 1.1–1.2× 慢，port alone 也慢）
   - `proxy-routing-rs`：`proxy_affinity`（1.03–1.1× 慢）、`_endpoint_matches`（1.3–1.5× 慢）
   - `proxy-edge-probe-rs`：`classify_edge_challenge`（1.1× 慢；`classify_edge_response` 1.3× 保留）
   处理方式：移除对应导出/Python native 挂钩回退纯 Python，或针对跨边界做批处理优化；同步
   `rust/*-rs/rust-anything.json`、`cases.jsonl`、bridge 生成、文档计数与 pinned 测试。
3. **仍偏薄语料单元补到 ≥150 例**（当前实测）：`cpa-classify-rs` 37、
   `playwright-proxy-rs` 43、`auth-wire-rs` 71、`gmail-html-rs` 78、
   `proxy-screening-rs` 79、`capability-browser-parse-rs` 99、
   `account-inspection-rs` 101、`recovery-state-classify-rs` 114、
   `pay-link-normalize-rs` 114。需用 `RUST_ANYTHING_MODE=old rust-anything record` 录真实
   形态输入（如 cpa auth 文件、Gmail HTML、代理健康表），旧+新去重合并后重跑 gate。
4. **环境与全量验证**：
   - 本地 `.venv` 的 `curl_cffi 0.17.0` 与 `requirements.txt` 的 `0.17.1` 不一致，导致 4 个
     `chrome154` 用例失败；升级 `.venv` 或确认 CI 通过。
   - 未跑：全量分片 `pytest`（本轮只跑了相关 8 个目录 6923 例）、`dotnet test`、
     `cargo test --workspace`、`native/proxy_pool_rs cargo test`（已跑 9 例单测，但未在
     本轮重跑）、`environment_preflight.ps1`、真实联网的 Rust `--health-edge-probe` 与
     `https://` 上游 TLS 验证（目前只做离线/fake 验证）。
5. **D10 后续验证**：在真实 435 行 `accounts.sqlite3` 副本上实测
   `list_account_records(include_raw_json=False)` 与桌面列表读端到端耗时，更新
   `docs/current/performance-budgets.md` 的 60.3→45.0 ms 基线；并核对直接 `UPDATE
   accounts SET raw_json=...` 的脚本（`scripts/repair_stale_probe_markers.py`、
   `scripts/batch_enable_2fa.py`）是否会留下过期派生列（必要时补刷新或漂移测试）。

### B. 可选 / 下一轮架构项（§16 已逐项收尾/定案）

6. **`_parse_mailbox_pool_text` 去重**：desktop-read-batch 与 mailbox-parsers 行语法相同、
   返回契约不同（dict 行 vs 12 元组行+events）；彻底合并需把语法下沉 `sms-py-common`
   并加 adapter，独立批次。
7. **`_playwright_proxy` 三处**：已共享 `sms_py_common::proxy` 底层解析，Python 契约不同
   （strict urlsplit / 规范化 socks5h / urlparse+bypass），保持三个命名包装器；仅在契约
   收敛后再合并。
8. **D9 深水**：stage handler 仍共享可变 `RegistrationRuntimeState`（已把 6 个单 stage
   字段移入 `stage_local`）；若要彻底改为每 stage 显式 `Inputs`/`Outputs` 传参，需要重写
   12 个 handler 签名，建议独立批次。
9. **D6 后续**：Python 引擎现已是回退（`engine=python` 或二进制缺失），确认无调用方依赖
   后，可考虑退役 `proxy/pool.py` + `bridge.py` 的 Python relay；`bridge_native.py` 保留。
10. **可选微优化**：`openai_auth_headers` 已 34.5→25.0 µs；剩余约 25 µs 中仍有两次
    `supported_profile_names()`/配置读取，若需继续优化可评估带配置版本键的缓存（注意
   配置热更新与 wreq canary 语义）。
11. **工具噪声**：pi-lens 对 `rust/sms-*-rs` 单文件与 `native/proxy_pool_rs/src/protocol.rs`
    的 LSP 报错是缺少 crate 上下文/单文件分析误报（`cargo build --release`、
    `rust-anything gate` 均通过）；`sms_tool/providers/mailbox_icloud_url.py` 的级联
    误报经 `pyright` 为 0 errors，无需改代码。


---

## 16. B 类收尾记录（2026-12-20 同轮续）

- **B6 `_parse_mailbox_pool_text` 去重（已落地）**：新增共享 crate 模块
  `rust/sms-py-common/src/mailbox_pool.rs`，单点拥有邮箱池行语法、筛选/告警事件与
  `parse_mailbox_pool_line` / `parse_mailbox_pool_text` / `parse_mailbox_password_text`；
  `sms-messaging-rs::mailbox_parsers` 与 `sms-accounts-rs::desktop_read_batch` 的 port 均改为
  薄委托/类型别名（桌面侧保留 dict 行适配），删掉桌面 port 约 600 行重复解析器与未用常量。
  两个单元 gate 均通过（`desktop-read-batch-rs` 344/344、`mailbox-parsers-rs` 323/323），
  重建 workspace `.pyd` 并跑通 parity 测试（`tests/mailbox`、`test_wave21_rust_parity` 等）。
- **B7 `_playwright_proxy` 三处（确认收尾）**：三处 port 已分别委托
  `sms_py_common::proxy::{playwright_proxy_urlsplit_strict, playwright_proxy_normalized,
  playwright_proxy_urlparse}`；Python 契约不同（strict urlsplit / socks5h 规范化 /
  urlparse+bypass），保留三个命名包装器，不强行合并。
- **B8 D9 深水（定案暂缓）**：`stage_contracts.py` 的显式 `Inputs`/`Outputs` 快照、
  runner `last_stage_io` 记录与 `RegistrationStageLocal` 已落地并钉住；把 12 个 stage
  handler 及 6 个 stage 模块从共享可变 runtime 改成签名传参需要重写约 3000 行 stage 逻辑
  与大量测试，风险/收益比不划算，保留为独立批次候选，不在本轮强推。
- **B9 D6 Python 引擎退役（定案保留回退）**：`proxy/pool.py` 与 `bridge.py` 的 Python
  relay 继续作为 `engine=python`/无 `proxy-pool-rs` 二进制时的受支持回退；`engine=auto`
  已默认优先 Rust（含 `https://` upstream/hop 与原生 edge probe）。删除回退会让无二进制
  主机无法启动代理池，且会失去 Rust/Python 对拍测试基线，因此不退役。
- **B10 微优化（已落地）**：`openai_auth_headers` 再优化：`sentinel_fingerprint` 复用
  已解析 fingerprint、缓存 `ZoneInfo` 类 / `geo.clock` 延迟导入 / `_platform_class` 与
  硬件画像 / `http_backend._section` 的 CFG 视图与 `supported_profile_names` 的延迟函数
  查找；实测本机 **34.5 µs → 16.1 µs**（约 53%）。配置热更新仍按每次读取 CFG 生效。
- **B11 工具噪声（确认关闭）**：pi-lens 对 `rust/sms-*-rs` 单文件与
  `native/proxy_pool_rs/src/protocol.rs` 的索引/借用报错为缺少 crate 上下文的单文件 LSP
  误报（`cargo build --release --workspace`、`rust-anything gate` 全绿）；
  `sms_tool/providers/mailbox_icloud_url.py` 的级联告警经 pyright 确认为 0 errors，不改代码。

---

## 17. A 类收尾与测试清理（2026-12-20 同轮续）

### A1 提交与 CI

- 工作区改动已提交并推送，随后执行 `python scripts/ci_watch.py` 观察 CI（见本次提交后的运行结果）。

### A2 低于 ≥1.1× 门槛的 Rust 单元/函数回退

- 退役 2 个单元（unit 目录、lib.rs/units/mod.rs 注册、PyO3 Python 包壳、manifest 单元项、
  cases、Python native 挂钩全部删除）：
  - `wham-usage-rs`（`parse_wham_usage`；`accounts/wham_usage.py` 回退纯 Python）
  - `paypal-proxy-rank-rs`（`rank_stage_proxies_json`；`proxy/stage_health.py` 回退纯 Python）
- 退役 3 个函数导出（保留单元其余函数，删除对应 Rust 绑定/port 函数、manifest 导出、
  cases 与 Python native 挂钩）：
  - `proxy-routing-rs`: `proxy_affinity`、`_endpoint_matches`
  - `proxy-edge-probe-rs`: `classify_edge_challenge`（`error_classification.py` /
    `edge_probe.py` 回退纯 Python；`classify_edge_response` 保留）
- 计数同步：**5 crates / 88 units / 199 functions / 32,252 cases / 1672 gates**；
  `import_layer` 628→627（`accounts/wham_usage.py` 去掉 `kernel.native_loader` 导入）。
- 对应 parity 测试已清理：`test_wave11_rust_parity.py` 删除 wham 用例、
  `test_wave22_rust_parity.py` 删除 paypal-proxy-rank / edge challenge / deactivated-marker
  用例、`test_wave24_rust_parity.py` 从 FNS/HANDLES 移除两个 routing 函数。

### A3 薄语料单元补到 ≥150

- 剩余 6 个偏薄单元用 `rust-anything record --inputs` + 手工形态语料补齐并 gate 通过：
  `cpa-classify-rs` 37→192、`proxy-screening-rs` 79→137（classify_network_type 新增）、
  `gmail-html-rs` 78→233、`pay-link-normalize-rs` 114→166、
  `playwright-proxy-rs` 43→225（override）、`capability-browser-parse-rs` 99→172
  （新建 override，隔离与其它 `_playwright_proxy` 契约）。已补到 ≥150 的单元累计 22 个。
- 仍略低：`proxy-screening-rs` 137（aggregate_by_asn 需要 ScreeningSample 对象，未用 JSONL 编码）。

### A4 环境与全量验证

- 升级 `.venv` `curl_cffi` 0.17.0 → 0.17.1，4 个 `chrome154` 环境用例全部通过。
- `powershell scripts/environment_preflight.ps1`：Environment ready（curl_cffi 0.17.1 / .NET 10.0.300）。
- `cargo test --manifest-path rust/Cargo.toml --workspace`：全部通过（33+22+17+25+4+22 tests）。
- `cargo test --manifest-path native/proxy_pool_rs/Cargo.toml`：通过。
- `dotnet test tests/SmsWorkbench.Tests/SmsWorkbench.Tests.csproj -c Release`：**886 passed**。
- 全量 `pytest tests -q -n 4 --dist loadfile`：**6922 passed / 8 skipped**（0 failed）。

### A5 D10 后续验证

- 真实本地库副本（1,840 行、26.9 MB `raw_json`）实测：`SELECT *` 210.8 ms vs 去 `raw_json`
  投影 103.4 ms；`read_accounts(include_session=False)` 243.0 ms vs `include_session=True`
  314.8 ms（暖缓存，5 次中位）；结果写入 `docs/current/performance-budgets.md`。
- 审计直接写 `raw_json` 的脚本：`repair_stale_probe_markers.py` 只剥离探针副本且保持判定
  不变、`batch_enable_2fa.py` 只写 TOTP 字段，均不影响派生列；新增
  `test_direct_raw_json_cleanup_script_keeps_materialized_columns_consistent` 钉住无漂移。

### 测试清理

- 删除本轮退役功能的 parity 断言与未用 imports；清理 `runtime/tmp` 临时语料/测量/分片脚本；
  重建 88 个 unit bridge crate；`format_guard` 全树通过；全量 6922 测试 0 失败。
