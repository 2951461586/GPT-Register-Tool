# 2026-12-20 第三轮三链路扫描：协议注册（含 12-18/12-19 两轮执行）/ 协议支付 / 代理池与指纹库

- **日期**：2026-12-20
- **HEAD**：`84b75b86`（`main`，工作区干净）
- **范围**：协议注册（`registration/` · `auth_flow/` · `sentinel/`）、协议支付
  （`payment/` · `pay_link/` · `paypal/`）、代理池 / 指纹库（`proxy/` ·
  `transport/` · `browser/fingerprint_pool.py`）
- **方法**：先跑完仓内 20 个 ratchet / check（全部 exit 0，见 §0），再用**近两轮
  实际运行产物**（`runtime/registration_target_target_at200_2026121*.json`、
  `registration_progress.jsonl`、`accounts.sqlite3::registration_audit`、
  `runtime/logs/processes/*/backend_stdout.jsonl`）做第一手证据，最后补门禁看不见
  的测量：模块级循环、近阈值函数、跨文件重复窗口、测试引用覆盖。
- **结论一句话**：门禁仍全绿，但 12-08 那次「砍启动预检开销」把一个**测量**
  （出口国别 / 出口 IP）换成了**声明**（`cf-ipcountry` 头），此后 **699/699 次
  尝试的出口国别审计全部 `unknown`**；近两轮各自的唯一失败则各指向一条可离线
  判定的具体路径（密码泳道 OTP 重发 → 409 `invalid_state` 永久烧号；
  `missing_auth_session_access_token` 丢掉原因）。

---

## 0. 门禁实测（HEAD `84b75b86`，全部 exit 0）

| 门禁 | 数值 | 与 11-20 相比 |
| --- | --- | --- |
| `dependency_graph` | 321 模块 / 1072 模块级边 / **1 个循环** / 7 对互指 | 循环 0 → **1**（见 P1-3） |
| `import_layer_ratchet` | 581 边 / 126 对 / 7 mutual / 315 delayed | 冻结 |
| `function_length` | **23** 个函数 ≥150 行（阈值 150） | 64 → 23 |
| `broad_except` | 661 handler / 69 静默，预算 661/69 | 余量已按新基线冻结 |
| `bare_print` | 139 | 488 → 139 |
| `root_module` | **7 个平铺根模块**（`cli`/`doctor`/`operation_journal`/`storage`/`utils`/`__init__`/`__main__`） | 62 → 7 |
| `lane_coupling` | registration→payment 0 / payment→registration 0 | 冻结 |
| `unittest_style_ratchet` | 127 个 `unittest` 文件（7 目录） | 175 → 127 |
| 其余 | `config_key` / `experiment_ledger` / `kernel_boundary` / `module_coverage`（321/321）/ `docs_consistency` / `config|ipc|result_schema` / `architecture_scan` / `rust_crates_guard` / `sentinel_asset_guard` / `endpoints_literal` / `unused_import` / `mailbox_private_import` 全绿 | — |

域内测试：`pytest tests/proxy tests/registration tests/payment -q -n 4` →
**3951 passed / 1 skipped / 4 failed**。4 个失败**全部**来自本地 `.venv` 落后于
`requirements.txt`（`curl_cffi 0.17.0` vs 钉住的 `0.17.1`），见 P2-2；不是仓库缺陷。

---

## 1. 近两轮执行（第一手证据）

| 批次 | 尝试 | 成功 | 速率 | 唯一失败（类别 @ 阶段） | 耗时 |
| --- | ---: | ---: | ---: | --- | ---: |
| `target_at200_20261218_213916_516fe6` | 2 | 0 | 0.00 | `mailbox` @ `email_otp_wait` ×2，`email_otp_send_stuck`（`otp_pending`，可回收） | 71 s |
| `target_at200_20261219_001851_bee765` | 1 | 1 | 1.00 | — | 61 s |
| `target_at200_20261219_004104_8fbaf4` | 9 | 8 | 0.89 | `auth_state` @ `finalize`，`missing_auth_session_access_token`（`cooldown`，重试 2/2 仍失败） | 207 s |
| `target_at200_20261219_222818_766b71`（最新） | 11 | 10 | 0.91 | `auth_state` @ `email_otp_validate`，409 `invalid_state` + `password_claimed_unfinished`（`dead_end`，**不再入批**） | 346 s |

两轮共同点（`runtime/registration_target_target_at200_2026121*.json`，12-12 起共 13 个批次）：
- `egress_country_consistency` = `{"unknown": N}` —— **699 次尝试，699 次 unknown，0 次 matched**。
- `fingerprint_geo_audit.status` = `unknown`、`source` = `unknown`、`exit_country` = `""`；
  `registration_audit.detail_json.fingerprint_geo_status` 自 **12-12 14:58 起连续 100% unknown**
  （此前 10-06 至 12-08 期间 `matched` 是常态，共 2004 行）。⇒ 有明确的**回归窗口**（12-08 → 12-12）。
- `device_identity.seeded_by_email` 恒 0（`registration.device_identity_seeded_by_email` 默认关，已知）。
- `edge_challenge` 全 0（窗口内没有挑战，`not_judgeable`，非缺陷）。

### 1.1 最新一轮的唯一失败：重发 → 409

`runtime/logs/processes/21404/backend_stdout.jsonl`（run `351f261f…`，与同批 11 次成功对照）：

| 事件序列 | 时间 |
| --- | --- |
| `user/register` 200（密码泳道，`--registration-mode password`） | 14:29:33 前 |
| `email-otp/send`（首次，`continue_url=.../email-otp/send`, `method=GET`） | 14:29:33 |
| `email_otp_wait` 21.5 s 未拿到码 | → 14:29:55 |
| **重发** `Email OTP /api/accounts/email-otp/send: 200`（`send_registration_email_otp`，mode=`send`） | 14:30:10 |
| 拿到码 → `email-otp/validate` **409** `invalid_state`（"Your sign-in session is no longer valid"） | 14:30:17 |
| `email_otp_validate:{…}|password_claimed_unfinished` → `dead_end`、`future_batch_eligible=false` | 14:30:19 |

同批 12 个 run 中**只有这一个**发生过重发（`Email OTP /api/accounts/email-otp/send:` 全日志仅 1 次命中），
也只有这一个 validate 409；其余 11 个 validate 全 200。另外 11/12 的 dump 都显示
`email_verification_mode=passwordless_signup` + `passwordless_email_otp_send_pending=true`
（已知的 F3 事务臂），但走 `password lane polls anyway` 分支照常成功。

---

## 2. 发现与建议（按价值排序）

### P1-1 出口国别 / 出口 IP 审计是结构性盲的（699/699 unknown），根因是 12-08 的「预检复用」

**证据链**：
1. `sms_tool/registration/batch_runner.py:245-256`（提交 `4adfe260` 引入）：`check()` 先看
   `fresh_preflight_verdict(base)`，命中就直接返回
   `country_code = verdict.get("country_code")`、`ip = _cached_exit_ip(base)`，
   **跳过** `probe_proxy_with_scheme_detection`（即唯一会实测 geo、写
   `shared_geo_resolver()` 与 `actual_countries` 的路径）。
2. `sms_tool/registration/preflight.py:358-365` / `:456-458` / `:539`：
   `verdict["country_code"]` 的**唯一**来源是响应头 `cf-ipcountry`（`_extract_cf_country`）。
   实测该值在整池 10 个候选、连续 5 个批次上都是空 ⇒ `actual_countries` 为空 ⇒
   `proxy_metadata["actual_country"] = ""`。
3. 下游四处一起变哑（同一根因）：
   - `funnel._egress_check`（`funnel.py:84-91`）→ `egress_country_consistency` 全 `unknown`；
   - `safe_fingerprint_geo_audit`（`result.py:151-185`）`exit_country` 空 ⇒ `status=unknown`；
   - `registration_audit.detail_json.fingerprint_geo_status` 同值（SQLite 审计列成常量）；
   - `measured_ips` 空 ⇒ `_interleave_by_exit_ip` 退化为 no-op（`batch_runner.py:293`），
     出口 IP 打散也失效。
4. 测试盲区：`tests/registration/test_protocol_registration_optimizations.py:2134-2166` 的
   唯一一条「预检复用」用例把 `country_code: "US"` **手写进**缓存 verdict，
   没有任何用例覆盖「verdict 存在但 `country_code` 为空」这种生产形状。

**建议（最小改动）**：在 `check()` 的复用分支上，当 `verdict.get("country_code")` 为空时
回落到原有 probe（或至少 `shared_geo_resolver().cached(base)` 取已缓存 geo，再补一次
`probe_exit_geo`）；补一条「verdict 无 country_code ⇒ 仍会实测并写入 `actual_countries`」
的回归。附带：`registration_network_preflight` 里 `cf-ipcountry` 缺失时可用
`shared_geo_resolver()` 的既有测量补一次，而不是把空值当成答案。

### P1-2 密码泳道 OTP 重发把事务打坏：重发 200 → validate 409 → 地址永久报废

**代码落点**：
- `sms_tool/registration/otp_stages.py:296-310`：`wait_email_otp` 的 `resend_callback`
  调 `r.otp_poll.resend(..., mode="send")`，**丢弃返回值**，且重发后**不刷新**
  `s.otp_send_dump`（后续 `passwordless_arm_armed` / `_otp_timeout_error` 都读它）。
- `sms_tool/registration/otp_strategy.py:113-176`：`mode != "passwordless"` 时
  **第一顺位**就是 `POST /api/accounts/email-otp/send` —— 也就是把首次 send 过的
  端点**再发一次**。
- 同一仓库另一处（`sms_tool/auth_flow/otp.py:77-95`）已写明这一类的判据：
  「`resend` 只重武装已有挑战；对同一事务**再派发一次码**被参考实现视为
  transaction-invalidating」。但 signup 泳道的重发仍会再派发一次。
- 后果不是「这一轮失败」而是**烧掉地址**：`auth_stages` 在 `user/register` 200 之后
  给任何失败挂 `password_claimed_unfinished`（`registration/auth_stages.py:61`），
  `registration/policy.py:77-86` 把它判成 dead-end、`future_batch_eligible=false`。

**证据强度诚实说明**：这是 1/1 相关（同批 11 个没重发的全 200，唯一重发的 409），
不是受控对照；但两条独立线索（同仓文档对「二次派发」的判定 + 该 run 的事件序列）
方向一致。

**建议**：
- S0（离线、零行为变更）：重发响应状态/体经 `_emit` 落 `sms_tool.log`（现在走裸
  `print`，`sms_tool.log` 里查不到）；重发返回后刷新 `s.otp_send_dump`
  （`_fetch_client_auth_session_dump(..., "after_otp_resend")`），让 409 的归因不再靠猜。
- S1（要拍板）：密码泳道的重发是否只走 `/email-otp/resend`（或干脆放弃重发、以
  `email_otp_poll_timeout` 收场 —— 该终态**不**烧号，地址留在 `mailbox_reclaim.txt` 可重试）。
  代价不对称：一次 409 损失 1 个已付费地址，一次超时只损失时间。

### P1-3 新出现的模块级循环：`transport.auth_headers` ↔ `transport.tls_fingerprint`

- `docs/current/dependency-graph.md`：`Strongly connected components (size > 1) = 1`，
  `2 | sms_tool.transport.auth_headers / sms_tool.transport.tls_fingerprint`
  （11-20 评审时实测为 **0 循环**）。
- 成因：`sms_tool/transport/tls_fingerprint.py:71` 模块级 `from .auth_headers import
  _device_seed, current_auth_fingerprint`，而 `auth_headers.py:889` 模块级
  `from . import tls_fingerprint`（为 `apply_auth_tls_fingerprint` 包装，提交 `ad4595a5` 引入）。
- 现在能跑只是因为 `_device_seed`(:181)/`current_auth_fingerprint`(:423) 恰好定义在
  `auth_headers` 第 889 行之前；换导入顺序即 `ImportError`。
- 唯一消费者 `accounts/account_promotion.py:61,83`。**建议**：把
  `apply_auth_tls_fingerprint` 搬到 `tls_fingerprint.py`（或改函数内导入），
  循环归零并重新生成 `dependency-graph.md`；`import_layer_ratchet` 的 7 mutual 会跟着降。

### P2-1 `missing_auth_session_access_token` 仍然丢掉原因（12-19 00:41 的唯一失败）

- `registration/account_creation.py:212-320` 已经逐轮把 `auth_session_readiness`
  （`status_code` / `access_token_present` / `nextauth_session` / `body_shape`）写进
  `sms_tool.jsonl`，但 `outcome._registration_outcome`（`outcome.py:362-406`）在
  「无 AT 且无 `create_error`/`existing_account_error`/`existing_login_error`」时仍折叠成
  裸名；`registration_audit.detail_json` 里该次失败只有 6 个字段，无一能区分
  「没有 session cookie」「HTTP 200 但 body 无 token」「传输失败」。
- 该次失败在 `finalize` 之前 `access_token_probe` / `totp_enroll` 都是 0 ms
  （`probe_access_token` 在 `not s.access_token` 时直接 return），`auth_session`
  花了 26.3 s；批处理随后换的新代理位重试 2/2 仍失败。两个 run 都是 `cooldown` +
  `retryable=true`，`needs_manual_session_recovery=false`（因为密码泳道有密码）。
- **建议**：把 `_fetch_auth_session` 最后一轮的 `session_cookie_missing` / `shape` /
  `status_code` 以短后缀挂到错误名（形如 `missing_auth_session_access_token:no_session_cookie`），
  与既有 `:edge_blocked` / `:arm_mismatch` 同一语法；不改分类与终结性。

### P2-2 本地 `.venv` 落后于 `requirements.txt`（域内 4 个测试因此红）

| 包 | 已装 | 仓库钉住 | 影响 |
| --- | --- | --- | --- |
| `curl_cffi` | **0.17.0** | `==0.17.1`（`requirements.txt:2`、`constraints.txt:27`） | `chrome154` 不在已装 BrowserType 里 |
| `pyotp` | 2.12.1 | `>=2.12.4`（`requirements.txt:20`） | 未验证 |

`current_auth_fingerprint()`（`auth_headers.py:423-447`）在 profile 无法由当前 curl_cffi
运行时**静默回落**到配置/默认 profile；`chrome154` 是 macOS-only（`_MACOS_IMPERSONATE`），
于是 `set_auth_fingerprint("chrome154")` 实际得到 `firefox155`，四条断言同时失败：
`test_every_chrome_hint_literal_matches_curl_cffi[chrome154]`、
`test_every_profile_names_an_impersonation_curl_cffi_can_run[chrome154]`（×2 subtest）、
`test_macos_reports_a_retina_desktop`。这是**环境问题**，`pip install -r requirements.txt -c constraints.txt`
后应恢复；但注意 WPF 用的就是这个 `.venv`，在升级前**不要**让指纹池抽到 `chrome154`
（现有回落有文档+预检兜底，但仍会静默降级）。

### P2-3 协议支付：≥150 行函数与两块仍在长的文件（重构候选，非缺陷）

- `function_length_baseline.json` 里协议支付域仍占 4 席（全部冻结、不可再长）：
  `payment/capability.py::payment_method_capability_probe` 247、
  `payment/routing.py::PaymentRoutePlanner.plan` 231、
  `payment/batch.py::run_payment_batch` 216、
  `commands/payment.py::extract_payment_link` 208。
- 紧贴阈值（120–149）且和支付链路直接相关的：`payment/batch.py::_run_one_row` 148、
  `pay_link/team_trial.py::extract_team_trial_link` 148、
  `payment/qualification.py::check_payment_qualification` 146、
  `payment/protocol_pay.py::create_plan_checkout` 141、
  `payment/capability.py::_paypal_capability_probe` 141、
  `payment/qualification_batch.py::refresh_payment_qualification` 140。
  再拆任一都建议先按同目录已有的「stage 函数 + 依赖束」写法（`plan-2026-10-03` 的口径）。
- 体量：`payment/qualification_batch.py` 1026、`payment/protocol_pay_custom.py` 993、
  `payment/capability.py` 960、`payment/batch.py` 955、`pay_link/seashore.py` 924。
  跨文件重复窗口（8 行、跨文件）只有 ≤3 处/文件，**没有**大段克隆，不建议合并。
- 传输栈复核：`payment/wire.py` / `paypal/protocol.py` / `paypal/proxy.py` / `paypal/reverse.py`
  均为「优先 curl_cffi、`requests` 回落」，与文档一致，**不是**缺陷（11-20 的
  `import requests` 计数不是问题）。

### P2-4 代理池 / 指纹库：本轮无新缺陷，只剩已知的「广度」缺口

- `key` 侧：`sentinel_vm` 的 `navigator` 模板（`native/sentinel_vm/src/env.rs:453-470`）
  仍只有 16 个键（真机 ~83），`apply_platform`(:318-346) 已按账号覆盖
  `userAgent/platform/vendor/hardwareConcurrency/deviceMemory`；当前 SDK 只读窄集合，
  维持 11-12 的结论（0 影响、不扩）。
- `proxy/bridge.py` 1413 行 / `proxy/pool.py` 1072 / `proxy/entry.py` 992 仍是该域最大的
  三个文件；`_handle_client` 131 行是域内最长函数。没有 ≥150 行函数，不触发棘轮。
- 12-08 那次改动里同时引入的「`probe_proxy` 内部同 scheme 死粘性 SID 轮换」与
  「单飞缓存」本域复核通过（唯一问题仍是 P1-1 的国别/出口 IP 被跳过测量）。

### P2-5 实验台账的 keep 理由与近两轮实际泳道不一致（文档漂移）

`scripts/experiment_ledger.json` 的 `keep.reason` 写着「passwordless is the default production
lane (100% pass rate in 2026-12 batches)」，而近两轮 WPF 实际发的是
`--registration-mode password`（`SmsWorkbench.Contracts/BackendCommandPlanner.cs:864` 仅当勾选项为真时追加），
且这 21 次密码泳道成功率 0.91/0.89。台账自身的 `status/verdict` 不改判（那些是历史结论），
但「为什么 keep」的理由应该改成「两个泳道都在生产用」或最新实测，否则下一次复核会照抄错的前提。

### P3（11-20 评审遗留，仍在本轮范围之外，记账用）

- `SmsWorkbench/Dialogs/` 代码建 UI：**1882 行**（11-20 时 1991），`ExportDialogService` /
  `AccountDetailDialog` / `SmsProviderDialogService` 仍未转 XAML。
- `unittest` 风格迁移：127 文件（11-20 时 175）。
- 未落地立项：`plan-2026-10-05` S4b「协议→浏览器交棒」（`browser_handoff` 开关故意不存在）、
  `plan-2026-10-10` 设备层 S1/S2（`device_identity_seeded_by_email` 默认关，实测 seeded=0）、
  `obtain_refresh_token` / `protocol_proxy_pool_bridge` / `reference_lane` 三个 open feature 开关
  （`review_date` 2027-01-31）。

---

## 3. 复核通过 / 没做

- **复核通过**：`pay_link` 的 Seashore/CDK 新模块（`seashore.py` 924 行）与
  `extract_server.py` 无死函数（顶层符号全有调用点）；`tests/` 对目标域 96 个模块的引用覆盖，
  只有 3 个模块没有直接命名引用（`payment/protocol_codec/native_handles.py`、
  `payment/protocol_pay_common.py`、`browser/nodriver_captcha.py`，均属间接使用）；
  跨文件重复窗口无大块克隆；`lane_coupling` 双向 0；`kernel_boundary` 干净。
- **没做**：全量 `pytest`、`dotnet test`、Rust `cargo test` / 原生 `.pyd` 重编、
  `environment_preflight.ps1`、联网实测（本轮不消耗任何邮箱/代理/真实请求）。
- **限制**：P1-2 的因果是 1/1 相关而非受控对照；P1-1 的「为什么 `country_code` 为空」
  只能从产物反推（`cf-ipcountry` 头缺失 / 响应形状变化）—— 无论哪一种，复用分支缺回落与
  缺测试这两点是确定的。本轮样本全部来自单一出口供应商（`pr.oxylabs.io:10000`）与单一
  邮箱渠道（ReMail Outlook）。

---

## 4. 落地记录（同轮，2026-12-20）

对照参考项目 `myfanhua/turb-gpt-free-register@1a31e17`（`core/protocol_registration.py::resend_registration_otp`
与 `main.py` 的 OTP 等待循环）后，P1-1 / P1-2 / P1-3 三项已落地：

- **P1-2（密码泳道重发）**：`registration/otp_strategy.send_registration_email_otp` 的
  `mode="send"` 分支改成参考项目的顺序 —— 先 `POST /api/accounts/email-otp/resend`
  重武装现有挑战，被拒（`400/404/405/409`，或 `2xx` 但响应体报 `success: false` / `error`，
  即 turb 的 200-business-failure 判据）才退到 `POST /api/accounts/passwordless/send-otp`，
  两者都被拒才用与首次发送相同的 **GET 导航** `/api/accounts/email-otp/send` 重建验证页；
  **不再**向 live challenge 二次 POST `/email-otp/send`。
  `registration/otp_stages._resend_email_otp` 在重发后重读 `after_otp_resend` dump 覆盖
  `otp_send_dump`（超时归因与 `passwordless_arm_armed` 读它）。`passwordless` 分支的既有
  顺序与 opt-in 回落不变。新增 5 例（顺序 / 回落链不 POST `/send` / 200 业务失败不算成功 /
  dump 刷新 / 空 dump 不覆盖）。
- **P1-1（出口国别审计）**：`registration/batch_runner._select_static_registration_pool.check()`
  的预检复用分支只在 verdict **带 `country_code`** 时短路；没有测量值的 verdict 回落到
  `probe_proxy_with_scheme_detection`，`actual_countries` / `measured_ips` / geo 缓存
  重新被填充（`egress_country_consistency`、`fingerprint_geo_audit`、`_interleave_by_exit_ip`
  一起恢复）。新增 1 例：缓存 verdict 无 `country_code` 时必须实测并写入 `actual_countries`。
- **P1-3（模块级循环）**：删掉 `transport/auth_headers.py` 里的 `tls_fingerprint` 模块级
  导入与 `apply_auth_tls_fingerprint` 包装；唯一消费者 `accounts/account_promotion.py` 改为
  在 `_promotion_http_session` 内函数内导入 `tls_fingerprint.apply_to_session`
  （`scripts/delayed_import_reasons.json` 记了理由，`delayed_import_baseline` 455 → 456，
  `delayed_cross_dir_edges` 315 → 316）。`dependency_graph` 回到 **0 个循环 / 0 个环内模块**
  （模块级边 1072 → 1071，`docs/current/dependency-graph.md` 已重新生成）。
- 文档：`docs/current/protocol-registration.md`（signup 泳道重发顺序与 12-19 失败）、
  `docs/current/registration-architecture.md`（预检复用只在带 `country_code` 时跳过 geo 探测）、
  `docs/architecture.md`（刷新后的 ratchet 数字块）。

验证（本轮）：`pytest tests/{registration,accounts,payment,proxy,governance,config,mailbox}`
→ **6450 passed / 6 skipped / 4 failed**（4 个失败均为本地 `.venv` `curl_cffi 0.17.0` ≠ 钉住
`0.17.1` 的 `chrome154` 用例，见 P2-2）；20 个 ratchet / check 全部 OK。
**未做**：全量 `pytest`、`dotnet test`、cargo、联网 A/B（因此 P1-2 的「重发不再 409」与
P1-1 的「`actual_country` 非空」仍待下一次实跑确认）。
