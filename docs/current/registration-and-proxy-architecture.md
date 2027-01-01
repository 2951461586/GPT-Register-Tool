# 注册与代理运行时架构深读

> 本篇是 [`architecture.md`](../architecture.md)（模块职责 / 边界视角）的**互补文档**，从**运行时控制流 + 代码定位**角度，拆解两个被频繁触及却没有被串成一条线的子系统：
>
> 1. **注册路径**（协议注册 vs 无头浏览器注册）
> 2. **代理池**（三元隔离 + 单一范式解析 + 动态轮换）
>
> 行号基于 2026-08-29 的代码快照，随重构可能漂移；以函数/类名检索为准。
>
> **Scope.** 本篇只负责运行时控制流与代理/指纹的**组合视角**：阶段顺序见
> [registration-architecture.md](registration-architecture.md)，端点与请求体见
> [protocol-registration.md](protocol-registration.md)，失败处置见
> [registration-recovery.md](registration-recovery.md)。

---

## 0. 模块地图

| 关注点 | 模块 | 角色 |
| --- | --- | --- |
| 驱动枚举 / 归一化 | `sms_tool/registration_drivers/base.py` | 区分 protocol 与 browser 两类注册入口 |
| 指纹 + 鉴权头 | `sms_tool/transport/auth_headers.py` | 确定性指纹 + `oai-*` 头注入 |
| 反爬 Token | `sms_tool/registration/sentinel_tokens.py` + `sms_tool/sentinel/` | 进程内纯 Rust Sentinel VM（`native/sentinel_vm/`，零 Node.js 依赖）+ 缓存 + DID 一致性 |
| 预检 + 协议纠正 | `sms_tool/registration/preflight.py` | 边界探活 + socks5↔http 纠错 |
| 注册入口 | `sms_tool/registration/orchestrator.py` | 入口分派（`run_email` / `run_batch`）+ 驱动/配置选择 + 按调用绑定 `RegistrationOperations`；阶段顺序在 `handlers.py` |
| 代理单一范式 | `sms_tool/proxy/entry.py` | 解析 / 重建凭据 / 地区重定 / 会话轮换 |
| 代理路由 | `sms_tool/proxy/routing.py` | 按 lane 选池 + 单向回退 |
| 指纹池（协议路径） | `sms_tool/transport/fingerprint_pool.py` | `ProtocolEnvironmentProfile` + `FingerprintPool` 单例 |
| 指纹池（浏览器路径） | `sms_tool/browser/fingerprint_pool.py` | 7 硬件档案 + 出口地理对齐（5 个浏览器驱动共享，browser302 跳过本地进程池） |
| 浏览器进程池 | `sms_tool/browser/pool.py` | 常驻进程池（支持池化的浏览器驱动共享，非每驱动独立） |
| 桌面调用 | `sms_tool/desktop/ipc.py` + `SmsWorkbench/` | v2 IPC 信封，Python 子进程执行 |

---

## 1. 注册双路径：protocol vs browser

注册入口由 `RegistrationDriver` 枚举驱动（`registration_drivers/base.py:23`）：

```python
class RegistrationDriver(str, Enum):
    PROTOCOL = "protocol"  # 默认：curl_cffi HTTP 直登
    PLAYWRIGHT = "playwright"
    CAMOUCAT = "camoucat"
    CLOAK = "cloak"
    ROXY = "roxy"
```

> `adspower` 已于 2026-09-09 移除（前后端模块、配置、CLI/UI 选项同步删除）。
> 现存 5 个浏览器驱动：playwright / camoucat / cloak / roxy / browser302。

关键切分在 `BROWSER_REGISTRATION_DRIVERS`（`kernel/driver_env.py:124`）—— 除 `protocol` 之外的全部成员。
`normalize_registration_driver()`（`kernel/driver_env.py:133`）负责把 `None` / 字符串 / 配置值归一化，**默认落回 `protocol`**。

### 两条路径的异同

| 维度 | `protocol` | `browser_*`（playwright/camoucat/…） |
| --- | --- | --- |
| 执行体 | curl_cffi HTTP 直登 | 无头浏览器驱动完成 signup |
| 指纹/鉴权头 | `sentinel_fingerprint()` + `openai_auth_headers()` | **同一套**，注入到浏览器上下文 |
| Sentinel 事务 | 独立事务 + 独立 `oai-did` | 独立事务 + 独立 `oai-did` |
| 异常处理 | 标准网络/鉴权重试 | `BrowserRegistrationError`（`registration_drivers/base.py:30`）封装浏览器层错误 |

**核心结论**：两条路径在「指纹 → 鉴权头 → Sentinel Token → AT 探活 → 持久化」这条主干上**完全共用**，差异只在最前端的 signup 执行方式。这意味着无论走哪条路，反关联与反爬强度是一致的，不存在「浏览器路径更稳」或「协议路径更弱」的本质区别——强弱由指纹/头/Sentinel 一致性决定，而非驱动选择。

> 这也解释了为什么 `registration/orchestrator.py` 是**入口模块**（解析运行配置、选择驱动、`run_email` / `run_batch` 分派、按调用绑定 `RegistrationOperations`，并把 helper 对外暴露）：阶段顺序与阶段实现被拆到 `registration/handlers.py` 与同目录的 stage 模块（`otp_stages.py`、`account_stages.py`、`sentinel_stages.py`、`edge_challenge.py`、`resume.py`、`finalize.py`），以及更底层的 `auth_flow / account_creation / otp_strategy / mailbox / session_builder / storage`。不要把它理解为“纯 re-export 门面”——依赖绑定本身就在这里。

---

## 2. 指纹与鉴权头（Fingerprint & Auth Headers）

`sms_tool/transport/auth_headers.py` 是「每个账号看起来像同一台稳定设备」的事实来源。

- **设备档案**：`AUTH_FINGERPRINT_PROFILES`（`transport/auth_headers.py:81`）覆盖 Chrome 124–154、Firefox 133–155、Safari 17–27（含 iOS）的 UA / 平台 / 渲染器组合；表的上限跟随已安装的 curl_cffi preset（0.17.1），`chrome150` 与 `chrome154` 是两个 macOS Chrome 档位。
- **确定性指纹**：`sentinel_fingerprint()`（`transport/auth_headers.py:595`）按账号 `device_id` **确定性派生** screen / CPU / 内存 / `time_origin`，使得同一账号每次注册拿到一致指纹，不同账号彼此不关联（防关联）。
- **鉴权头注入**：`openai_auth_headers()`（`transport/auth_headers.py:754`）注入 `oai-device-id`、`oai-session-id`、`sec-ch-ua*`、`sec-ch-ua-platform`、`Datadog` trace 等；`family` 分为 `nextauth` / `auth` / `chatgpt` 三族，三族**共享**同一 DID、稳定的 session logging id、flow invocation id、UA、client hints、GeoIP 派生的 locale/timezone。
- **一致性强约束**（见 `architecture.md` 的 *Registration Protocol Consistency*）：进程内纯 Rust Sentinel VM（`native/sentinel_vm/`）消费**同一指纹**，为 `username_password_create` / `authorize_continue` / `oauth_create_account` 分别产出 token；token payload id、`oai-did` cookie、auth header **必须匹配**。提取失败**fail closed**——绝不使用纯 HTTP 的 PoW fallback。

- **TLS ClientHello 每账号唯一化**（2026-11-11）：`sms_tool/transport/tls_fingerprint.py` 按账号 device seed **确定性打乱** profile 自己那份扩展**顺序**（不改集合），经 `CurlOpt.TLS_EXTENSION_ORDER` 装到 session 上。此前 4 个 Firefox profile 共用同一个 `ja3_hash`（`6f7889b9…`），占指纹池 50% 权重；Chrome/Edge preset 本就逐握手随机打乱（日志与结果显式标记 `native-per-handshake`），Safari 的列表重排会被 BoringSSL 拒绝（`curl: (35) Invalid TLS extensions`，显式标记 `static-preset`），因此只有 Firefox 家族走 `ext-order=rotated (seed)` 覆盖。HTTP/2（Akamai）**故意不动**：preset 是 curl-impersonate native target，`extra_fp` 改不了它的 SETTINGS。配置：`registration.tls_fingerprint`；证据：`scripts/tls_fingerprint_probe.py`。
- **平台化硬件档位 + 一致性校验**（2026-11-11）：`_device_profile(seed, platform_class)` 改为按平台类查表（Windows / macOS / iOS），缓存键含平台类，iOS 不再报 1920×1080 桌面屏；`auth_headers.validate_protocol_fingerprint()` 断言平台↔UA、触点↔平台、屏幕↔平台区间、locale↔Accept-Language、时区↔偏移，`identity_stages` 只记日志不中断。详见 [protocol-registration.md](protocol-registration.md) 的 *Device fingerprint consistency*。
- **`timezoneName` 走 OS 标签**：Sentinel profile 带 `timezone_name`（`geo.profiles.WINDOWS_TIMEZONE_BY_IANA`，与浏览器 lane 同源），`_requirements_token` 也用同一标签，两个 token 生成器不再各说各话（`(JST)` vs `(Asia/Tokyo)`）。
- **requirements token 与 SDK 逐字段对齐 + 单一权威委托**（2026-11-12 / 2026-12-08）：`client._requirements_token` 现默认委托给 `native/sentinel_vm/`（`sentinel_vm.dll` FFI `RequirementsToken`）统一生成 `sdk.js getConfig()` 25 元组（Python 组装仅作 DLL 未加载时的离线回退），消除 Python 与 Rust 双份事实漂移：`[10]/[11]/[12]` 按 device seed 从 `sentinel/surface.py` 抽样；`[2]`/`[24]` 按引擎家族门控；`[13]/[17]` 由同一个 `performance.timeOrigin` 推导并作为 `pageTimeOrigin` 传给 runner。`Accept-Encoding` 同步按引擎门控（`zstd`：Chrome 123+/Firefox 126+，Safari 26.3 起）。门禁：`tests/registration/test_sentinel_proof_parity.py`。

> 实战含义：调注册相关代码时，**不要**单独改某一处 `oai-*` 头或指纹，必须走 `auth_headers` 统一出口，否则 DID/Header/Cookie 三者错位会直接被风控。

---

## 3. Sentinel 反爬（Anti-bot）

Sentinel 不是纯 Python 简化实现，而是通过进程内纯 Rust `cdylib`（`native/sentinel_vm/`，编译产出 `sms_tool/sentinel/runtime/sentinel_vm.dll`，零 Node.js 依赖）执行完整 PoW / Turnstile `dx` / Session Observer `so` 证明（纯 Python 只在 native 加载失败时兜底：`sentinel/pow.py::forge_token` 能独立拼出完整 token，但仅限 challenge 不要求 `dx` / `so` 的情形，否则保留原生失败）：

- 后端选择：环境变量 `OPENAI_SENTINEL_BACKEND`（在 `sms_tool/sentinel/client.py:59` 读取，默认 `node_runner`），对应 `config.example.json` 的 `sentinel_backend: "node_runner"`（保留历史配置名，实际经 `sms_tool/sentinel/native_ffi.py` / `runner.py` 走进程内 Rust FFI，SHA-256 由 `sms_tool/sentinel/bundle.py` 与 `scripts/sentinel_asset_guard.py` 锁定）。
- **线程安全缓存**：`_get_cached_sentinel()`（`registration/sentinel_tokens.py:75`）/ `_save_sentinel_cache()`（`registration/sentinel_tokens.py:93`）带锁，调用方保留 single-flight 填充语义。
- **DID 一致性**：`_sentinel_device_id()`（`registration/sentinel_tokens.py:829`）+ `assert_sentinel_device_id()`（`registration/sentinel_tokens.py:182`）保证同一账号的 Sentinel DID 恒定；跨账号绝不共享。
- **并发边界**：每个账号独立 Sentinel 事务与 `oai-did`，batch worker 不把 token 回写共享池；`sentinel_max_concurrency` 默认 2（上限 4）。`tests/registration/test_sentinel_runner.py` 已验证 Rust FFI runner 可**离线**执行。

---

## 4. 注册成功判定：AT HTTP 200 稳定探活

账号「活着」的边界只有一个：**持久化的 Access Token + 结论性 HTTP 200 探活**。

- `registration_outcome._probe_registration_access_token`（经 `registration/orchestrator.py` 门面暴露）做**多轮稳定性探测**，`--target-at200` 即以稳定 200 成功数作为目标；`registration/warmup.py` 复用该热连接顺带完成 `accounts/check`、Plus 与 Team `check_coupon` 预取（经 `AccountSessionModel.safe_snapshot()` 写入 `accounts.raw_json` 供入库后零网络开销复用）及单模板旋转池的 `cdn-cgi/trace` 真实 `exit_ip` 回填，且单账号成功落库仅向 `registration_audit` 写一行 `active` 记录。
- **可恢复检查点**：post-create AT 探测前写原子 checkpoint，transport-unknown 的探测可 resume，不会重放账号创建。
- 每个账号保留一个 proxy-bound HTTP session；只有被归类为网络/鉴权态的重试才会新建 session 并换新鲜代理出口。
- **浏览器 TOTP 激活后的 AT 刷新（全链路云页面内完成）**：激活 MFA 会使激活前签发的 OAuth AT 被服务端吊销（401 `token_revoked`），而旧 NextAuth Cookie 读 `/api/auth/session` 只会回显缓存的旧 token。因此浏览器流程在 `totp_enroll` 拿到非空 `totp_secret` 后，先在邮箱做 pre-OTP baseline snapshot（避免 Remail 的 90s issuer grace 把注册阶段旧 OTP 当成登录码），再在已连接的云浏览器内清 Cookie、重新进入登录页并完成邮箱 OTP + TOTP 验证，通过页面内 `fetch('/api/auth/session')` 拉取新 AT，并在页内 `backend-api` 实测 HTTP 200；拒绝与旧 AT 相同的回显。整条重新登录不再走本机 `curl`/`relogin_chatgpt_email_account`。验证通过才整套覆盖 `access_token` / `auth_session` / `cookie_header`；失败不影响注册成功结果，仅在 `registration_warning` 追加 `twofa_post_token_refresh_failed` 并记录 token-free 页面诊断。
- `http_client` 持有每会话 403/429 熔断；HTTP 429 单独归类为 `rate_limit`，不立即重试，首个 429 打开进程内认证流冷却电路，阻止同批次等待账号继续冲击上游。

---

## 5. 代理三元隔离（Proxy Three-lane Isolation）

代理按用途分 lane；只有文档化的兼容回退允许跨 lane 候选（详见
`architecture.md` 的 *Proxy Routing Boundary*）：

| Lane | 用途 | 出口来源 |
| --- | --- | --- |
| ① 注册代理 | 注册 worker（全部 5 驱动：1 协议 + 4 浏览器） | `proxy.registration` + `proxy.pool`（以本机 `%LOCALAPPDATA%\GPTRegisterTool\config\proxy.json` 为准，支持各供应商动态 sticky session 模板） |
| ② 邮箱/OTP 代理 | OTP 轮询收件 | `mailbox_proxy` / `mailbox_proxy_pool` 优先；`email_registration.mailbox_proxy_fallback_to_operation_proxy=true` 时把本次 operation proxy 追加为故障回退 |
| ③ 协议支付代理 | Checkout/Approve | **随用户选择的 checkout/approve 出口动态选择**：取 `protocol_payments.methods.<method>.checkout_proxy_pool` / `approve_proxy_pool` 持有的候选池（如 IPWO US/JP/GB），**非固定 JP/US/GB 混用** |

- **按 lane 选池**：`proxy_pool_for()`（`proxy/routing.py:153`）返回 lane 专属池 + 单向回退。已知 lane：`browser_registration`、`protocol_registration`、`liveness`、`promotion`、`health_browser`。
- **统一操作代理候选**：`select_operation_proxy()`（`proxy/routing.py:342`）按显式输入、可选 registration affinity、operation pool 和文档化回退取首项，并保留非敏感来源标签。
- **统一读面 / 可选单一声明点**：`proxy/registry.py` 是三条 lane 的唯一 façade（`resolve` / `census`，凭据永不输出），提供 `scripts/proxy_census.py` 一键普查。可选段 `proxy.lanes` 存在时对匹配 lane **权威**，缺省则完全走旧键；三条实路径（`proxy_pool_for`、`mailbox._mailbox_proxy_candidates`、`PaymentRoutePlanner._named_pools`）均已接通。详见 `PROXY_GUIDE.md` 的 *Unified Proxy Registry*。
- **桌面端转发也先读 lane**：`WorkbenchSettingsResolver.GetRegistrationProxyPool` / `GetRegistrationProxy` 先读 `proxy.lanes.<lane>`（`registration.driver` 为 `protocol` 或空 → `protocol_registration`，否则 `browser_registration`），无 lane 时才回退 `proxy.registration` + `proxy.pool`。非空 `--proxy-pool` 会压掉后端的 lane 解析（`cli_dispatch.proxy_pool_values`），旧实现只读旧键，所以只改 lane 的编辑对 UI 批次不可见（2026-12-16 修复）。

> 实战含义：本地用 Clash/代理软件把 `127.0.0.1:7897` 作为 OTP 收件专用出口，注册与支付各走独立上游；不要把同一个 session 出口同时喂给注册和健康探测。

---

## 6. ProxyEntry 单一范式与动态轮换

代理字符串操作**只有一个权威来源**：`sms_tool/proxy/entry.py`。`phone_proxy` 与 `paypal_proxy` 的 `refresh_proxy_sid` / `match_proxy_region` / `retarget_proxy_country` 等都是**薄封装**，归一化后委托给 `proxy_entry`，保证同一供应商代理在不同流程中轮换方式完全一致。

- **单一模型**：`ProxyEntry` frozen dataclass（`proxy/entry.py:100`）—— 全项目的规范代理表示。
- **六形式解析**：`parse_proxy()`（`proxy/entry.py:161`）处理 6 种代理 URL 写法。
- **重建 / 重定 / 轮换**：
  - `rebuild_proxy_credentials()`（`proxy/entry.py:567`）
  - `retarget_region()`（`proxy/entry.py:588`）—— 重定出口地区
  - `rotate_session()`（`proxy/entry.py:636`）—— 刷新 sticky session id
- **供应商模板**：
  - **Cliproxy**：username `region-XX` + `-sid-<id>-t-<n>`
  - **9http / 9proxy**：username `geo-XX` + `-sid-<id>-ttl-<n>`。地区标签是 `geo` 而非 `region`，`_INFER_USER_REGION_RE` / `_USER_REGION_RE` 同时接受两种拼写；**重定地区时保留原标签**，否则 `geo-VN` 会被改写成供应商不认的 `region-US`。
  - **IPWO**：`custom_zone_XX`
  - **rola**：username `..._<sid>-country-XX`。地区标签是 `country`，`_REGION_TAG` 必须包含它，否则重定与会话轮换对它**静默 no-op**；`_ROLA_SID_RE` 用 lookbehind 取 `_` 与 `-country-XX` 之间的 sid。国家码**大小写不敏感**（实测 `country-US` 拿到 US 出口），重定后会被规范成大写。
  - **Oxylabs**：username `customer-<user>-cc-XX[-sessid-<id>]`。国家标签是 `cc`；`infer_region` 的 `_INFER_USER_REGION_RE` 与 Rust `normalize_proxy_url` 同步接受 `region|geo|country|cc`，否则 `-cc-jp` 的 `cc` 会被尾回退读成国家码 `CC`。`retarget_region` / `rotate_session` 仍不识别 `cc-`（no-op），改地区需手改用户名。
  - **Kookeey**：password `BASE-CC-SESSION-TTL`，TTL 单位 `\d+[smhd]` 超集
- **选池**：`load_proxy_pool()`（`proxy/entry.py:831`）/ `choose_proxy_entry()`（`proxy/entry.py:886`）。
- **脱敏**：`masked` 去除凭据，日志/报告只显示脱敏串。
- **池形态约束（以 `proxy.json` 为准）**：
  🔴 **2026-09-22 现状：单地区 VN、lajiao 10 条。** `proxy.registration` /
  `default` / `proxy.pool` 均使用 lajiao `region-VN` 模板
  （`us.lajiaohttp.net:2000`，与 Cliproxy/Novproxy 模板**逐字同构** ⇒ 解析 /
  重定 / 轮换零代码改动）。09-21 曾为拆单点故障域接入 9http 6 条
  （`geo-JP/DE/CA/US`）并交错排布，09-22 按运营指令移除，池由 16 条回到
  10 条 —— **同账号、同密码、同地区、同主机**，只有 sid 不同。
  通用 `ProxyEntry` 仍保留 9http `geo-XX` 模板解析能力，供历史配置、
  支付 lane（`payment.json` 仍持有 9http 凭据）与其他独立代理池使用。

  ⚠️ **代价（别只看"池更干净了"）**：单供应商 + 单地区 ⇒ 回到
  "一家被拒即整批同时死"（2026-09-13 的 403 就是这么打穿全池的）。
  9http 6 条完整凭据保留在 `runtime/proxy-backups/proxy.json.before-remove-9http-*`，
  可整体回滚。另：`runtime/registration_proxy_health.json` 里 9http 的历史
  健康记录成为孤儿键（永不会被查询，无害）。

  **VN 地理档案已接线**：规范表 `geo/profiles.MARKET_PROFILES["VN"]` 使用
  `vi-VN` / `Asia/Ho_Chi_Minh`，浏览器映射使用
  `COUNTRY_LOCALE_PROFILE_MAP["VN"]="vn"`。`TIMEZONE_NAME_BY_IANA` 同时含
  `Asia/Ho_Chi_Minh` 与 `Asia/Bangkok` —— 后者是 VN IP 常见的**实测**时区
  （10 条里 5 条落到曼谷），两者 CLDR 名同为 `Indochina Time`，
  补键后输出字节不变。**IN 档案（`en-IN` / `Asia/Kolkata`）保留**，
  供历史配置使用，守卫位于 `tests/registration/test_registration_protocol_geo.py`。

  批次启动前会对候选路由逐条执行 OpenAI 边界预检，只把成功路由传给 batch。
  批次内的 IP/国家探测不再被当作 OpenAI 可达性的替代判据。

  <details><summary>历史（2026-09-13 / 09-17 的 VN 与 IPWO 实测，保留供追溯）</summary>

  顶层 `proxy.registration` / `default` / `pool` 曾是 **30 条**，三家供应商混编。**主出口 VN（20 条）**：9http（`global.9http.com:9091`，`geo-VN` 模板，10 条）与 IPWO（`us.ipwo.net:7878`，`custom_zone_VN` 模板，10 条），出口实测落在 FPT Telecom / VNPT / Viettel 等本地 ISP；**第二出口 PH（10 条）**：rola（`gate.rola.vip:2000`，`country-PH` 模板）。加第二出口的原因是原池 30 条**地区维度零冗余（全是 VN）**，一个地区被拒即整批同时死；⚠️ 注意别把「主机有三家」当成冗余——主机维度确实有冗余，**地区维度没有**。🔴 **2026-09-13 实测（用活跃池凭据，已推翻上一版的保留意见）**：`us.ipwo.net:7878` 用**活跃池里的** `custom_zone_VN` 凭据在 CONNECT 阶段回 `403 {"code":403,"msg":"access denied,china IP is not allow"}`——被拒的是**本机自己的中国出口 IP**（响应头 `X-Client-Remote-Addr: 115.197.164.253`），与地区标签、账号余额、凭据有效性都无关 ⇒ 这条出口**从这台机器上不可能通**，除非先经非中国 IP 中转。`global.9http.com:9091` 则是 TCP 连通后**在 `recv` 阶段被 RST**（明文与 TLS 包裹结果相同、无任何 HTTP 响应）⇒ 不是 scheme/端口错配；原因无法坐实，**推断**同为客户端 IP 封锁。结论：**当前唯一可用出口是 rola PH**，所以"VN 主 / PH 备"在实际可用性上是反的——这也正是加第二出口的价值所在。要判定活跃池健康度请用 `runtime/_probe_egress_regions.py` 实测（它会按 `(host, 声明地区)` 分组抽测并对账）。`proxy.registration` / `default` 仍指向 9http 的 VN 条目，所以 VN 保持主出口，PH 靠 `ProxyHealthTracker` 的健康排序在主出口冷却时才被优先选中。**PH 的地理档案已一并补齐**：手改 **3 处**——规范表 `geo/profiles.MARKET_PROFILES`（`en-PH` / `Asia/Manila`）+ `browser_fingerprint_pool.COUNTRY_LOCALE_PROFILE_MAP["PH"]="ph"` + `TIMEZONE_NAME_BY_IANA["Asia/Manila"]="Singapore Standard Time"`（Windows 无菲律宾专属时区，走 CLDR）；`auth_headers._GEO_PROFILES` 与 `BROWSER_LOCALE_PROFILES` 是**派生视图，自动生效**。缺任一手改项都会静默降级：协议路径回退 UTC、浏览器路径回退 `'us'` 档案，出现"菲律宾出口 + 美国指纹"。对账手段见 `runtime/_probe_egress_regions.py`（实测地区 vs 凭据声明）与 `registration.fingerprint_pool.verify_hint`。协议支付 / PayPal 的 `checkout_proxy_pool`、`approve_proxy_pool`、`proxies`、`stage_proxy_pools`、`proxy_pool` **仍按用户选择的 checkout/approve 出口动态选取**（候选为 IPWO US/JP/GB，见 §7 代理 lane 表），**不是固定 JP/US/GB 混用**，且**不随注册池切换到 VN**。**Kookeey（`gate.kookeey.info`）只保留在支付方法的 `stage_proxies` / 单方法 `proxy` 字段**（各 payment method 的 stage 拉取那一步），不参与注册与 checkout/approve；`direct_card` 等仍通过同一 ProxyEntry 模板规则旋转 Kookeey sticky 密码。**Cliproxy 用户名处理（`region-XX`）在 `proxy/entry.py` 中仍保留**，但未配置 Cliproxy URL，属未启用状态。
  
  </details>
- **配置真源提醒**：`config.json` 在 `proxy.json` / `runtime.json` / `payment.json` 任一分片存在时即退化为 legacy 死文件（`config/loader.py:176`），且其 `proxy.registration` 仍是历史的 100 条列表形态，与分片不一致。**改代理只改 `proxy.json`**。

> 实战含义：新增任何代理供应商支持，**只改 `proxy_entry`**（解析 + 重建 + 重定 + 轮换），不要让 `phone_proxy` / `paypal_proxy` 重新实现字符串操作。

---

## 7. 各驱动 → 指纹池 / 代理池 映射（环境配置矩阵）

两条注册路径（§1）的**指纹来源**和**代理 lane**并不相同。下表为 2026-08-29 代码快照结论；行号随重构漂移，以符号检索为准。

### 7.1 指纹池：两个，非每驱动一个

| 路径 | 指纹池类型 | 单例入口 | 内容 | 地理对齐 |
| --- | --- | --- | --- | --- |
| `protocol` | `FingerprintPool`（`transport/fingerprint_pool.py:121`） | `shared_fingerprint_pool(config)`（`transport/fingerprint_pool.py:328`） | TLS/UA 档案 `ProtocolEnvironmentProfile`（`transport/fingerprint_pool.py:37`） | `next(proxy)`（`transport/fingerprint_pool.py:249`）按 `_GEO_PROFILES`（`transport/auth_headers.py:313`）覆盖 locale/timezone |
| `browser_*`（4 个） | `BrowserProfilePool`（`browser/fingerprint_pool.py:258`） | `shared_browser_profile_pool(config)`（`browser/fingerprint_pool.py:297`），经 `select_browser_profile(...)`（`browser/fingerprint_pool.py:611`）取档 | 7 个内置桌面硬件档案 `BROWSER_PROFILE_POOL`（`browser/fingerprint_pool.py:159`） | `detect_proxy_exit_geo(proxy)`（`browser/fingerprint_pool.py:373`）经共享 `geo.resolver`（Cloudflare trace 优先）→ `BROWSER_LOCALE_PROFILES`（`browser/fingerprint_pool.py:140`，经 `COUNTRY_LOCALE_PROFILE_MAP` 把 `VN` 映射到 `vn`） |

**核心结论**：浏览器路径的 7 个硬件档案是**进程级单例、被全部 5 个浏览器驱动共享**——playwright / camoucat / cloak / roxy / browser302 都走 `run_browser_registration`（`registration_drivers/browser_flow/orchestrator.py:214`）→ `_browser_session_scope`（`registration_drivers/browser_flow/flow_steps.py:170`）→ `select_browser_profile(_browser_geo, seed=device_id, config=config)`（`browser/fingerprint_pool.py:611`）取同一池。协议路径用独立的 `FingerprintPool`，两者**互不复用**。硬件档案只来自内置池；已退休的 `registration.browser_profile_pool` 会在配置校验时报错，不再制造“配置已生效”的假 Interface。

> **地区覆盖（2026-09-11）**：两侧都已收录 `VN`——协议路径 `_GEO_PROFILES["VN"]` = `Asia/Ho_Chi_Minh` / `vi-VN`；浏览器路径 `BROWSER_LOCALE_PROFILES["vn"]` + `COUNTRY_LOCALE_PROFILE_MAP["VN"] = "vn"`，并在 `TIMEZONE_NAME_BY_IANA` 补了 `Asia/Ho_Chi_Minh`。**未收录的国家不会报错，而是静默回退**：协议路径回退到"实测时区 + 档案原语言"，浏览器路径 `locale_profile_key_from_geo` 直接回退 `"us"`。因此**新增出口地区时必须同步补这三张表**，否则会出现"出口在 A 国、语言是 en-US"的隐性矛盾。

### 7.2 代理 lane：三元隔离的运行时落地

| Lane | 选取入口 | 落地池（config 键） | 备注 |
| --- | --- | --- | --- |
| 注册（全部 5 驱动） | `proxy_pool_for(config, "protocol_registration"` / `"browser_registration")`（`proxy/routing.py:40`） | `proxy.registration` + `proxy.pool` → 回退 `proxy.default`（以本机 `proxy.json` 为准） | `browser_registration` 先查 `browser_pool`/`browser_registration_pool` 别名，空则回退注册主池（`proxy/routing.py:53`、`:68`）。**两条注册路径共用同一个池**，且活体/健康 lane 也回退到它——改注册池会连带改变健康探测出口 |
| 邮箱/OTP | `mailbox._mailbox_proxy_candidates` | `mailbox_proxy` → `mailbox_proxy_pool` → 可选 operation proxy | mailbox 配置保持第一优先；operation proxy 仅在开关启用时作为尾部故障回退 |
| 协议支付 | 方法配置 `protocol_payments.methods.<method>.checkout_proxy_pool` / `approve_proxy_pool`（`config.json:650` 起） | **随用户选择的 checkout/approve 出口动态选择**，候选池形如 IPWO US/JP/GB | **不是固定 JP/US/GB 混用**（见 §6 池形态约束更正） |
| 活体/推广/健康 | `operation_proxy_candidates(...)` / `select_operation_proxy(...)` | 显式输入 → 可选 registration affinity → operation pool → 文档化回退 | 候选来源随诊断记录；调用方不得自行重排 |

**2026-12-30：health lane 不再各自拄一份池。**`proxy_pool_for` 的 `liveness` /
`relogin` / `promotion` 在 `account_health.proxy_pool` 与 `proxy.health` 之后，
直接读 `protocol_registration` lane 声明的池（`proxy.protocol_registration_pool` /
`proxy.protocol_pool`）。`account_health.proxies.{liveness_pool,promotion_pool}`
因此可以删掉（它们与 protocol 池逐条相同）；`health_browser` 仍走自己的链，
解析到 browser 池。Python 侧（`proxy/routing.py::_declared_lane_pool`）与
Rust 侧（`rust/sms-kernel-rs/src/units/proxy_routing/port.rs::declared_lane_pool`）
同形，因为 `_NATIVE_PROXY_POOL_FOR` 非空时 Python 走原生；`rust-anything gate
rust/unit-bridge/proxy-routing-rs` 748/748 用例 + held-out 均匹配。

`proxy.dynamic_generation`（默认关）开启时，`select_registration_proxy_pool()` 把生成结果记成
`{"used", "count", "reason"}`：`reason` 取 `disabled` / `asn_mismatch` / `datacenter_detected` /
`error:<Type>` 之一，随每次尝试的 `proxy_metadata` 落进 `result.proxy_audit.dynamic_generation`。
在此之前「开关开了但一条也没生出来」和「开关没开」都只打一行日志、都回落静态池，跑完的批次看不出区别。

### 7.3 浏览器进程池：按 context 复用能力准入

只有声明了 `supports_context_reuse=True` 的驱动（当前为 `playwright`）进入**常驻进程池**（`browser/pool.py`）并在同代理槽位跨账号续建隔离 context；Camoucat / Cloak / Roxy / `browser302` 均直接走每会话独立生命周期，不进入本机进程池（Camoucat 的 `renew_account_context=None` 在池里只会退化成异常后重启）：

- `PoolConfig`（`browser/pool.py:68`）：`max_concurrent`（默认 4）/ `max_uses_per_process`（默认 10）/ `recycle_on_error`（默认 true）/ `max_total_rss_mb`（默认 0 = 关闭）。
  **推荐值有实测依据（2026-10-21）**：一个 headless Chromium 进程树约 **478 MB**，四个约 **1.9 GB**（各 3 次重复）；Camoucat 是 Gecko、通常更重，因此推荐值按 `max_concurrent × 512 MB` 推导（默认 4 路 = **2048 MB**），写进 `config.example.json`。默认仍是 0（看门狗会回收**存活**的浏览器，对存量配置静默开启可能打断注册，需 canary），但池启动时会在关闭且并发 > 1 的情况下打一条带推荐值的 warning，`stats` 永远同时给出 `recommended_max_total_rss_mb`。
- 内存看门狗：`max_total_rss_mb > 0` 时，每次取槽位前用 psutil 汇总当前进程所有子进程（浏览器 + renderer）的 RSS；超过上限就回收一个**空闲且最久未使用**的槽位，没有空闲槽位则回收当前槽位。它是回收触发器，不是硬性 kill；采样失败只降级为“本次不测量”。`stats` 在该开关开启时才返回 `rss_mb`。
- config 键**故意叫 `registration.browser_process_pool`**（`config.json:293`），**不叫 `browser_pool`**——后者是 `proxy_routing` 里的代理别名，二者无关（`browser/pool.py:70` 注释明确）。
- 进程级回收：达到 `max_uses_per_process`、出错（`recycle_on_error`）或代理变更时，该槽位进程回收重建（`browser/pool.py:156`）。默认 `max_concurrent:4` 与脉冲 `wave_size:4` 对齐。

### 7.4 各驱动环境配置键一览

| 驱动 | 路径 | 关键 config 键（`registration.drivers.<name>`，`config.json`） |
| --- | --- | --- |
| `protocol` | 协议直登 | 无浏览器键；用 `proxy.registration` + `fingerprint_pool` |
| `playwright` | 浏览器 | `registration.drivers.playwright.start_url`（`:227`） |
| `roxy` | 浏览器（Roxy CDP） | `registration.drivers.roxy.api_base`=50000 / `api_token` / `workspace_id` / `project_id`（`:229`） |
| `cloak` | 浏览器 | `registration.drivers.cloak.humanize` / `geoip` / `use_proxy` / `license_key`（`:243`） |
| `camoucat` | 浏览器（默认 `registration.driver`） | `registration.drivers.camoucat.humanize` / `geoip` / `max_width` / `max_height` / `locale` / `timezone`（`:253`） |
| `browser302` | 浏览器（云端容器 Stealth CDP） | `registration.drivers.browser302.api_key`（或环境变量 `BROWSER302_API_KEY`）/ `api_base` / `country` / `platform`（默认 `general` 纯净通用容器，无 ai 预设标签）/ `group` + `isolate_group_per_session`（默认 true，每会话 `gpt-reg-<10hex>` 独立 `groupId`）/ `fingerprint`（透传 `timezone`/`locale`/`osPlatform`/`viewport`/`seed`/`userAgent`，未写时自动补当前 locale/timezone；UA 默认 `native` 保留内核原生 `Chrome/159`（避免 `Chrome/152` 覆写与内核 `image/jxl` Accept、SharedWorker UA 产生跨代撕裂；传 `user_agent: "chrome152"` 或 `BROWSER302_USER_AGENT=chrome152` 可覆写回 152））/ `use_lane_proxy`（默认 true，把号槽代理以 `proxyUrl` 透传进云容器）/ `proxy_mode`（无号槽代理时用）/ `humanize_mode`（默认空不写 humanize，服务端默认 `turbo` 非阻断拟人化；显式 `off`/`0`/`false`/`none` 发送 `humanize=off`，仅允许 `guard`/`turbo`/`off`/空，拼错忽略并告警）/ `playwright_stealth`（默认 false 跳过 JS stealth 保留 C++ 原生指纹；true 用于 A/B 开回）。服务端 `4aa16806` 起封顶容器 `memory_mb<=8192`（`deviceMemory<=8`），`ffa40d2d` 起移除 `userAgent` 缺省强制兜底 152、严格等待子 Target Emulation 落盘、修复 IN 隧道 DoH Happy-Eyeballs 与 CONNECT 12s 超时；`enroll_2fa=True` 也会在 `run_authenticated_bootstrap` 后执行 `post_registration_dwell_seconds_range` 驻留，页内 AT 探针补 `oai-device-id` 头；客户端邮箱/密码/OTP 默认先真实 `mouse.click` 再 `keyboard.insert_text`，另有可选 `registration.browser_prefer_password_mode`（或 `BROWSER302_PREFER_PASSWORD=1`，默认 false）优先密码注册：首跳落 OTP 时同源跳转 `/create-account/password` 填密码，拿不到密码态显式抛 `browser_password_step_unavailable` 不混样本，资料页仅在非空时清空文本并加字段间停顿、`BROWSER302_POST_REG_DWELL`（优先于 `registration.post_registration_dwell_seconds_range`）覆盖注册后停留区间 |
| 全部浏览器 | — | `registration.browser_process_pool`（`:293`）、`registration.browser_headless` / `browser_timeout_seconds` / `browser_locale` / `browser_timezone`（`:219`） |

> 实战含义：改指纹/代理行为先判明驱动走协议池还是浏览器池——协议池改 `fingerprint_pool` + `_GEO_PROFILES`，浏览器池改 `browser_fingerprint_pool` 的 `BROWSER_PROFILE_POOL` / `BROWSER_LOCALE_PROFILES`，且改动影响**全部 5 个浏览器驱动**（单例共享）。`browser302` 为云端容器会话：每账号独立容器、结束自动 `DELETE` 回收，`ownerTakeoverUrl` 人工接管链接输出到运行日志（`cdpUrl` 内含密钥不落日志）。代理出口严格按 lane 隔离，注册/邮箱/支付/健康四路互不复用同一 session。

---

## 8. 预检与代理协议纠正

注册真正开始前，先跑网络边界预检（在认领邮箱之前）：

- `registration_network_preflight()`（`registration/preflight.py:508`）探测 chatgpt / auth / sentinel 边界，使用 `impersonate` 模拟。
- `_resolve_proxy_scheme()`（`registration/preflight.py:171`）纠正被标错的 socks5↔http；并可用 `proxy_scheme_fallback=off` **钉死** scheme，避免运行时被自动回退到错误协议。
- **云端浏览器跳过本机网络预检**：`remote_browser=True` 的驱动（当前 `browser302`）仍执行 API Key 凭据预检与 Sentinel 就绪检查，但跳过本机 `curl` 网络预检（本机出口与带宽不代表云端容器出口），且不会用本机探测结果裁剪 `args.proxy_pool`。
- **预检参数可调**：`registration.preflight_max_consecutive_failures_per_host` 支持 `"auto"`（每主机有效上限取当前池中该主机的实际候选数，不写死条数；不写仍默认 `3`）；`registration.preflight_timeout_seconds` 控制单请求超时（默认 `8`，1–120s）；`registration.preflight_cache_ttl_seconds=0` 可关闭按去 session 网关合并的 singleflight 锁，避免同网关不同粘性 session 被串行排队。
- **浏览器流程中的代理/geo 开销收敛**：初始 `goto` 遇到隧道失败（`ERR_TUNNEL_CONNECTION_FAILED` 等）或 Chromium 连接超时（`ERR_TIMED_OUT` / `ERR_CONNECTION_TIMED_OUT`）不在页面内换 `wait_until` 原地重试，直接结束本 attempt 换代理/云会话；启动前 geo 探测结果按去 session 的网关键做 5 分钟 memo（探测仍用真实代理串），避免每次随机 session 都重测 geo；`remote_browser` 驱动跳过本地进程池（不走本地槽位/RSS 逻辑）。页面国家探针通过导航读取同源 `/cdn-cgi/trace` 的 `loc=`（避开 CSP 跨域 `fetch` 与 `ipapi.co` CF 403）；非阻断 `diagnostic` 模式下若启动前 geo 已测到 `exit_country` 则直接复用不再二次导航，失败结果也不覆盖已有 `exit_country`。`remote_browser` 驱动同样计入 `fingerprint_country`。开 2FA 时绑前 AT 探针只跑单轮零间隔快检、跳过绑前长 dwell；页内 MFA 激活后先用 `wham/usage` 探测 AT#1，仍 200 则直接保留 AT#1 并跳过冷重登（`registration.browser_post_2fa_relogin` 默认 `if_revoked`，`always` 可强制二次重登，`never` 不探测直接保留）。认证 bootstrap 在拿到最终 AT 后执行。导航跳转期的瞬时 `TargetClosedError` 心跳给 ~2–3s 宽限恢复窗口（普通非关闭类 DOM 异常仍直接放行），`select_live_page` 只在切换页面时才 `bring_to_front()`。
- **云端驱动账号的优惠探针默认走 HTTP**：`browser_fetch_for_account` 对 `remote_browser` 驱动不预开云浏览器容器，直接返回 `None` 走协议 HTTP 探测，避免每个成功号额外冷启动一次云容器（~25s+）只为做一次 `accounts/check`。
- **Browser302 网关热修后默认与清理（2026-12-25）**：默认跳过 `playwright-stealth` JS 注入（保留 C++ 原生指纹；`playwright_stealth: true` 可 A/B 开回）；页内轻量 data saver 过滤对 browser302 **默认关闭**（跨公网 WSS CDP 下全局 `context.route("**/*")` 逐请求往返实测把单号耗时拖慢 4 倍，需显式 `registration.browser_data_saver.enabled=true` 或 `BROWSER_DATA_SAVER=1` 才开启）；静态资源 `route.fetch` 回源缓存对 browser302 默认关闭（`asset_cache_enabled=false`）——实测在 0-Runtime.enable 网关上 `route.fetch` 冷缓存拖慢 `goto`（~14s vs ~6–8s）且关闭时在途 fetch 抛 `TargetClosedError`，显式配置 `asset_cache_enabled=true` 仍可开启。AT 探针由外层稳定性策略单独管重试（内层不再 2×3 叠加），默认单次预算 15s（`at_probe_timeout_seconds` 显式配置优先）且 sleep 可取消。云会话 DELETE 超时收紧为 6s；失败时只把非敏感的 `(api_base, session_id)` 记入 `runtime/browser302_pending_deletes.json`（不含 key/代理），下次打开会话前最多顺手重试 2 条（各 4s 超时），成功即从队列移除。provider 创建失败中 `DYNAMIC_TRAFFIC_EXHAUSTED` 与 `http_400/401/402/403` 归为 `configuration`（不重试、retry_guard 不冷却邮箱），`http_429` 归为 `rate_limit` 冷却。浏览器 progress 额外记录 `browser_session_open` / `browser_navigate` / `browser_signup_ready` / `browser_email_fill` 细分子阶段标签（不触发门闩切换）。
- **Browser302 官方热修后客户端二次适配 + A/B（2026-12-25）**：按官方 `4f4f671b` 热修与参考补丁落地三处客户端改动：① `_fill_email` 提交后轮询合并为单次 `page.evaluate` 快照 `{href,hasOtp,hasPwd}`（无 `evaluate` 的桩页面仍回退 `page.url`）；② `_refresh_post_totp_in_browser` 在 `clear_cookies()+goto()` 后、`_fill_email` 前补 `_ensure_signup_ready_with_reload`，堵住未水合 SPA 导致的 `not_editable` → 回退 pre-2FA AT 路径；③ `browser_fetch_for_account` 对 `browser302` 在协议 HTTP 验活/续期前固定 `chrome152`（Windows Chrome），避免 `curl_cffi` 的 `DEFAULT_CHROME`（chrome154 macOS）与 Chrome 159 Win32 容器指纹分裂。云会话创建载荷切到 `platform=general`、每会话独立 `groupId`、指纹走 `fingerprint` 对象（不传 `userAgent`，保留容器原生 Chrome 159 对齐 TLS）。同池 3 并发 A/B：`ab3_b302_off_20261225`（修前基线，5 attempt / 2 成功 / 3 次 `browser_email_field_*` / `browser_email_fill` 57.8–78.1s）vs `ab6_b302_fixed_20261225`（修后，3 attempt / 3 成功 / 0 次 `browser_email_field_*`、`browser_email_fill` 11.3–12.4s、后 2FA 重登填邮箱 8.5–9.7s），3 个新号即时协议验活均 `active 200`。
- **Browser302 Sentinel SO-TOKEN 行为遥测对齐（2026-12-26）**：官方黑匣子比对确认根因为浏览器 CDP 泳道在 `authorize_continue` / `oauth_create_account` 的 `openai-sentinel-so-token` 行为载荷暴露非人类特征（Playwright `locator.fill` 走 CDP `Input.insertText` 导致 0 次 keydown/keyup；`_safe_submit_email_form` / `_complete_profile` / `_click_continue` 用 JS `target.click()` 与原型 setter 导致 click 为 `isTrusted=false`、坐标 `(0,0)`、pointermove 为 0）；服务端已默认 `humanize="turbo"`（CDP 网关将 `Input.insertText` 展开为拟合键程与鼠标轨迹、按压驻留 38–125ms）。客户端已按官方补丁把邮箱提交、Continue/passwordless 点击和 `/about-you` 姓名/生日/checkbox 填写改为取可见矩形随机内点后 `page.mouse.click()` 与 `page.keyboard.insert_text()`（带 `Control+A` 清空文本域），无真实页面或 mock 退回原 JS 路径；`humanize_mode` 显式关闭时发送 `humanize=off`。
- **Browser302 本地 APIRequestContext 出口越狱修复（2026-12-26）**：官方实弹复现确认 `PlaywrightBrowserSession.fetch_json` 在 `/api/auth/session` 上优先调 `context.request.get`；在 `connect_over_cdp` 模式下该调用运行在本机 Playwright Node.js 子进程（宿主机出口 IP + OpenSSL TLS），会把绑定印度住宅 IP 的 Cookie 带到本机换 AT#1 造成 IP/TLS 跳变撤权。现已为 `PlaywrightBrowserSession` 增加 `_request_context_uses_session_egress`（本地驱动默认 True，`ConnectedPlaywrightSession` / Browser302 强制 False），远程 CDP 的 `/api/auth/session` 100% 走云页内 `fetch`；同时 `_submit_email_via_nextauth` 改读页面真实 `oai-did` 并加跳转短路守卫（兜底触发阈值 2s→8s，消除并发 authorize 竞态与 `auth_page` 覆盖），`_pre_totp_token_still_active` 优先页内 `GET /backend-api/me` 校验。
- **Browser302 服务端根因回信后的客户端对齐（2026-12-26）**：官方黑匣子复盘指向「页内 MFA 激活后立即二次冷重登签发并发 Auth0 OAuth Grant」触发 10–25 分钟 `token_revoked` 异步清扫，并给出 4 项对齐协议泳道的改动，已合并：① `_enroll_and_refresh_post_totp` 在 TOTP 激活后先用页内 `wham/usage` 探测 AT#1，200 则直接保留 AT#1（与协议泳道 `_enroll_and_activate_inline` 一致），仅 AT#1 非 200 或配置 `registration.browser_post_2fa_relogin: always` 才回退二次重登；② 二次重登清 Cookie 改为保留 `cf_clearance` / `__cf_bm` / `_cfuvid` / `oai-did` / `oai-sc` / `_dd_s`；③ `browser_session.add_device_cookie` 对 `*.openai.com` 使用 `domain=".openai.com"` 通配（对齐 `set_oai_did_cookie`，避免 sentinel 重签 `oai-did`），④ `_build_browser_identity_context` 对 `browser302` 固定 `fingerprint_key=chrome152`，`_bind_totp_in_browser` 的 `oai-language` 改读页面 `navigator.language`。同时捕获会话创建/删除响应中的 `requestId` / `X-Request-Id`（创建失败 detail 带 `:req=`），便于向官方按 requestId/sessionId 排查。
- **Browser302 真·组 B（`password_used=True`）复测与暂停结论（2026-12-28）**：按官方建议组合 `BROWSER302_USE_LANE_PROXY=0`（内置 `proxy="residential", country="IN"`，每会话自动换独立粘性出口）+ `BROWSER302_USER_AGENT=native` + `BROWSER302_PREFER_PASSWORD=1` + `BROWSER302_POST_REG_DWELL="20,40"`、`--workers 1` 实跑。顺带修掉两处密码步缺陷：① `orchestrator._wait_for_post_password_state` —— 密码提交后 `_wait_for_registration_state` 会立刻返回残留的 `password` 态，`_poll_and_submit_browser_otp` 因看不到 OTP 输入框直接跳过整段轮询（`user/register` 已 200、账号已建），随后报 `browser_email_verification_stuck` / `browser_registration_state_unknown`；② `_fill_password_if_present` 的密码框 `_first_visible` 预算 5s→12s（慢渲染误报 `browser_password_step_unavailable`）。结果：首个组 B 样本落库（`jessicamiller899443@outlook.com`，batch `ab21_groupB_builtin_pw3_20261228`，注册云会话 `api-in-bom-864092`，password 12 位、TOTP 已绑、`registered/active`），**+51.2m 协议探针与 +53.2m 云容器页内 `fetch` 双路径均 401 `token_revoked`**（容器 trace `ip=103.123.235.246`、`Chrome/159.0.0.0`），与无密码注册样本无差别 —— `password_used=True` 不改变 AT 存活。该线（Browser302 云会话注册）**暂停**，改由官方自行复测；未复测到的残留 flake：提交邮箱后 `/email-verification` 30s 内不渲染导致 `browser_registration_state_unknown`，以及建云会话偶发 `browser302_api_error: SSLError`。
- **429 熔断按出口隔离（2027-01-02）**：`transport/backoff.py` 的熔断从进程级单值改为按出口键（`egress_key(proxy)`，session-token 剥离后哈希）计时；`registration/concurrency.acquire_registration_stage(stage, egress)` 与 `RegistrationProgress.rate_limit_egress` 用账号当前出口判断准入门，一个出口 429 只冻结该出口的 worker。无出口信息（空串）或同时有 `GLOBAL_PROMOTION_EGRESSES=3` 个不同出口被限流时仍提升为全局熔断，原有进程级语义与测试保持。
- **冷却只落在失败的那个出口行（2027-01-02）**：`proxy/health.py::record` 的聚合行（gateway 模板 / host:port）仍记成功失败计数（新会话在已知坏出口上仍会被评分压低），但 `cooldown_until` 只写到该会话自己的精确行；一个粘性会话的 403 风暴不再冻结同一网关上的兄弟会话。
- **代理健康冷却分档 + 连续失败退避（2027-01-02）**：`proxy/health.py::cooldown_seconds_for` 按错误证据分档（407/凭据 1800s、403/429/CF challenge 600s、超时/隧道 60s、默认 120s），第 3 次连续失败按档位起算、此后每次翻倍（上限 1800s）；成功即清零 `fail_streak` 与 `cooldown_until`，冷却到期后以一次探测半开恢复。
- **跨账本只读出口声誉（2027-01-02）**：`payment/egress_state.py::reputation(proxy, config)` 按同一个代理字符串询问注册健康账本、paypal stage 账本与 UPI 出口账本，返回各账本冷却秒数与并集（凭据脱敏）；`scripts/proxy_census.py --proxy <url>` 直接打印。四个状态文件仍各自独立，不合并。
- **协议指纹选型可复现（2027-01-02）**：`FingerprintPool.next(proxy, seed)` 在存在 seed（默认线程绑定的设备 seed）时用加权确定性抽取，同一账号重登/重试不再换档案；无 seed 时保持加权随机。
- **协议后端随账号钉死（2027-01-02）**：注册结束时把 `session._sms_http_backend` 写入账号身份的 `protocol_backend`；`bind_account_identity` 重新绑定线程级后端（无记录则清空），`select_backend` 优先返回 `pinned`，避免同一账号在 curl_cffi 与 wreq 之间切换导致 JA3 变化。

---

## 9. 桌面端如何调用（IPC）

WPF 桌面端（`SmsWorkbench/`）通过 `PythonBackendClient` 启动 `python -m sms_tool` 子进程，结构化结果走 `smsworkbench.ipc.v2` 信封（见 `architecture.md` 的 *WPF UI* 节）。注册逻辑**始终在 `sms_tool.registration.orchestrator`**，桌面端只负责启动 + 读取已脱敏结果，绝不回流 ChatGPT 注册生命周期。

编译唯一入口：`SmsWorkbench/build_dotnet.ps1`（使用 `dotnet publish` 输出到 `dist/net10/SmsWorkbench.exe`，随后清理中间产物）。**禁止**直接 `dotnet build`——只会产出非分发目录的中间物且不自动清理。

---

## 10. 敏感数据边界

- `.gitignore` 已保护：`config.json`、`sms_tool/config.json`、`mailbox_tokens.txt`、`sessions/`、`runtime/`、`dist/`、`.dotnet/`、`logs/`、`*_tokens.txt` 等。
- `sensitive_policy.json` 是唯一的语言中立脱敏策略；Python 经 `sanitizer`，WPF 经 `SensitiveDataSanitizer` 加载同一文件。token / TOTP / 代理凭据 / 卡号 / 密码 / 支付密钥在日志、异常、IPC、报告里**全部替换**（非前缀遮罩）。

---

## 附：关键符号索引（file:line）

| 符号 | 位置 | 作用 |
| --- | --- | --- |
| `RegistrationDriver` | `kernel/driver_env.py:38` | 驱动枚举 |
| `BROWSER_REGISTRATION_DRIVERS` | `kernel/driver_env.py:124` | browser vs protocol 切分 |
| `normalize_registration_driver` | `kernel/driver_env.py:133` | 归一化，默认 protocol |
| `BrowserRegistrationError` | `registration_drivers/base.py:30` | 浏览器层错误封装 |
| `AUTH_FINGERPRINT_PROFILES` | `transport/auth_headers.py:81` | Chrome 124–152 / Firefox 133–155 / Safari 17–27 设备档案 |
| `sentinel_fingerprint` | `transport/auth_headers.py:595` | 确定性指纹派生 |
| `openai_auth_headers` | `transport/auth_headers.py:754` | `oai-*` 头注入 |
| `OPENAI_SENTINEL_BACKEND` | `sentinel/client.py:59`（默认 `node_runner`） | Sentinel 后端选择 |
| `_get_cached_sentinel` / `_save_sentinel_cache` | `registration/sentinel_tokens.py:75` / `:93` | 线程安全缓存 |
| `_sentinel_device_id` / `assert_sentinel_device_id` | `registration/sentinel_tokens.py:829` / `:182` | DID 一致性 |
| `proxy_pool_for` | `proxy/routing.py:153` | 按 lane 选池 + 单向回退 |
| `select_operation_proxy` | `proxy/routing.py:342` | 从统一候选序列选择操作代理 |
| `ProxyEntry` | `proxy/entry.py:100` | 规范代理模型 |
| `parse_proxy` | `proxy/entry.py:161` | 6 形式解析 |
| `rebuild_proxy_credentials` | `proxy/entry.py:567` | 凭据重建 |
| `retarget_region` | `proxy/entry.py:588` | 地区重定 |
| `rotate_session` | `proxy/entry.py:636` | 会话轮换 |
| `load_proxy_pool` / `choose_proxy_entry` | `proxy/entry.py:831` / `:886` | 选池 |
| `registration_network_preflight` | `registration/preflight.py:508` | 边界探活 |
| `_resolve_proxy_scheme` | `registration/preflight.py:171` | socks5↔http 纠错 |
| `shared_fingerprint_pool` | `transport/fingerprint_pool.py:449` | 协议路径指纹池单例 |
| `FingerprintPool` / `ProtocolEnvironmentProfile` | `transport/fingerprint_pool.py:136` / `:45` | 协议路径 TLS/UA 档案 |
| `shared_browser_profile_pool` | `browser/fingerprint_pool.py:294` | 浏览器路径内置指纹池单例 |
| `select_browser_profile` | `browser/fingerprint_pool.py:633` | 取浏览器硬件档案（seed 稳定） |
| `detect_proxy_exit_geo` | `browser/fingerprint_pool.py:382` | 穿透代理查出口地理 |
| `BrowserProfilePool` / `BROWSER_PROFILE_POOL` | `browser/fingerprint_pool.py:255` / `:156` | 7 个内置桌面硬件档案（5 个浏览器驱动共享） |
| `run_browser_registration` | `registration_drivers/browser_flow/orchestrator.py:214` | 4 浏览器驱动统一入口 |
| `PoolConfig`（进程池） | `browser/pool.py:68` | `registration.browser_process_pool` 解析 |

---

*本文档与 `architecture.md` 互为补充：边界/归属看 `architecture.md`，运行时控制流看本文。两者冲突时以 `architecture.md` 的边界规则为准。*


## Local proxy bridge engines (native-only since 2026-12-24)

The Python `asyncio` relay in the local bridge module, the Python pool server
module (`proxy/pool`), and its 1,308-line unit test module have been
removed; `LocalProxyBridge` and `scripts/start_proxy_pool.py` now run **only**
on the native `proxy-pool-rs` Tokio binary:

* `sms_tool/proxy/bridge_native.py` owns the native `proxy-pool-rs` plumbing
  (binary discovery, stdin config payload via `build_native_payload`, process
  spawn/`READY` parsing, and `/traffic` snapshot parsing).
  `sms_tool/proxy/bridge.py` (`LocalProxyBridge` 1,165 → ~630 file lines) drives
  the native child process for both sync and async (`async_start`/`async_stop`
  via `asyncio.to_thread`) lifecycles and re-exports the native helpers for
  historical imports/patches. `http://`, `https://` (TLS-to-proxy) and
  `socks5://` upstreams and `hop_proxy` hops all route through it.
* **Missing binary is a loud error, not a fallback.** `_select_native_binary()`
  raises `RuntimeError` naming the `cargo build --release --manifest-path
  native/proxy_pool_rs/Cargo.toml` build command when the binary is absent.
  The legacy `engine="python"` argument and `GPT_PROXY_BRIDGE_ENGINE=python`
  are normalized to `"auto"` (native); `start_proxy_pool.py --engine` accepts
  only `auto` and `rust`.
* **CI builds the binary before pytest.** `.github/workflows/ci.yml` runs
  `cargo build --release --manifest-path native/proxy_pool_rs/Cargo.toml` in the
  `test` job immediately before `pytest --collect-only`, and the later
  `cargo test` for the crate reuses the compiled dependencies.
* **Tests cover the native binary and script helpers.** End-to-end two-hop,
  blocking, `/traffic` snapshot and per-slot `pin-<idx>` behaviour are pinned in
  `tests/proxy/test_proxy_bridge.py` and
  `tests/registration/test_browser_data_saver.py`; script config/payload helpers
  are pinned in `tests/proxy/test_proxy_pool_script.py`. `ProtocolProxyPoolBridge`
  is likewise native-only.
