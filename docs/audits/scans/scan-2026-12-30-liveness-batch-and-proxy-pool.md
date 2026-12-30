# 2026-12-30 · 测活批次复盘 + 协议注册/支付/代理池/优惠 横向扫描

扫描对象：HEAD `c6590478` + 工作区未提交改动（liveness daemon 线程、camoucat 预加载、
fingerprint_pool 告警限频）。数据来源是**近三次账号测活的真实产物**，不是推断：

- `runtime/account_liveness_batches/83ac2447….json`（12-30 01:28，8 个账号）
- `runtime/account_liveness_batches/c9d7cebc….json`（12-30 01:47，5 个账号）
- `runtime/account_liveness_batches/a2ead47f….json`（12-30 13:59，5 个账号）
- `runtime/logs/processes/29676/sms_tool.log`（第三次批次的进程日志）
- `runtime/paypal_proxy_state.json`、`%LOCALAPPDATA%\GPTRegisterTool\config\{proxy,runtime}.json`

## 1. 三次批次的实际结果

| 批次 | 账号 | ok | 失败形态 |
| --- | ---: | ---: | --- |
| `83ac2447` | 8 | 3 | 4×`relogin_otp_failed`、1×`relogin_mailbox_transport_failed` |
| `c9d7cebc` | 5 | 0 | 2×`relogin_cooldown`、3×`relogin_otp_failed` |
| `a2ead47f` | 5 | 0 | 3×`relogin_otp_failed`、2×`relogin_concurrency_limited` |

第三次批次的日志（`runtime/logs/processes/29676/sms_tool.log`）：

```
13:51:25 开始
13:51:44 Mailbox OTP poll dispatch provider=remail     poller=poll_otp timeout=295s proxy_candidates=2
13:51:49 Mailbox OTP poll dispatch provider=icloud_url poller=poll_otp timeout=295s proxy_candidates=2
13:59:34 liveness check finished: ok=0/5 deactivated=0
13:59:34 重登跳过：并发槽已满（2 个账号）
```

**5 个账号 / 8 分 09 秒 / 0 成功。**

## 2. P0-1 · 重登把 OTP 轮询超时撑成 295 s

`sms_tool/accounts/account_recovery.py` 的 `relogin_chatgpt_email_account` 曾把调用方
的整个重登预算直接当 `otp_timeout` 传下去：

```python
otp_timeout=max(30, int(timeout or 300)),
```

而 `sms_tool/mailbox/polling.py:219` 的 provider 默认值是
`DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS = 38`。传值优先于默认值，于是 remail 邮箱也被
按 295 s 轮询（日志第 13:51:44 行），一个不会到码的邮箱空转 ~147 次
（`email_registration.otp_poll_interval = 2`），单账号预算就没了。

**已修**：新增 `_relogin_otp_timeout(mailbox, timeout)`，把 provider 默认值当上限：

```python
budget = max(30, int(timeout or 300))
ceiling = int(_default_otp_timeout_for_provider(getattr(mailbox, "provider", "")) or 0)
return min(budget, ceiling) if ceiling > 0 else budget
```

回归测试：`tests/accounts/test_account_recovery.py::test_relogin_otp_timeout_is_capped_by_the_provider_default`
与 `…_survives_a_mailbox_without_a_provider`。

## 3. P0-2 · 重登并发槽默认只有 1 个

`account_health_queue.py:121` 默认 `workers=2`，`recovery_batch.py::_heavy_lane_slots`
在 `max_workers=2` 时返回 1 —— 也就是同时只允许 1 个重登。叠加上一条（每个重登
占 300 s）之后，`recovery_batch.py:653` 的 `queue_wait` 等到超时，后面的账号一次都
没试就返回 `relogin_concurrency_limited`，还带着 `persisted: true`，看上去像"查过
了、坏了"，实际是"没查"。

**未改**：这是上一条的后果。P0-1 落地后单次重登从 ~300 s 降到 ~40 s，槽位自然够用。
若要单独加固，`recovery_state.py:617` 把 `concurrency_limited` 固化成健康标签这一处
也应一并处理（它已在 `_TRANSIENT_RELOGIN_MODES` 里，但标签仍被写死）。

## 4. P0-3 · 全死代理池每账号再全量重探一遍

`runtime/paypal_proxy_state.json` 的 `stages.account_recovery` 只有 2 个 key
（`proxy_key` 去掉 session id 后）：

```
34bb694f…  fail: 10  label http://***:***@proxy.proxy302.com:2222  last_reason proxy_scheme_detection_failed:…HTTP 502
482a2618…  fail: 11  label 同上                                     last_reason country_mismatch:IN
```

`proxy.json` 的 `pool` 有 10 条，全是 `proxy.proxy302.com:2222` 的 10 个 sticky
session。`stage_health.py:348` 在全部候选都在失败冷却期时返回空列表，
`paypal/proxy.py` 原来 `state.rank(...) or candidates` **回退到原始顺序**，于是把 10
条已知死代理全量重探；每次探测又是 3 个 geo 端点 × 最多 4 个 scheme 候选
（`paypal/proxy.py::_proxy_scheme_candidates`），单账号 `proxy_attempts` 里就出现 10
条一模一样的 502。

**已修**：`select_proxy_from_pool` 在 `rank()` 返回空时直接返回 `("", [])`，不再重探。
调用方本来就把空选择当"没有可用代理"（`commands/payment.py` →
`payment_proxy_pool_unavailable`，`account_recovery._select_recovery_proxy` → 回落到
亲和代理）。

回归测试：`tests/payment/test_payment_proxy_health.py::test_all_cooling_down_pool_fails_fast_without_reprobing`。

## 5. P1 · 同一份代理清单在 5 个地方

实测（逐条比对）只有 2 个不同取值，却有 5 个键：

| 键 | 值 |
| --- | --- |
| `proxy.pool` | A（网关 `gwbc3c…`） |
| `proxy.browser_registration_pool` | A |
| `proxy.protocol_registration_pool` | B（网关 `gwb882…`） |
| `account_health.proxies.liveness_pool` | B |
| `account_health.proxies.promotion_pool` | B |

**已做（零行为变更）**：删除 `proxy.browser_registration_pool`。`proxy/routing.py`
的 `browser_registration` 回落链（`proxy.registration` + `proxy.pool`）本来就解析出
A，`health_browser` 的兜底分支同样落到 A。改动前后用 `proxy_pool_for` 逐 lane 比对，
六个 lane 的解析结果完全一致：

```
browser_registration   A
protocol_registration  B
liveness               B
relogin                B
promotion              B
health_browser         A
```

**已做（Rust 端口合并，2026-12-30 后续）**：剩下 3 份 B 已合并到 `proxy.protocol_registration_pool`
一个所有者。

- `proxy/routing.py` 抽出 `_declared_lane_pool(config, lane)`（canonical + 别名查表，无回落链），
  并在 health 分支里、`proxy.health` 之后插入一条：非 `health_browser` 的 health lane 读
  `protocol_registration` 声明的池。
- `rust/sms-kernel-rs/src/units/proxy_routing/port.rs` 同形改写（`declared_lane_pool` + 同一处插入）。
  因为 `_NATIVE_PROXY_POOL_FOR` 非空时 Python 走原生，两边必须一致。
- `rust-anything gate rust/unit-bridge/proxy-routing-rs`：**748/748 recorded cases +
  112 fresh + 150 perturbed 全匹配**（说明改动没有动到任何已录用例的结果），
  `proxy_pool_for` 的 held-out 与 parity 测试均绿。
- 实测删除 `account_health.proxies.{liveness_pool,promotion_pool}` 后六个 lane 解析结果
  与删除前逐条相同（均为 A/B 两个集合）。

现在代理清单只剩 **2 个所有者**：`proxy.pool`（=A）与 `proxy.protocol_registration_pool`（=B）。

## 6. P1 · 4 个代理健康缓存文件

| 文件 | 所有者 |
| --- | --- |
| `runtime/paypal_proxy_state.json` | `proxy/stage_health.py::StageProxyState` |
| `runtime/registration_proxy_health.json` | `proxy/health.py::ProxyHealthTracker` |
| `runtime/phone_proxy_probe_cache.json` | `phone/phone_proxy.py` |
| `runtime/remail_proxy_health.json` | `providers/mailbox_remail.py` |

**已做**：

1. `scripts/runtime_retention.py` 的 `NEVER_DELETE` 补上 `remail_proxy_health.json`
   —— 另外三个早就在里面，只有它漏了。
2. `StageProxyState` 补上写入时清理（`_prune_stale_entries`，7 天窗口，与
   `proxy/health.py::_STALE_ROW_TTL_SECONDS` 同值）。此前它只做读时 TTL、从不删除
   条目，`paypal_proxy_state.json` 单调增长到 101 条 probe / 92 KB。

**已做（2026-12-30 后续：合并持久化实现）**：三个模块各自的原子写/锁收拢到新模块
`sms_tool/proxy/state_file.py`（`read_state_file` / `write_state_file`），
`StageProxyState`、`ProxyHealthTracker`、`phone_proxy` 的探针缓存均改走它。
副作用：phone 探针缓存原本**没有跨进程写锁**（只有进程内 `_CACHE_LOCK`），两个 worker
写同一文件会丢更新，现在补上了。

**未做（有意保留）**：四个文件本身仍分开，理由写在新模块 docstring 里：

- `registration_proxy_health.json` 与 `remail_proxy_health.json` 虽然共用
  `ProxyHealthTracker`，但两者的代理集合**不相交**（mailbox lane 跑 `127.0.0.1:7897`
  本地隧道，与注册网关 0 重叠），合文件只是把无关键放一起。
- `phone_proxy_probe_cache.json` 按**完整 sticky session 身份**做键（注释：
  “Sticky sessions on one gateway can exit through different IPs/countries”），
  而 `StageProxyState` 的 `proxy_key()` **去掉 session id**（网关级）。两种键语义
  互相矛盾，合并会改变行为，需要一份实测数据才能定谁对——本轮没有这个数据。

## 7. P2 · 清理项

| 项 | 位置 | 处理 |
| --- | --- | --- |
| 乱码字面量 `"ʧ"` | `accounts/recovery_state.py:448` | 已删（`"失"` 已覆盖） |
| `runtime/logs/processes/` 从不回收 | 938 个目录 / 250 MB | `logging_setup.process_log_dir()` 首次调用时清理 14 天未写入的目录；与 `scripts/runtime_retention.py` 的 `per-process backend logs` 规则同窗口，两侧各有一个常量，暂未互相 import（脚本不是包内模块） |
| 仓库根 `nul` | `.gitignore:122` 已忽略 | 未处理，可随时删 |

## 8. 结构债度量（ratchet 原值，非主观判断）

| 指标 | 数值 | 来源 |
| --- | --- | --- |
| 延迟导入 | 497 条 / 132 个文件（340 条跨目录） | `scripts/delayed_import_baseline.json` |
| broad-except 冻结债 | 171 个文件 | `scripts/broad_except_baseline.json` |
| 重复函数体（归一化 AST ≥400 B） | 11 组 | 本轮 AST 比对；`codex/export.py` ↔ `session/converter.py` 的 `_first_non_empty` / `base64url_json`、`geo/resolver.py` 内部 `flag` 自重复最值得合并 |
| ruff / format_guard / architecture_scan | 全绿 | 本地实跑 |

## 9. 本轮验证

- `pytest tests/accounts/test_account_recovery.py tests/payment/test_payment_proxy_health.py
  tests/config/test_runtime_retention.py tests/config/test_logging_setup.py`
  —— 153 passed / 46 subtests
- `ruff check sms_tool scripts` —— All checks passed
- `scripts/format_guard.py` —— clean（925 files）
- `scripts/architecture_scan.py` —— passed

**未跑**：全量 pytest、`dotnet test`、`cargo test`、`scripts/ci_watch.py`（未 push）、
任何联网请求。

## 9.5 第二轮：16:20 批次验证 + icloud 默认值决定

`runtime/account_liveness_batches/89f7f096….json`（12-30 16:20，5 个账号）验证了上面的修复：

```
16:15:48 Mailbox OTP poll dispatch provider=remail     timeout=38s   ← 修复前是 295s
16:16:35 Mailbox OTP poll dispatch provider=icloud_url timeout=253s
16:20:47 liveness check finished: ok=0/5
```

- remail 轮询从 295 s 降到 **38 s**（P0-1 生效）；批次从 8m09s 降到 **5m23s**，
  `relogin_concurrency_limited` 不再出现（两个账号真的尝试了重登）。
- 代理探测从 10 条降到 **1 条**且 `ok: true`（P0-3 生效）。
- 剩余 3 个账号被 **6 小时重复冷却**（`account_relogin_guard.json` 的 `cooldown_until - updated_at = 21600`）跳过，
  这是 `relogin_repeat_cooldown_seconds` 的设计行为，不是缺陷。

**第 2 项（icloud 默认值）决定：改。** 证据：

- 5 个进程日志里共 **7 次 `provider=icloud_url` 轮询**（12-26 … 12-30），每次 timeout 253–295 s，
  **没有一次出现 `Existing account OTP validate`** —— 即从未投递成功；
- 16:20 批次里一次 icloud 轮询占掉 323 s 批次中的 **253 s（78%）**。

落地：`polling.DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS = 90`（单所有者，注册与重登两条泳道一起生效），
并在 `mailbox/router.py` 重导出。90 s 取该 provider 自己的 `_otp_issued_after_grace_seconds` 默认值。
**诚实说明**：这不会让账号变成功——这批 0/5 的失败原因是 6 小时冷却 + `sentinel_issue_failed: 502` +
`session_circuit_open: http_403 retry_after=900s`，缩短轮询只省墙钟时间。

## 10. 待办（按价值排序）

1. 用真实批次验证 P0-1：单账号重登耗时应从 ~300 s 降到 ~40 s，
   `relogin_concurrency_limited` 应随之消失。（16:20 批次已验：remail 38s、批次 8m09s → 5m23s）
2. `recovery_state.py:617` 不要把 `concurrency_limited` 写成持久健康标签。
3. ~~把 3 份 B 代理清单合并成一份~~ —— 已落地（见 §5）。
4. ~~四个健康缓存实现~~ —— 持久化层已合（见 §6）；文件与键语义有意保留。
5. 键语义分歧待定：`phone_proxy` 探针缓存按 session 身份做键、
   `StageProxyState.proxy_key()` 去掉 session id。两者不可能都对，需要实测。
