# 落地记录 — 2026-12-23 模块优化与偿债总清

- **范围**：`sms_tool/` 与 `scripts/` 的结构性优化：覆盖率、圈复杂度、≥150 行冻结函数、UPI broad-except、文档漂移、unittest 风格迁移（其中未做完的项目见文末）。
- **验证**：全量 `pytest tests -q -n 4` **7438 passed / 9 skipped / 0 failed**（1023 subtests）；`format_guard` clean；`function_length` / `broad_except` / `delayed_import` / `unused_import` / `import_layer` / `bare_print` / `docs_consistency_scan` / `module_coverage_check` / `lane_coupling` 全 OK。

## 1. 已冻结函数清零（16 → 0）

`scripts/function_length_baseline.json` 的 `functions` 清空、`total=0`；`tests/governance/test_function_length_ratchet.py` 的断言同步为 0 并将 4 个 mutation 测试改成合成 key（基线为空时不再依赖 `_largest`/`_smallest`）。分批落地：

- `commands/registration_persist.py::_persist_registration_result_core`（202L/CC 52）→ 99L + 4 helper；
- `paypal/orchestrator.auto_pay`、`browser/pool.BrowserProcessPool.session`、`cli.main`（拆出 `_bootstrap_runtime` 等，同步改 `tests/config/test_logging_setup.py` 的两处 `inspect.getsource(cli.main)`）、`cli_parsers/core.register`、`registration/batch_runner.run_batch_impl`；
- `auth_flow/otp._existing_login_otp`、`accounts/recovery_batch.refresh_local_quota_statuses`、`payment/batch.run_payment_batch`、`payment/capability.payment_method_capability_probe`、`cli._main_registration_pipeline`；
- `browser/captcha_solver.{_solve_hcaptcha,solve_recaptcha_on_page}`（同步改 `tests/payment/test_paypal_captcha_solver.py` 的行号断言 `[346,512,628]` → `[466,536,728]`）、`browser/nodriver_paypal._do_pay`（285L → 6 个 step helper）、`session/converter.convert_session`（278L → `_extract_session_identity` / `_extract_session_fields` / `_build_session_payloads` / `_build_codex_manager_payloads`）；
- `scripts/registration_ab._rule`（192L → 72L，7 条标准规则收敛到 `_rule_rate_with_guard` 驱动表，保留 `p0-1`/`p1-3` 两条独有规则；保留 `favor_prime_with_red_flag` 分支）。

## 2. CC 热点全部拆分（7/7）

| 函数 | 前 → 后 |
| --- | --- |
| `payment/protocol_codec/checkout.classify_stripe_outcome` | CC 72 → 9（20,000 例随机差分 0 差异） |
| `payment/protocol_codec/elements.project_elements_context` | CC 48 → 11（20,000 例随机差分 0 差异） |
| `registration/progress.RegistrationProgress.persist` | CC 49 → 23 |
| `session/builder.build_session_file` | CC 48 → 25（4,000 例随机差分 0 差异） |
| `registration_drivers/browser_flow/session._session_payload` | CC 50 → 19 |
| `payment/protocol_pay_custom.CustomCheckoutProtocolClient.run` | CC 48 → 30 |
| `commands/registration_persist._persist_registration_result_core` | CC 52 → 14 |

## 3. 其它落地

- **`account_health_queue` O(N²) 写**：`_update_many` + 每 16 job 一次 `_flush`；200 行队列 2258 ms → 236 ms（9.6×）；2 例新测试固定写入次数。
- **`desktop/read.py` 逐行组装**：去掉 `dict.setdefault` 的每行重复 `_identity_payload`（3940→1970 次），`Path` 解析改慢路径；1970 行 warm 列表读 283–310 ms → 249 ms。
- **覆盖率最差文件**：`commands/payment_links.py` 36.7% → 99%（新增 `tests/payment/test_payment_link_commands.py` 17 例）。
- **UPI broad_except**：按真实可抛异常收窄 14 处（`ImportError` / `(TypeError, ValueError)` / `(OSError, ValueError)` 等），预算 728 → **714**；`upi_link` 内 broad handler 58 → 45（剩余 45 个都是网络/浏览器/Stripe 调用边界）。
- **文档漂移**：`docs/current/rust-acceleration.md` 的 90 units → 88 units；`payment/upi_identity_store.py` 文档串指向 `upi_billing.py`/`upi_fingerprint.py`。注意 cases 数 **32,252 是正确值**（`test_rust_stats_consistency` 用 `json.loads` 逐行解析，不是 `splitlines()`；后者把 JSON 字符串里的 `\u2028` 当换行，误报 32,433）。
- **UPI 接回 + 联网实跑 + issue #44**：见 `landing-2026-12-23-upi-reland-lock-convergence.md`；`tests/governance/test_installer_uninstall_guard.py`（4 例）钉住安装目录子进程与卸载归属标记。

## 3b. 同轮后续第三批（6 部分 / 9 部分）

- **`stages.py` 文件级拆分**：`sms_tool/upi_link/stages.py` **1567L → 886L**，拆出 3 个自包含同级模块（函数体逐字搬迁）：
  - `gate_stages.py`（192L）：`_stage_pre_exit` / `_upi_read_zero_cache` / `_upi_precheckout_gate` / `_stage_free_trial`；
  - `tax_stages.py`（147L）：`_stage_tax_customer` / `_stage_repeat_tax`；
  - `redirect_stage.py`（394L）：`_absorb_mandate` / `_stage_mandate` / `_redirect_resubmit_with_fresh_pm` / `_redirect_absorb` / `_redirect_second_confirm` / `_stage_redirect` / `_stage_verify`。
  `stages.py` 以显式 `name as name` 再导出这些名字，`_STAGES` 元组与测试里的 `S._stage_*` 访问保持不变；`test_upi_local_mandate.pipeline_source()` 跟随搬到 `redirect_stage.py`。新文件在 `upi_link/` 内，目录图 glob 自动认领，`module_coverage_check` 0 未认领；`import_layer` 模块级边 679 → 682（ordered_pairs 137 不变，理由已写进 `test_import_layer_ratchet.py`）。
- **UPI broad_except 再收窄 6 处**：`response.json()` × 3 → `(ValueError, TypeError)`，`headers.get(...)` × 2 → `(AttributeError, TypeError)`；预算 **714 → 707**，`upi_link` 内 broad handler 从 58 降到 **38**（拆文件后按新文件重冻基线）。其余 38 个都是网络/Playwright 传输调用且测试假客户端常以 `RuntimeError` 模拟故障，不宜再盲目收窄为 `TRANSPORT_ERRORS`。
- **unittest 迁移（130 → 115）**：先写一个保守 AST-span 转换器（只处理无 `subTest`/`super`/`setUpClass` 的独立类，`self.assert*` → 裸 `assert`、`assertRaises` → `pytest.raises`、`setUp` → `setup_method`、非 `Test` 前缀类改名并验证无外部名字引用），逐个文件跑「迁移前后 pytest 收集数完全一致 + 全量通过 + 无残留 `self.assert`」才保留，未通过的一律回滚（29 个候选中保留 15 个：`accounts` 7、`config` 1、`mailbox` 5、`proxy` 2）。15 个文件经 `pyright` CLI 检查 0 error / 0 warning，`ruff` F401/F821 干净。`unittest_style_baseline.json` 已下调到 **115**（accounts 9、config 6、governance 1、mailbox 7、payment 28、proxy 5、registration 47、workbench 12）。全量 `pytest tests -q -n 4` 仍是 **7512 passed / 9 skipped / 0 failed**（用例总数一例未丢），12 个门禁全 OK。

## 3c. 同轮后续第四批（6 最后一块 stripe 拆分 + 9 第二批）

- **`stripe.py` 文件级拆分**：`sms_tool/upi_link/stripe.py` **1208L → 322L**（保留 init/PM 创建/403 降级 transport 与全部再导出），拆出 3 个自包含同级模块（函数体逐字搬迁，依赖闭包自包含、模块依赖单向 DAG）：
  - `stripe_payloads.py`（~495L）：`elements_session_params` / `build_init_body` / `passive_captcha_*` / `build_confirm_body` / `build_ctx` / `rebuild_ctx` / `build_confirmation_token_body` 等；
  - `stripe_poll.py`（288L）：`payment_page_summary` / `format_summary` / `*_intent_redirect_url` / `needs_setup_recover` / `poll_payment_page` / `should_retry_second_confirm`；
  - `stripe_mandate.py`（~175L）：`local_mandate_amount` / `local_mandate_variants` / `flatten_stripe_params` / `confirm_local_mandate`。
  `stripe.py` 以 `name as name` 再导出全部拆出函数，`pipeline.py` / `flows.py` / `sentinel.py` / `__init__.py` / 测试的 `from .stripe import ...` 与 `S._upi_*` 全部不变。`import_layer` 模块级边 682 → 687（`ordered_pairs` 137 不变，理由已写进 `test_import_layer_ratchet.py`）；`delayed_import` 总数不变（475 语句 / 372 边），仅 `browser.captcha_solver` 的 `[provider]` 懒加载边随代码从 `stripe.py` 移到 `stripe_payloads.py`；`broad_except` 预算不变（707）。
- **unittest 迁移第二批（115 → 84，两轮合计 130 → 84，共 46 个文件）**：第二批对剩余无 `subTest`/`addCleanup`/`skipTest`/`super`/`setUpClass` 的干净 tracked 文件扩展支持 `assertDictEqual`/`assertAlmostEqual`/`assertRegex`/`assertRaises` 等后逐个试转，同样按「收集用例数前后完全一致 + 单文件 pytest 全过 + 无残留 `self.assert`/`unittest.TestCase`」验收，失败即回滚原文。本轮保留 31 个文件（`payment` 11、`registration` 14、`workbench` 6 等），经 ruff F401/F821 与 pyright 检查 0 error；`unittest_style_baseline.json` 降到 **84**（accounts 9、config 6、governance 1、mailbox 7、payment 17、proxy 5、registration 33、workbench 6）。全量 `pytest tests -q -n 4` 依旧 **7512 passed / 9 skipped / 0 failed**（总数零减少）。
- **Item 7 补充实证（为什么必须单独做）**：`.github/workflows/ci.yml:105` 的 `python -m pytest -q -n 4 --dist loadfile --cov=sms_tool` 与 `:156` 的 `cargo test --manifest-path native/proxy_pool_rs/Cargo.toml` 在**两个不同的 job**里；Python pytest job 根本不编译/运行 Rust cargo，CI 跑代理桥测试时 `proxy-pool-rs.exe` 不存在，`engine=auto` 100% 走 Python relay。因此删 Python relay 不只是改几行 YAML，而是给 Python 测试 job 加 Rust 工具链 + 完整编译步骤（每次 CI 多花几分钟编译 native-tls/tokio），并删 `test_proxy_pool.py`（1308 行）、改 `start_proxy_pool.py` 顶层 `proxy.pool` 依赖、改 `LocalProxyBridge` 的 `engine` 契约与 `open_browser_proxy_bridge`/`proxy_for_browser` 的所有 Python 回退测试。未在本机验证 CI 新 job 前不做。

## 4. 未做（明确遗留）

- ~~覆盖率 9 个文件~~ **已于 2026-12-23 同轮后续全部补全**（全量 `pytest tests -n 4 --cov=sms_tool` 实测，9 个新测试文件共 105 例，全 pytest 风格、0 未用 import、pyright 0 错）：

| 文件 | 前 → 后 |
| --- | --- |
| `payment/capability_browser.py` | 45.5% → **97.9%** |
| `accounts/account_email_change.py` | 48.3% → **97.9%** |
| `providers/mailbox_gmail.py` | 49.9% → **86.7%** |
| `doctor.py` | 50.7% → **91.9%** |
| `mailbox_vocab/mail_otp.py` | 52.8% → **94.3%** |
| `codex/export.py` | 53.2% → **97.4%** |
| `registration_drivers/browser_session.py` | 54.2% → **75.9%** |
| `paypal/reverse.py` | 54.9% → **78.9%** |
| `upi_link/stages.py` | 58.6% → **80.7%** |

  全仓总覆盖率 **82% → 84%**（55,112 语句）。补全后全量 `pytest tests -q -n 4` **7512 passed / 9 skipped / 0 failed**，13 个 ratchet/check 全 OK。
- 38 个网络/Playwright 边界 broad handler 保留 broad（测试假客户端以 RuntimeError 模拟传输故障，不宜收窄成 TRANSPORT_ERRORS）。
- `proxy/pool.py` 1072 + `bridge.py` relay 半未删。
- 剩余 84 个 unittest 文件未迁（含 `subTest`/继承/`super`/`setUpClass` 等，需逐个手工拆成 `pytest.mark.parametrize` 或 fixture）。
- `desktop_read_batch` Rust 批处理组装未开始（Python 侧已完成 249 ms）。

## 3d. 2026-12-24 收尾轮（Item 7 已落地；Item 10 原型实测不落地）

- **Item 7（Python proxy relay 删除）已落地并在 CI 全绿**（提交 `27f3c2a6`，CI run `51486379317` `test` + `secrets` success）：
  - 删除 Python SOCKS5 池服务端模块 `proxy/pool`（原 1,072 行）及其 1,308 行直接单测，改写为 `tests/proxy/test_proxy_pool_script.py`（pytest 风格，只测存活的 `start_proxy_pool` 配置/payload 助手与原生二进制 `/stats` 存活检查）。
  - 本地桥模块 `sms_tool/proxy/bridge.py` **1165 → 633 行**：删去全部 asyncio 中继/上游握手/双跳 Python 转发方法（`_on_client`/`_handle_client`/`_relay`/`_connect_http_upstream` 等），`LocalProxyBridge` 同步与异步生命周期（`async_start`/`async_stop` 走 `asyncio.to_thread`）均只驱动 `proxy-pool-rs` 子进程。缺二进制时明确抛 `RuntimeError` 并给出 `cargo build --release` 命令；兼容值 `engine="python"` / `GPT_PROXY_BRIDGE_ENGINE=python` 归一为 `auto`（原生）；`ProtocolProxyPoolBridge` 同步去掉 `engine="python"` 分支；`scripts/start_proxy_pool.py` `--engine` 只保留 `auto|rust`，本地 `_Upstream` 数据类替代被删模块导入。
  - CI 前置条件已补齐并实测通过：在 `test` job 的 `pytest --collect-only` 之前加 `cargo build --release --manifest-path native/proxy_pool_rs/Cargo.toml`（原先 pytest 在 105 行跑、crate 的 `cargo test` 在 156 行跑，导致跑 pytest 时根本没有 `proxy-pool-rs.exe`；同 job 后续的 `cargo test` 复用该 build 产物）。CI 带原生二进制跑全量 pytest 首次全绿。
  - 棘轮同步：broad_except **707 → 691**（silent **69 → 64**），unittest 文件基线 **84 → 82**（删旧池测试 + 桥测试转 pytest）。本地全量 pytest **7429 passed / 9 skipped**。
- **Item 10（`desktop_read_batch` Rust 批组装）结论：按实测决定不落地**。本轮完整写出了 Rust `_record_payload_batch` 原型（`include_session=False` 列读路径，含 `_bundle_from_columns`/`promotion_marker_is_stale`/`_identity_payload`/`account_identity`/`_canonical_fingerprint_key` 精确移植，直接操作 `PyDict` 保留原值类型）并重新编译了 `_native.pyd`：
  - **正确性已验证**：本地真实 1,970 行差分 **0 不一致**，外加 10,000 行覆盖全部指纹画像后缀、`proxy_affinity` 异常形态、stale promotion 时间戳、trial eligible 边界的随机模糊测试 **0 不一致**。
  - **性能实测无收益（因此未合入、原型已回滚）**：1970 行 warm `read_accounts(include_session=False)` 分阶段中位数为：`list_account_records` SQLite 读取 **~141 ms**、`_warm_desktop_read_caches` **~21.5 ms**、纯 Python `_record_payload` 行组装 **~30.8 ms**、Rust 原型批组装 **~31.3–32.7 ms**（比值 1.0×，甚至略慢）；端到端 total 原生 **203.1 ms** vs 纯 Python **196.1 ms**（同进程交错测量）。原因是组装主要耗时在创建 ~10 万个 Python dict 键值槽位（`PyDict_SetItem` 边界开销与 CPython 本身相同），且本机 session 文件状态走列物化与缓存后 Python 组装本就只有 ~31 ms。再维护 41 列名 + 24 指纹名双份常量、录制 cases 与六份文档计数却换不来加速，违反 ponytail 原则。
  - 后续若要继续压桌面列表读耗时，应针对 **SQLite 列读取/物化 `list_account_records`（~141 ms）** 或 `identity` 字段懒加载/精简返回列做优化，而不是逐行 dict 组装。
- **依赖与 PR 处理**：`.venv` 的 `curl_cffi` 实测已是 `0.17.1`（与 `constraints.txt` 一致）；`runtime/python` 内嵌 Python 3.12 运行时的 `curl_cffi` 原为 `0.16.0`，已升级到 `0.17.1`。远端 PR #43（文档交叉引用）将其有效指引吸收进 `paypal-zero-due-link.md` 后关闭；PR #45（dependabot 捆绑升级 `wreq` 0.13.1 默认开系统代理 + `ruff` 0.17.7 钉死变更）已带理由关闭。
