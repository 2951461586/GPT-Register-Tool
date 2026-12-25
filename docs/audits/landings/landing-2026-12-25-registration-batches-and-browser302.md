# 落地记录：注册 1–5 批结构收敛与 Browser302 网关热修后优化（2026-12-25）

> 范围：`sms_tool/registration`、`sms_tool/registration_drivers`（含 `browser_flow`、`external_sessions`）、
> `sms_tool/auth_flow`、`sms_tool/transport`、`sms_tool/browser/pool.py`、`sms_tool/kernel/cross_process_gate.py`
> 及对应测试。未改任何 `.cs` / `.xaml` 文件。

## 1. 注册门闩、浏览器池与探针（第 1、2 批）

- **跨进程信号量句柄所有权**：`CrossProcessSemaphore.acquire()` 返回文件句柄，`release(handle)` 按句柄精确释放
  （原共享 LIFO `pop()` 在多线程乱序释放时弹错句柄，造成许可超发与槽位 stranded）；`RegistrationStageLease` 持有自己的
  `cross_handle`，本地 `BoundedSemaphore.acquire` 增加 600s 超时兜底。
- **门闩租约状态机**：未映射进度标签（`access_token_stability_wait`、`auth_flow_retry` 等）不再释放当前租约；
  跨组切换先释放旧租约再申请新租约。浏览器预启动准入改走独立 `browser_slot` 组（默认跨进程 cap=4），到 `AUTH_FLOW`
  才切换 `auth` 组，浏览器冷启动不再卡在协议 `auth` cap=1 单槽。
- **开关与 AT 稳定性配置**：`at_stability_probe_delay_seconds` / `at_stability_probe_count` 改为显式 `None` 默认判断
  （配 `0` 不再被 `or 10` 吞掉）；`cross_process` / `pulse` / `batch_circuit_breaker_enabled` / `skip_registered_mailboxes`
  等开关统一 `coerce_flag`（支持 `"off"` / `"false"` 字符串）。
- **浏览器进程池与 profile**：池只用于 `supports_context_reuse=True`（当前 `playwright`）；`browser_identity` 不再触发
  进程 relaunch（同代理只续建 context，换代理才 relaunch）；池 key 只哈希该驱动的 `registration.drivers.<driver>`；
  `BrowserProcessPool.close()` 只立即关闭空闲 resident，在途 resident 退出时再关闭。删除 Roxy 默认
  `delete_profile_after_run=False` 覆盖；本地驱动默认临时 profile（显式 `user_data_dir` 或 `persist_profile_per_account: true` 才落持久目录）。

## 2. 热路径清理与轮询合并（第 3、4 批）

- `StageRunner` 的 `StageIO` 快照改为 `record_stage_io=True` 显式开启（生产默认关闭）。
- `RegistrationRetryGuard` SQLite `check()` 去掉跨进程写锁；连接级 schema/meta 初始化按 DB 路径记忆化（重建/自愈库时失效缓存）；
  `_prune_stale_sqlite` 按路径每小时限频一次。
- Checkpoint：`resume_checkpoint_loaded` 标志消除非恢复号 bootstrap+resume 的重复读库；`persist_checkpoint` 只在
  `session_pending` / `at_probe_pending` 状态做 `upsert_account`。
- 会话泄漏修复：`extract_sentinel_http` 与建号后恢复失败的局部 `login_session` 用 `try/finally` 关闭未转移所有权的 session。
- 浏览器页面轮询：非转换分支 `_first_visible` 超时预算收敛为 250ms；`_ensure_signup_page_ready` 每轮只取一次 body 文本；
  删除邮箱提交后 800ms 和 profile 完成后 2000ms 固定 sleep；`chatgpt_bootstrap` fetch 加 10s `AbortController`。
- 浏览器 session 拉取合并为单一 `_poll_session` 循环（`_session_payload` / `_session_payload_in_page` 保留原入口薄包装），
  统一 2 次 `context_closed` 容错；`fetch_json` 支持 `context_timeout_ms` 将 `ensure_chatgpt_context` 的跳转等待与 `goto` 预算对齐调用方。
- Warmup 改用可取消 sleep、去掉最后一个 path 后多余 sleep，并挪到 `TOTP_ENROLL` 之后执行（正常与恢复一致）。

## 3. 结构收敛（第 5 批）

- **消除两对包级模块互指**（`import_layer` 模块级边 687→681、互指目录对 6→4、互指少边方向 11→7）：
  - `auth_flow -> registration` 3→0：OTP validate wire 唯一实现迁入 `transport/http_utils.validate_email_otp`（`account_creation`
    与 `auth_flow.deps` 共用）；HTTP 429 冷却状态移入 `transport/backoff`；`auth_flow.otp` 本地 `_safe_int` 副本用测试钉等价。
  - `browser -> registration_drivers` 2→0：`browser/pool.py` 的 session_factory 与错误类型改函数内解析（延迟 import 均已写理由入基线）。
- **共享阶段表**：`registration/state.py::PROTOCOL_PIPELINE` + `run_protocol_pipeline` 成为正常与恢复路径唯一的 post-bootstrap
  顺序来源；`handlers.run` 与 `resume_post_create` 共用一张表。
- **驱动边界**：浏览器 `run_email` 分支也在驱动出口统一应用 `post_process_result`；`registration/__init__.py` 清理 17 个零引用私有 re-export。

## 4. Browser302 网关热修验证与 P0/P1 优化

- **官方热修验收**（Playwright 1.60.0 + `connect_over_cdp` 实测）：连续跨站 `goto` 全 200、0 断连、立即 `evaluate`/`locator` 可用、
  `navigator.platform=Win32`、`context.route()` 可拦截。**官方提供的接入 patch 链接为旧版初次接入 diff，未应用**（仓库早已继承
  `ConnectedPlaywrightSession`，直接打补丁会回退 `proxyUrl` 互斥与 `humanize_mode` 逻辑）。
- **P0-1 AT 探针**：`_browser_access_token_probe` 支持 `retries` 参数，注册默认路径传 `retries=0` 消除内外层 2×3 重试叠加；
  浏览器默认单次探针预算 15s（显式 `at_probe_timeout_seconds` 优先）；sleep 改可取消。
- **P0-2 provider 错误分类**：`DYNAMIC_TRAFFIC_EXHAUSTED` 与 `http_400/401/402/403` 归为 `configuration`（不重试、retry_guard 不冷却邮箱），
  `http_429` 归为 `rate_limit`。通过 `extra["failure_class"]` 覆盖，无需重编 Rust。
- **P0-3 stealth**：Browser302 默认跳过 `playwright-stealth`（`_SKIPPED_PROVIDERS` 加入 `browser302`）；可用
  `registration.drivers.browser302.playwright_stealth: true` A/B 开回。
- **P0-4 data saver 实测取舍**：真实网关对照显示 `route.fetch` 静态缓存冷启动拖慢 `goto`（约 14s vs 6–8s）且在关闭时在途 fetch 抛异常；
  故 Browser302 默认开启轻量过滤（拦 `image`/`media`），默认关闭 `asset_cache_enabled`。显式全局配置仍优先。
- **P1**：新增 4 个细分 progress 标签（`browser_session_open` / `browser_navigate` / `browser_signup_ready` / `browser_email_fill`，不切门闩）；
  云会话 DELETE 超时 12s→6s；DELETE 失败的非敏感 `(api_base, session_id)` 落 `runtime/browser302_pending_deletes.json`，下次开会话前顺手重试；
  `humanize_mode` 白名单 `guard` / `turbo`。

## 5. 运维结论（未写入仓库配置的事实）

- **WPF 无需重编译/发布**：本轮未改 C#；`ApplicationPaths` 从 exe 向上定位 `chatgpt_phone_reg.py`，后端用 `runtime/python/python.exe`
  直接 import 工作区 `sms_tool/`，改动即时生效。
- **AT失效账号不能只靠“补入库”救回**：对 16 个 `promotion_state=auth_invalid` 样本只读实测（`persist=False`），14 个 `registered` 中 13 个
  NextAuth cookie 还能换取未过期的新 AT，但新 AT 打 `accounts/check`、`/me`、`wham/usage` 均返回 OpenAI 后端 `401 token_revoked`
  （非 Cloudflare 拦截）；2 个已 `account_deactivated` 且 cookie 过期；1 个代理超时。重新写回旧 JSON 不会恢复服务端已吊销的 AT，只能走重登恢复链。
- **代理池去重提醒**：运营方外部 `proxy.json` 已按指令更新 `protocol_registration` / `browser_registration` 泳道池；10 行完全相同字符串
  会被 `parse_lane_proxy_pool` 去重为 1 个唯一出口地址，批量并发时需注意出口隔离。

## 6. WPF 底部日志双语与注册阶段对齐（2026-12-25 下午追加）

- **稀疏根因（已用真实批次核对）**：12:38 的 3 号 Browser302 批次 stdout 仅 43 行非信封文本（多数为 banner、掩码 code 或少量汇总，中间还有 6 行裸 `timeout`），同时发出了 65 条 `domain=registration` 结构化阶段事件；C# 侧 `BackendLogPresenter.ProgressEventLine` 原先只放行 `registration_status_changed` 与 `mailboxes_skipped` 两种事件，其余全部丢弃。协议侧显得多只是因为 Python 侧大量 `print`/`tick`/`print_timings` 走 stdout，而浏览器流程只用 `logger` 写文件日志。同时 `BackendLogPresenter` / `BackendJsonSummary` 大量文案硬编码中文，切到英文界面仍是中文。
- **落地改动**：
  - Python：`registration/progress.py` 的阶段事件负载新增 `email_masked`（掩码邮箱，便于在并行批次里辨认账号）；`registration/batch_helpers.py` 的 `account_completed` 事件补 `email_masked`、`detail`（截断的错误摘要）、`duration_ms`。
  - C# 契约：`BackendProgressEvent` 末尾追加可选字段 `AccountLabel` / `PreviousStage` / `PreviousStageDurationMs`，解析器读取对应 `payload` 字段（原有位置构造调用方兼容；v2 envelope 外层键不变）。
  - C# 展示：`BackendLogPresenter` 新增 `RegistrationEventLine`（`registration` 域共用）：渲染批次结束、每号终态成功/失败与关键阶段进度行（带掩码邮箱与上一步耗时），阶段名称全部走 `Loc`；`TaskStartLine`、批次头、结构化 JSON 汇总、常见 Python `[*]` 汇总行（注册成功/失败/会话保存/SQLite 入库/优惠检测汇总）均随界面语言输出中文或英文（未覆盖的 Python 行原样保留，不改动后端 CLI 输出契约）。
  - 去重：当 `BackendLogFolder.StructuredEventsActive`（本批次解析到任意结构化进度事件时自动置真）时，隐藏协议旧的 `[N-阶段]` 文本 tick 头、ASCII 计时表与并行下易误导的裸 `Account N/M` 标题；非事件模式原行为不变。`code:****` 与进度点粘连的既有保留/降噪规则未改（`timeout` 保留规则按既有测试维持）。
  - `StringsEn.cs` 新增 60 条英文映射，`test_localization_catalog.py` 与全部 C# 测试（893 例）、`dotnet_warning_ratchet.py` 全过。
- **发布方式**：本次修改了 C#，需重新发布到 `dist/net10`；由于发布时 WPF 进程正在运行占用 exe/dll，需先关闭 WPF 再执行 `dotnet publish SmsWorkbench/SmsWorkbench.csproj -c Release -o dist/net10`。

## 7. 12:38 最新 3 号 Browser302 执行复盘与下一步方向

- **结果与实测改善**：3/3 成功，端到端 214.5s / 271.0s / 362.4s；2FA 全部绑定成功，即时优惠探测均 `200`（均为 Free 无 Plus 试用）。此前 P0-1（AT 探针去重）见效：`access_token_probe` 从旧轮中位 38.9s 降到 **1.9s / 2.3s / 2.5s**。
- **现存瓶颈与问题**：
  1. **`totp_enroll` 窗口占掉单号约一半时间**：三个号分别为 **107.2s / 157.8s / 145.9s**。该标签同时覆盖了“2FA 绑定本身”与“2FA 后清 cookie 全 DOM 重登刷 AT”两段。
  2. **账号 2 出现 `twofa_post_token_refresh_failed`（`twofa_refresh_otp_timeout`）**：post-2FA 重登停在 `auth.openai.com/email-verification` 后干等 OTP 最多 120s 超时。对比主流程 `_poll_and_submit_browser_otp` 的 3 次外层尝试（含 `_try_restart_or_resend_otp` 重发与放宽 `issued_after_unix=0` 的兜底轮询），post-2FA 段 `_refresh_post_totp_in_browser` 只单次盲等 `_poll_browser_otp`（`excluded_otps=set()`），无重发、无重启、无兜底；且 `snapshot_mailbox_message` 在导航+填邮箱前提前 20–30s 执行，`otp_issued_after` 基于本地时钟−5s，存在时钟偏差/邮件时间戳过滤过严的风险。失败后回退返回的仍是 2FA 前的旧 AT（仅加 warning 字段，主指标难以一眼识别）。
  3. **账号 3 首屏卡在表单就绪**：`browser_signup_ready` 47.9s + `auth_flow_retry`（`signup_ready_reload`）51.6s，首屏多花约 100s 才走到填邮箱；`browser_email_fill` 自身三个号也需 13.0–16.9s（可能包含页面水合慢或字段重试/人工挑战判定，需下轮结合新细分标签观察）。
  4. **`totp_enroll` 下无细分标签**：2FA enroll 请求、post-2FA 导航、OTP 重登各花多久在 progress 中无法拆分（建议补不触发门闩切换的细分标签）。


### 7.1 本节上述问题的落地结果（同轮收尾）

- **post-2FA OTP 超时已根治**：新增 `_poll_post_totp_login_otp`（3 轮有界等待：首轮最多 50s、后续半时长 + 30s 时钟偏差容差兜底查询 + 每轮间 `_try_restart_or_resend_otp` 重发与 `excluded_otps` 追踪），替代原先单次 120s 盲等；`otp_issued_after` 改为填邮箱提交之后记录（−10s 容差），不再提前 20–30s 偏早。失败后仍回退保留 2FA 前 AT（不致命），但同时通过 `operator_output.emit` 输出一行 `[!] Post-2FA token refresh failed (...)` 到面板和文件日志（WPF 已配中英映射）。
- **首屏表单早重载**：`_ensure_signup_ready_with_reload` 首轮默认超时从 `min(45, timeout)` 降到 `min(22, timeout)`（`stage_timeouts.auth_flow` 显式覆盖仍优先），reload commit 超时封顶 20s（原最长 90s），二次就绪等待 25s；最坏预算从 ~165s 降到 ~67s，典型卡壳场景从 ~100s 降到 ~30s。
- **2FA 尾部 dwell 与观测拆分**：`ensure(auto_jump_wait=10)` 上限压到 3s，回 `chat_base` 的 `_goto_with_retry` 超时封顶 30s；新增 `totp_bind_api` / `twofa_relogin_start` / `twofa_relogin_otp` / `twofa_mint_session` 四个细分 progress 标签（不触发门闩切换，WPF 阶段表与英文词库同步收录）。
- **浏览器标准 `timing` 与面板耗时显示**：浏览器结果附带 `timing: {"total_seconds": ..., "source": "browser"}`（单调时钟起止），配合 `account_completed.duration_ms` 让 WPF 对浏览器号也能显示 `成功（耗时 Xs）` / `Success (Xs)`。
- **验证**：全量 pytest、dotnet test、dotnet 0 告警门禁、format_guard 全部通过。

## 8. 落库 AT 失效、租约锁崩溃与协议 A/B 定位（2026-12-25 傍晚追加）

- **`twofa_refresh_totp_phase_unknown` 根因与修复**：14:10 批 3 号中 2 个在 post-2FA 收码后已实际落到 `chatgpt.com/`（`browser_diagnostics` 显示 `ready_state=complete`、无 challenge），但 `_wait_for_relogin_landing` 每轮发 5 次 CDP `evaluate` 且在跳转边界超时，判成 `unknown` 后回退了 2FA 前旧 AT；另 1 个的 `_session_payload_in_page` 读到 cookie 中早于 TOTP 完成的中间态 AT。落地修复：
  - `_RELOGIN_LANDING_JS` 合并为单次 `evaluate` 探测，URL 在 `chatgpt.com` 非 `/auth` 路径且无 challenge/OTP 输入时，用 session cookie 或内页 `/api/auth/session` 证明登录态即判 `authenticated`；主超时后再给 15s 落地宽限。
  - `session.jwt_iat` + `_poll_session(min_token_iat=...)` 拒绝 `iat` 早于落地确认（−15s 容差）的缓存中间态 AT；`_pull_fresh_post_totp_session` 在旧 AT 时 `page.reload` 轮换会话后重拉一次，绝不回退 2FA 前旧 AT。
  - `_final_browser_at_gate` 在落库前对最终 AT 重探一次（原先 `response.access_token_probe` 始终是 2FA 前探针）；若 401，保留 `success=True` 与账号行/cookie/TOTP，但写 `status='at_invalid'`、真实 401 探针、`post_registration_ready=False` 与 `at_invalid_relogin_required` 警告，交给账号恢复链换票。
  - P1 把 `twofa_relogin_start` 拆为 `twofa_relogin_nav` / `twofa_relogin_email_fill` / `twofa_relogin_email_wait`（WPF 阶段表 + `StringsEn` 同步）。
- **SQLite 锁崩溃止血（真实生产崩溃复盘）**：15:35 `--target-at200 3` 批在补号账号已完成 OpenAI 侧注册并绑定 2FA 后，`batch_runner._release_environment_lease` 写 `environment_ledger` 时抛 `sqlite3.OperationalError: database is locked`（全局 SQLite 默认 5s busy_timeout、无 WAL），异常捕获遗漏 `sqlite3.Error` 且租约释放在结果持久化之前，导致整进程崩溃、session JSON 与 TOTP 密钥都未落盘。修复：`_release_environment_lease` 补 `sqlite3.Error` 兜底；成功结果的租约经 `batch_helpers.defer_success_lease_release` 推迟到 `on_result` 持久化完成后再 `drain_deferred_leases`，三条执行分支 `finally` 兜底清空；失败立即释放。
- **优惠检测静默与预算**：`promotion_batch._probe_promotion_account` 单账号候选串行总预算封顶 `max(25, min(55, timeout*2.5))` 秒（实测此前 1 号静默 4m07s）；WPF `BackendLogPresenter` 放行 `account_promotion` 域 `proxy_attempt` 并以 `Loc` 双语渲染（不再 4 分钟面板全黑）。
- **账号批量掉号定位（受控 A/B）**：Browser302 云会话注册的 8 个号（12:40 批 3 个、14:10 批 3 个、15:38 `oliviahall` 等）在注册后数分钟至 30 分钟内全部 `401 token_revoked` / `403 account_deactivated`（邮箱 OTP 仍 200，6 个不同印度住宅出口 IP）。用同一 Proxy302 动态住宅池（`us.rrp.bestgo.work:10000`，`IN`，`pool_index=0`）、ReMail 邮箱、2FA 全绑，仅切换驱动的协议泳道对照：**3/3 成功、~63s/号、无警告、16 分钟后 AT 全部 200 存活**；Browser302 云会话 8/8 掉号、230–320s/号。结论指向 Browser302 `platform: "ai"` 云容器环境关联（固定 `group` / `navigator.platform=Win32` / 本地指纹库未真正注入云容器）与 post-2FA 重登异常，而非代理池或邮箱。已向官方输出英文/中文回信请求核查 `group` 隔离、指纹注入与 `proxyUrl` 出口/TLS 泄漏。
- **验证**：全量 Python pytest、C# `dotnet test`（895 例）、`dotnet_warning_ratchet`（0 警告）、`format_guard`、`precommit_guard` 与全部治理棘轮通过；WPF 已发布至 `dist/net10`。
