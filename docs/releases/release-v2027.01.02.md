# v2027.01.02

本版聚焦三件事：**让出口失败不再连坐**（429 熔断按出口、代理健康冷却分档且只落失败出口）、
**把 wreq 传输栈真正接通**（修好建会话的 TypeError，并给它装上每账号 TLS 扩展重排），
以及**支付幂等台账的人工结账出口**（CLI + 桌面端）。

## 新增功能

- **429 熔断按出口隔离** —— `transport/backoff.py` 的注册限流熔断从进程级单值改为按出口键
  （`egress_key(proxy)`，session-token 剥离后哈希）计时，`acquire_registration_stage(stage, egress)`
  与 `RegistrationProgress.rate_limit_egress` 用账号当前出口判准入：一个出口被 429 只冻结该出口的
  worker。无出口信息或同时 3 个不同出口被限流时仍提升为全局熔断（原语义不变）。
- **支付幂等台账的人工结账出口** —— 新增 `--payment-operation list`（脱敏列出每条记录及
  `replay_blocked` / `error_code`）与 `--payment-operation resolve <id> <paid|failed>
  [--payment-operation-note …]`：`paid` 保持禁止重放，`failed` 重开重放并累加 `attempt`。
  桌面端「支付批次」窗口新增可折叠的「支付对账台账」面板：工具栏（查询 / 记录标识 / 结论下拉 /
  备注 / 结案）+ 8 列只读表格，结案前弹确认框，结案后自动刷新台账。
- **代理健康冷却分档 + 连续失败退避** —— `proxy/health.py::cooldown_seconds_for` 按错误证据分档
  （407/凭据 1800s、403/429/CF challenge 600s、超时/隧道 60s、默认 120s），第 3 次连续失败按档位
  起算、此后每次翻倍（上限 1800s）；成功即清零 `fail_streak` 与 `cooldown_until`。
- **冷却只落在失败的那个出口行** —— 聚合行（gateway 模板 / host:port）仍记成功失败计数，
  但 `cooldown_until` 只写该会话自己的精确行；一个粘性会话的 403 风暴不再冻结同网关的兄弟会话。
- **跨账本只读出口声誉** —— `payment/egress_state.py::reputation(proxy, config)` 按同一个代理
  字符串询问注册健康账本、paypal stage 账本与 UPI 出口账本，返回各账本冷却秒数与并集（凭据脱敏）；
  `scripts/proxy_census.py --proxy <url>` 直接打印。四个状态文件仍各自独立。
- **wreq 传输栈接通** —— 修掉 `WreqSession` 把 `default_headers=False` 传给
  `wreq.blocking.Client(...)` 的 TypeError（它是请求级选项，wreq 0.13.1 上直接抛错，
  等于 wreq 后端此前建不出会话）；新增 `scripts/protocol_backend_canary.py`（无账号 A/B：
  curl_cffi vs wreq，走已配置出口访问 auth 边缘并读 JA3）。
- **每账号 TLS 扩展重排覆盖 wreq** —— `transport/tls_fingerprint.py` 的同一份每账号扩展顺序
  现在双栈共用：curl_cffi 走 `CurlOpt.TLS_EXTENSION_ORDER`，wreq 走
  `TlsOptions(extension_permutation=[ExtensionType...])`（`WREQ_EXTENSION_MEMBERS` 映射）。
  实弹（tls.peet.ws，wreq 0.13.1）：预设 `6f7889b9…`、seed-a `3bff4f44…`、seed-b `d5c2800d…`、
  seed-a 复跑仍是 `3bff4f44…`，全部 HTTP 200。
- **协议后端随账号钉死** —— 注册结束时把实际使用的后端写入账号身份 `protocol_backend`，
  `bind_account_identity` 每次重新绑定（无记录则清空），`select_backend` 优先返回 `pinned`，
  避免同一账号在 curl_cffi 与 wreq 之间切换改变 ClientHello。
- **协议指纹选型可复现** —— `FingerprintPool.next(proxy, seed)` 有 seed（默认线程绑定的设备
  seed）时用加权确定性抽取，同一账号重登/重试不再换档案；无 seed 时保持加权随机。

## Rust 加速（89 units / 202 functions / 33,360 录制用例 / 1,691 gate）

- **新增 `cookie-header-rs`**（`sms-kernel-rs`）：只发射 `session_token_from_cookie`（1.7×）；
  `cookie_pairs` 实测跨边界 1.5× 慢，留纯 Python。两者现在对 Unicode 十进制数字（`٣`、`１`）
  与 `isdigit`-only 字符（`²`、带圈数字）行为一致（后者抛 `ValueError`）。
- **新增 `upi-extract-rs`**（`sms-payment-rs`）：只发射 `_upi_scrape_page_identity`（1.2×，
  300 B–18 KB 页面均 ≥1.07×）与 `_upi_collect_urls`（1.1×）；三个 payload 遍历函数在真实
  尺寸（`runtime/upi_dumps/` 中位数 305 B）下比 Python 慢，未发射。
- **扩展 `cfworker-html-rs`**：新增 `_message_recipients`（20 收件人消息上 90 µs）与
  `_emails_from_value`，并把 Python `re.I` 的 `[a-z]` 额外字符（U+0130/U+0131）写进正则。
- **退役零生产调用对象**：`cpa-classify-rs` 整单元（`classify_cpa_auth_file` 无生产调用）与
  `pp-link-helpers-rs::proxy_for_country_template`（调用方已走 `proxy.entry.retarget_region`）。
- **`proxy-screening-rs::aggregate_by_asn` 补语料**：Python/Rust 都接受 `ScreeningSample.to_dict()`
  映射形态，录制 212 例（原 16 例里 14 例只是错误路径）；同时修掉 Python 侧 ISP 平票按字符串
  哈希顺序决定的不确定性（改为 first-seen，与 Rust 一致）。
- **事实单一所有者**：`cases.jsonl`（+ `rust/unit-cases/`）拥有录制数，manifest 的 `speedup`
  拥有倍率；`test_rust_stats_consistency.py` 新增两个守卫（manifest `cases` 必须等于派生值、
  文档倍率表必须等于 manifest）。
- **`qualification-parse-rs` 复测 1.2× 保留**；`transport/http_utils.py::_extract_workspace_id`
  实测 2–13 µs，留在 Python。

## 修复问题

- **同一账号在两条传输栈之间漂移** —— 此前 curl_cffi / wreq 由 canary 采样决定，同一账号重登可能
  换栈（JA3 随之改变）；现在后端随账号身份钉死。
- **一个出口的 429 冻结整批** —— 进程级熔断改为出口键；无出口信息时仍退化为全局熔断。
- **wreq 建不出会话** —— `default_headers` 是请求级选项，构造函数传它必抛 TypeError。
- **代理健康冷却一刀切** —— 固定 120s 改为按错误证据分档 + 连续失败翻倍，成功清零。
- **粘性会话连坐** —— 冷却写到聚合行会冻结同网关兄弟会话；改为只写精确会话行（聚合行仍记计数）。
- **ISP 平票不确定** —— `max(set(isps), key=isps.count)` 的平票取决于字符串哈希顺序。

## 验证

- Python 全量 `pytest tests -q -n 4 --dist loadfile`：**7742 passed / 9 skipped**。
- C# `dotnet test tests/SmsWorkbench.Tests`：**913 passed**，0 warning。
- Rust：`cargo check --workspace`、`scripts/rust_crates_guard.py --cargo-check` 通过；
  5 个 `.pyd` 在本地重建；单单元 `rust-anything gate` 全过（含新增/扩展的 3 个单元）。
- 门禁：pre-commit 8 道、`tests/governance`、全部棘轮（delayed 525 / import-layer 714 /
  module coverage / format / function-length / kernel-boundary / lane-coupling / root-module /
  config-key / endpoints-literal / architecture）全绿；CI run `53131534947` 通过。

## 已知限制

- `registration.protocol_http_backend_canary_percent` 仍为 0：canary 提升需运营在自有出口上跑
  `scripts/protocol_backend_canary.py` 后决定（默认仍 curl_cffi）。
- 429 按出口熔断、冷却分档、跨账本声誉、后端钉死目前只有单测与离线集成测试，真实批次副作用
  仍待一次小批量实弹确认。
- `proxy-screening-rs::aggregate_by_asn` 的录制语料是构造的 dict 样本（非真实代理扫描结果）。
