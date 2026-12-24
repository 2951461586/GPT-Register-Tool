# 落地记录 — 2026-12-23 UPI 支付链接接回 + 代理池配置 + 三处重复收敛 + T5 探针

- **日期**：2026-12-23
- **HEAD**：`7f962613`（工作区含 12-23 的 `upi_link` 再注册批次）
- **范围**：`sms_tool/{pay_link,payment,upi_link,cli_parsers,commands}`、
  `sms_tool/kernel/{env_values,cookie_header}.py`、`sms_tool/session/{builder,refresh}.py`、
  `scripts/*_baseline.json`、`docs/current/*`、`requirements.txt`/`constraints.txt`
- **验证**：全量 `pytest tests -q -n 4 --dist loadfile` → **7412 passed / 9 skipped / 0 failed**
  （含 1023 subtests）；UPI 专项 `tests/payment/test_upi_*.py` → **459 passed / 1 skipped**。

---

## 1. UPI 支付链接提取接回（`native_upi` 适配器）

扫描轮（`scan-2026-12-23`）发现 12-23 的 `upi_link` 再注册只完成了「包重新入库 +
import 层基线」，**没有任何生产调用方、也没有测试**：`payment_methods.json` 里
`upi` 的 `adapter` 仍是 `extract_server`，`cla` 的 23 个 UPI 测试文件（7,326 行）在
`9dc1ce67` 退役 UPI 时被删后从未恢复，工作区还有 4 个门禁红
（`broad_except` 728>661、`bare_print`、`unused_import` 55、`lane_coupling` 6）。

本轮落地：

| 项 | 改动 |
| --- | --- |
| 路由接回 | `payment_methods.json` `upi.adapter` `extract_server` → **`native_upi`**；`pay_link/registry.py` 新增 `upi_runner` 并注册 `FunctionPaymentAdapter("native_upi", …)`，经 `upi_invocation(...)` + `_select_kwargs(kwargs, UPI_CALL_OPTIONS)` 转发（不前置出口门禁 —— 门禁在 pipeline 自身的 `_upi_assert_egress_contract` 里，在 region retarget 之后） |
| CLI 选项补齐 | `cli_parsers/paypal.py` 补回 `--wait-paid` / `--paid-timeout` / `--require-server-upi-mandate`（退役 UPI 时一起删掉，`upi_link` 的公开选项表仍声明它们）；`commands/payment_links.generate_upi_qr` 把三项透传进 `generate_payment_link` |
| 租约接线 | `payment/routing.py::PaymentRoutePlanner` 补回 `lease_owner` 参数与 `_select_proxy` 的租约过滤/占用（D4 拆 `plan` 时丢失，`payment/upi_exit_lease.py` 因此变成死码；`test_upi_exit_lease.py` 的 planner 集成断言重新变得有意义） |
| 测试恢复 | `git checkout 9dc1ce67^` 恢复 22 个 UPI 测试文件 + `tests/upi_replay.py`；恢复 `tests/payment_replay.py`（357 行，UPI 回放传输层依赖，`7269d8dd` 曾按「已退役提取器」删除）与其自测 |
| 退役掉的不恢复 | `test_upi_sentinel_bridge.py` / `test_upi_sentinel_mint_retry.py` / `test_upi_sentinel_reuse.py` —— 测的是已删除的 `upi_link/_vendor`（Node 桥）与 UPI 层自建 mint 缓存；in-process Sentinel（`sms_tool.sentinel.issue_checkout_sentinel`）已接管这两件事，新增 `tests/payment/test_upi_sentinel_headers.py`（8 例）钉新契约：`supplied_token` 直通不铸、非 live session / 无 device id 不铸、铸造异常降级 `{}`、checkout 一次 mint 得 token+SO、approve 复用 checkout 的 SO 且自身 SO 兜底 |
| 依赖声明 | `qrcode`（`upi_link/session._write_qr_png`）不在 `requirements.txt` → 补 `qrcode[pil]>=8.0` + `constraints.txt` `qrcode==8.2`（`test_dependency_guard` 通过） |

**未做**：22 个恢复文件里 3 个是 `unittest` 风格（`test_upi_extract_pure.py` 161 例含 29 处
`subTest`、`test_upi_egress_gate.py`、`tests/governance/test_upi_operations_surface.py`）。
改写成 pytest 风格要动 51 个类 + 29 个 `subTest`（pytest 无对应物，只能拆 `parametrize`，
属于会悄悄削弱断言的迁移），故按仓库惯例**在基线里留痕**而不是硬改：
`unittest_style_baseline.json` `payment` 26→28、新增 `governance: 1`（合计 127→130）。

---

## 2. UPI 代理池配置

`payment.json` 的 `protocol_payments.proxy_pools.upi_in` 已是给出的 10 行
（`<外部代理池主机>:10000:USER127595-zone-custom-region-IN:35bb64` →
`http://…@<外部代理池主机>:10000`），`payment.upi.stage_routes` 把
`auth_gate/checkout/stripe_init/payment_method/confirm/approve/poll` 七个 stage 全指到
`pool: upi_in`，`checkout_country = payment_country = target_country = IN`。
离线跑 `PaymentRoutePlanner(CFG).plan("upi")`：七个 stage 全部 `pool=upi_in`、
`country=IN`、`expected_country=IN`。

⚠ **实测提示**：10 行**完全相同**，而 `parse_proxy_pool` 会
`dict.fromkeys` 去重 ⇒ `size=1`：整条 UPI 泳道实际只有 **1 个出口**，4 并发批处理的
4 个 lane 会打同一凭据。要真正多出口，需要给凭据加各自的 sticky 后缀
（该供应商的 `-session-<id>` 形态），或把不同 `region-XX` 填进池里。

---

## 3. 三处重复实现收敛（不改行为）

| 重复 | 新所有者 | 委托方 |
| --- | --- | --- |
| env 读取（2 份） | **`sms_tool/kernel/env_values.py`**（`env_text/env_flag/env_int/env_float`） | `upi_link/env.py::{_env_str,_env_bool,_env_int,_float_env}`、`payment/upi_identity_store.py::{env_text,env_flag,env_number}` 保留名字做薄包装（patch 目标不变） |
| Cookie 解析（3 份） | **`sms_tool/kernel/cookie_header.py`**（`cookie_pairs/cookie_value/cookie_header_text/with_cookie/session_token_from_cookie/has_session_cookie`） | `payment/upi_identity.py` 六个同名函数全部委托；`session/builder._session_token_from_cookie_header` 与 `session/refresh._has_session_cookie` 的**纯 Python 回退**改为委托（Rust 单元仍是快路径，波 9 parity 6 例通过） |
| 跨进程锁（2 套） | **`kernel/cross_process_gate.cross_process_write_lock`**（唯一互斥原语） | `payment/upi_exit_lease.py` 不再靠「先读后写」的 TOCTOU：`acquire/heartbeat/release` 的读改写包在该锁里（`GateTimeoutError ⊂ TimeoutError` → 返回 `False`，保持 fail-open）；租约文件只剩 OS 锁表达不了的 TTL 心跳与持有者 id |

语义统一的取舍：`env_flag` 采用 `upi_identity_store` 那份（未知拼写回落 `default` +
中文开关），符合 `kernel/flags.py` 的「default 回答未知值」规则（旧 `upi_link._env_bool`
对未知值返回 `False`，默认开的开关会被拼错的值关掉）。
`session_token_from_cookie` 与 `has_session_cookie` 逐字对齐两个 Rust 单元
（单趟扫描、首个精确匹配即返回、chunk 按数字序、空值跳过；`has_session_cookie` 只看
`__Secure-` 前缀且必须有 `=`），`upi_identity.cookie_carries_session_token` 仍走
`session_token_from_cookie` 保持原语义。
新增 `tests/config/test_kernel_leaf_owners.py`（8 例）直接钉两个叶子。

`upi_link/env.py::_emit` 的裸 `print` 改走 `observability.operator_output.safe_print(..., file=sys.stderr)`。

### 门禁基线（全部`--update-baseline`/`--write` 并写明理由）

| 门禁 | 变化 | 理由 |
| --- | --- | --- |
| `import_layer` | 673 → **679** 边，pairs 136 → 137，delayed cross-dir 329 → 331 | 两个新 Layer-1 叶子（`payment→kernel` +2、`session→kernel` +2、`upi_link→kernel` +1）+ `upi_link→observability` +1；`tests/governance/test_import_layer_ratchet.py` 带日期理由 |
| `delayed_import` | 471 → **474** 语句 / 371 边（deferred 219 → 222） | `pay_link.registry → upi_link`、`payment.routing → upi_exit_lease`、`upi_exit_lease → cross_process_gate`，三条都在 `delayed_import_reasons.json` 写有 why |
| `broad_except` | 661 → **728**（60 文件 → 75） | UPI 包回归带来的历史 handler（`stages.py` 12、`stripe.py` 9、`session.py` 5 等）；未逐个收窄（属另一个批次的活） |
| `unused_import` | 起因为 `upi_link/pipeline.py` 55 处 F401 → **归零** | 不是死 import：它们正是 `operations.UPI_OPERATION_NAMES` 从 `pipeline.__dict__` 读取的依赖束，按 `__init__.py` 同样的手法加 `# noqa: F401` 而不是删除 |
| `bare_print` | 0 增长 | `_emit` 改 `safe_print`（139 → 138） |
| `unittest_style` | `payment` 26→28、`governance` 1 | 恢复的历史测试，见 §1 |
| `lane_coupling` | 6 → **0** | `scripts/lane_coupling_ratchet.py` 的 `PAYMENT_PREFIXES` 增 `upi_link`（它就是 UPI 支付泳道），而不是加白名单绕过 |
| `dependency_graph` | 370 模块 / 1279 边 / **0 循环** | `--write` 重生成 `docs/current/dependency-graph.md` |
| 其它 | `cli-reference.md`（新增 3 个 flag）、`architecture.md` 棘轮数字块 | `generate_cli_reference.py --write`、`refresh_doc_ratchet_numbers.py --apply` |

---

## 4. T5 候选实测（只测，不搬）

| 候选 | 实测 | 结论 |
| --- | --- | --- |
| `accounts/account_health_queue.py::process_account_health_jobs`（「批处理」形状） | 200 条 pending + 空 handler：**2258 ms**（11.3 ms/job）；cProfile 指向 `_update`（每次 `_load_unlocked` + `_write_unlocked`）—— `_update` 单独测 200 行队列 **12.5 ms/job**，`_write_unlocked` 200 行 2.6 ms，`_load_unlocked` 0.68 ms | **不搬**。热点不是 CPU 解析而是「每个 job 全量读改写一遍队列 JSON」⇒ O(N²)；Rust 化把同样的 O(N²) 搬过去不会更快。真实修法是 Python 侧批合并（一批一次读改写），留作独立立项 |
| `transport/auth_headers.py::openai_auth_headers`（每请求） | 稳态 **24.5 µs/call**（14 个 header），`openai_auth_headers_lower` 23.3 µs | **不搬**（与 12-20 的结论一致：当时测得纯组装 4.8/34.5 µs，且该函数其余成本在 `current_auth_fingerprint`/`sentinel_fingerprint` 的有状态画像）。24.5 µs 摊到一次 HTTP 请求（数百 ms）是 0.005%，属「可读性/拆分」而不是「搬 Rust」的对象 |
| `upi_link_extract`（UPI 纯提取层） | 纯提取层回归网已随 §1 恢复：`tests/payment/test_upi_extract_pure.py` **161 例 / 312 subtests** 覆盖 `_upi_extract_payment_amount` / `_upi_display_amounts` / `_upi_confirm_amounts` / `_upi_merge_qr_key` / `_upi_extract_qr_from_html` / `_upi_decode_base64url_json` 等 | **未搬，也未生成 `cases.jsonl`**。立项理由按约定写作「用差分语料固化已恢复的回归网」而不是「加速」：单次 UPI 流程只调用一两次、网络占 99%，≥1.1× e2e 门槛大概率不达标。下一步若要做，先在 `sms-payment-rs` 增 `upi_link_extract` 单元并用 `rust-anything record`（`RUST_ANYTHING_MODE=old`）录 200+ 例 |

---

## 5. 没做 / 待人工

- **未联网实跑**：`native_upi` 接回后只做了离线验证（459 个 UPI 用例 + 路由计划），
  没有一次真实 `--generate-upi-qr`，因此 `qrcode` 出图、Sentinel in-process mint、
  IN 出口实际国别都未在真流量上确认。
- **未跑** `cargo test` / `dotnet test`（本轮未改 Rust/C# 代码，只改了两处 `.cs` 测试的
  适配器期望：`tests/SmsWorkbench.Tests/PaymentMethodsTests.cs` 的 adapter 映射）。
- **未收窄** 67 个 UPI broad-except（已按仓库惯例 `--write` 留痕）。
- **未做** `account_health_queue` 的批合并重构、`upi_link_extract` 的 Rust 单元与语料录制。

---

## 6. 联网实跑 `--generate-upi-qr`（2026-12-23 18:56，号池 100% 试用号）

### 先修了两个把「实跑」挡在门外的缺口

1. **CLI 丢了账号身份**：`--generate-upi-qr` 经 `generate_payment_link` 路由后，退役前
   CLI 会传的 `--device-id` / `--session-token` 两个可选参数不再转发，pipeline 于是落回
   `uuid4()` 设备 + 合成 Cookie（`payment/upi_identity.py` 记录的 400 形状）。
   已转发；并在 `--email` 给了时从号池行取账号自己的身份
   （`commands/payment_links._upi_stored_auth_context` → `device_id` + `cookie_header`，
   函数内导入 `store.accounts`，CLI 导入面不涨）。
2. **`load_account_seed` 不带 `mailbox_*` 列** ⇒ 池里账号的 401 恢复链每一步都答
   `missing_mailbox`（`chatgpt_email_otp` / `codex_oauth_pkce` 双双失败），因为收件箱
   token 只存在 SQLite 列里、不在 session JSON 的 `mailbox` 块。补 3 个 `setdefault`
   （`mailbox_provider` / `mailbox_source` / `mailbox_token`），`test_account_seed_pure.py`
   的 `DEFAULT_KEYS` 7 → 10。修完后 `ensure_payment_access_token(email=…)` 走通 OTP 重登：
   `email-otp/send 200 → validate 200 → auth session 200`，AT（2073 字符）与 cookie
   （4727 字符）回写进库。

### 实跑证据

账号 `gardellamarline2520@outlook.com`（`可试用Plus·-100%·×1month`，AT 由上面的 JIT 重登签发）：

```
python -m sms_tool --generate-upi-qr --email <email> --at <AT> --qr-path runtime/tmp/upi_live_20261223_185632.png
```

exit **0**，`ok: true` / `status: completed` / `link_type: upi_hosted_fallback`
（结果 `runtime/tmp/upi_live_20261223_185632.json`，日志 `.log`）。逐项确认：

| 待确认项 | 实测 |
| --- | --- |
| **in-process Sentinel mint** | `[sentinel] chatgpt_checkout Sentinel ready (len=4149 so=yes)` —— 无 Node、`_vendor` 已删，`sms_tool.sentinel` 直接铸出 main + SO 令牌 |
| **100% 试用号生效** | `[stripe_init] free_trial=True due=0 coupon=none upi=True`，checkout `amount=0 currency=INR`，`payment_method_types=[card, link, upi]` |
| **IN 出口实际国别** | 出口门禁（三 stage，期望 IN）未报错即通过；另行直探 `probe_proxy(upi_in 代理, expected="IN")` → `ok=True, observed country=IN` |
| **qrcode 出图** | `qr_path: runtime/upi_qr/upi_1798023507_74e5ef13.png`，3845 字节、PNG 魔数正确（`qrcode` 依赖补进 requirements 后才可用） |
| 路由 | 7 个 stage 全 `pool=upi_in` / `country=IN`（`route_plan.stages`），`native_upi` 适配器执行 |

### 实跑的结论与遗留（不是全部绿灯）

- **没有拿到 `upi://` intent**：`upi_uri: ""`、`verification: no_instructions_url`、
  `link_verified: false`，最终是 hosted 兜底链接（`qr_data` = hosted URL，QR 也是它）。
  流水线自己在最后一步写明 `[done] no upi:// URI found, falling back to hosted URL`。
- 走到兜底的两处原因都写在日志里：`[mandate] Stage 6b: SetupIntent mandate failed via
  upi_max_1y (HTTP 400 You cannot confirm SetupIntents created by Checkout)`，随后
  `generic_decline` 换 PM 重确认一次，第二次 confirm 成功但 hosted instructions 里
  依旧没有 `upi://`。
- `[captcha] 被动 hCaptcha 失败（非致命）: BrowserType.launch: Executable doesn't exist at
  …ms-playwright\chromium_headless_shell-1223` —— 本机没装 Playwright 浏览器，被动
  hCaptcha 全程未生效（非致命，stripe_init 仍然成功）。
- 该账号的这次 Checkout **已用掉 approve**（`approval_ok: true`、`paid: false`、
  `payment_status: not_requested`）：名额没花，但同一会话的批准是 one-shot，不要拿它再跑第二次。

### 验证

`tests/{accounts,payment,governance}` **3366 + 977 passed**；全量 `pytest tests -n 4`
在 §1–§3 之后已是 7412 passed，本轮新增/修改后 `tests/governance` 全绿、
`docs_consistency_scan` 通过；门禁基线再 +1（delayed_cross_dir_edges 331 → 332）。

---

## 7. 追记（2026-12-23 晚）：能否直接拿 `upi://` + issue #44

### 7.1 create payload 探针：`oaics_`/`cpmt` 两条 rail 这条 payload 拿不到

13 次 checkout 创建（只用号池 `kimberlyking294293@outlook.com`，截断 `_stage_checkout` 之后，
**未 init / 未 confirm / 未 approve**，名额未动）：

| 变体 | 结果 |
| --- | --- |
| UPI stage 原生 body（`all_plans_pricing_modal` + `chatgptplusplan` + `plus-1-month-free` + `checkout_ui_mode=custom`） | `200`，`cs_live_*`，`checkout_ui_mode:"custom"`，`tag=custom_checkout_session`，`checkout_provider:"stripe"`，`custom_payment_methods: null` |
| `build_plan_checkout_payload` 的 web 形状（加 `checkout_source=chatgpt_web_merged` / `supports_saved_payment_link` / `checkout_appearance` / `cancel_url` / `purchase_attempt_id`） | 同上 |
| 去 promo / 加 `subscription_data.trial_period_days=30` / 省 `checkout_ui_mode` | 同上 |
| `checkout_ui_mode` = `hosted` / `embedded` / `redirect` | 同上（服务端一律回 `custom`） |
| `checkout_ui_mode` = `deferred` / `elements` | `422`：**服务端枚举现在是 `'hosted','redirect','custom','embedded'`**（仓库 `build_plan_checkout_payload` 仍只允许 custom/hosted，是个过期的约束） |
| `plan_name` = goplan / prolite / pro + 试用券 | `400 coupon_applies_to_nothing`（`plus-1-month-free` 只对 Plus 生效） |

另外 Stripe init / elements 实测：`payment_method_types: ["card","link","upi"]`、
`ordered_payment_method_types: ["upi","card","google_pay","apple_pay","link"]`，
全 payload 无 `cpmt_*`。⇒ **payload 形状换不动 rail**：Plus 试用结账永远是
`cs_live_` + `custom_checkout_session` + provider=stripe，`_stage_cpmt` / `_stage_oaics`
的触发条件（`custom_payment_methods` / `oaics_` 前缀）都不成立。而 `cs_live_` 这条线上
`upi://` 只来自 UPI AutoPay mandate 签字，Stripe 拒绝第三方 confirm Checkout 创建的
SetupIntent（见 §6），所以**该链路不能产出 `upi://`**；要真链只能配
`protocol_payments.extract_link_server`（`api_base`/`cdk` 目前皆空）或 `seashore_server`，
或在装了 Playwright chromium 的前提下做浏览器轨（本机缺浏览器二进制）。

### 7.2 issue #44（安装器删除用户整个父目录，**已修**）

`scripts/installer/Program.cs` 两处缺陷正是报告描述的形状：

1. `Install()` 把 `/DIR=` 原样当安装目录（GUI 的 Browse 也能选 `D:\ruan_jian`），不建产品子目录；
2. `WriteUninstaller()` 生成的 `Uninstall.cmd` 无条件 `Remove-Item -LiteralPath '<installDir>' -Recurse -Force`，无任何归属校验。

修复：`ResolveInstallDir` 在叶子名不等于 `GPT-Register-Tool` 时追加产品子目录（默认路径不变）；
`Install` 拒绝「已存在、非空、且没有 `.gpt-register-tool` 标记」的目录；安装时写入标记，
`Uninstall.cmd` 只在标记存在时递归删除，否则 `Write-Warning` 并什么都不删。
新测试 `tests/governance/test_installer_uninstall_guard.py`（4 例）把这三件事钉住；
`dotnet build scripts/installer/GPTRegisterToolSetup.csproj` 0 警告 0 错误；
`docs/current/runtime-packaging.md` 增「Install location and uninstall safety (issue #44)」。
