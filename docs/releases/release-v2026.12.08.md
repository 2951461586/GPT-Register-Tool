# v2026.12.08

自 v2026.12.02 以来的原生 Rust 扩展、协议注册与冷启动提速、半注册账号自动恢复及协议支付/安全门禁升级：`rust-anything` 5 大领域 PyO3 扩展推进至 **89 个热点单元 · 196 个函数**（含原始 JSON 零中间字典直传），`sentinel_vm` 统一接管 `RequirementsToken` 生成；协议注册落地三端并发边界预检、内层选池零网络复用、热会话优惠券与真实 `exit_ip` 捎带回填、轻量 Prime（`P1-19`）与 `proxy-pool-rs` 动态粘性 SID 透传；补齐 `partial_registered` 自动重登转正与全历史 `gitleaks` 密钥门禁。

## 新增功能

- **Wave-21 ~ Wave-23 原生 Rust 扩展与 `sentinel_vm` 单一权威收口** —— 5 个领域 PyO3 扩展新增并升级至 **89 个热点单元 · 196 个函数**（**27,540 / 27,540 录制用例 100% 一致**、**1,068 / 1,068 `rust-anything gate` 全部通过**、0 `unsafe`），在 `sms-payment-rs` 与 `sms-accounts-rs` 打通 `raw_json=True` + `py.detach` 原始 HTTP JSON 直传解析（跳过 Python `json.loads` 中间字典）；`sms_tool/sentinel/client.py` 的 `_requirements_token` 统一委托至内置 `sentinel_vm.dll` FFI，消除 Python 与 Rust 双份 `getConfig()` 事实漂移；`native/proxy_pool_rs/` 拆分 `routing` / `traffic` 细粒度双锁并支持 `pin-<idx>.<b64url>` 动态粘性会话凭据透传。
- **协议注册冷启动减税、轻量 Prime 与热会话优惠/出口捎带** —— `registration_network_preflight` 将三处边界端点改为并发探测并顺带提取 `CF-IPCountry`，`select_registration_proxy_pool` 直接复用新鲜边界预检结论，彻底消除启动期二次全池探活开销；注册收尾热连接顺带预取 `accounts/check`、Plus/Team `check_coupon` 与 `cdn-cgi/trace` 真实 `exit_ip`，经 `AccountSessionModel.safe_snapshot()` 持久化后使入库异步优惠检测降至毫秒级零网络完成；新增 `ChatGPT prime` 动态 `oai-client-version` 观测、`registration.lightweight_chatgpt_prime`（`P1-19`）同批次轻量 Prime 开关、`protocol_http_backend_canary_percent`（`wreq` 小流量灰度）及三族 TLS 指纹模式区分遥测。
- **半注册（`partial_registered`）自动重登转正与 ReMail 批次调度优化** —— 测活与巡检对 `partial_registered` 账号开放自动重登恢复，重登成功后直接转正并把失败原因写入 `accounts.error` 供桌面端列表直观展示；`--target-at200` 在熔断触发时立即停机止损，优先消费零失败新邮箱，自动回收停滞/`no_code` 邮箱并在无码时软轮换代理出口。
- **全历史密钥扫描门禁与外部提链连接池化** —— 新增 `scripts/leak_scan.py`（固定版本 `gitleaks` 全 Git 历史扫描 CI 门禁）与安全响应手册 `docs/current/security-incident-response.md`；`sms_tool/pay_link/extract_server.py` 接入线程局部 `HTTPAdapter` 连接池并对齐默认 `mode="only"` 契约。

## 修复问题

- **代理池死粘性 SID 跨协议误回退与单飞唤醒惊群** —— 此前 `phone_proxy` 在首个粘性会话 SID 超时后未在同协议内旋转 SID，而是对同一死 SID 回退探测 `socks5h://` 并在唤醒时引发等待线程并发重探（冷缓存下阻塞逾 40s）；现改为粘性代理同协议自动旋转新 SID 重试、收紧默认探测超时至 6s，并在 `preflight` 与 `phone_proxy` 补齐两轮单飞重选主锁。
- **认证前粘性会话旋转归因、`registration_audit` 双写与 AT 探活闪断** —— 修复 `auth_stages` 旋转粘性 SID 后未同步更新 `EnvironmentLease` 与 `ProxyHealthTracker` 归因导致 `environment_ledger` 漏记 `exit_ip` 的缺陷；消除单账号成功入库时 `registration_audit` 的 `pending + active` 重复写入；AT 探活遇连接重置时先在同出口新套接字快速重试再轮换 SID，并支持 `email-otp/validate` 409 状态恢复。
- **协议支付鉴权 URL 误判、TLS 会话复用与 PayPal 提取器句柄泄漏** —— 修复 `sms_tool/payment/wire.py` 对非创建结账 URL 误触发 attestation 的判定，新增线程安全 attestation TTL 缓存并保持 `_new_session` 按握手无状态构建；修复 `sms_tool/paypal/extract.py` 未透传 `device_id` / `fingerprint_profile`、`socks5://` 未归一化为 `socks5h://` 以及会话句柄未显式 `.close()` 释放的问题。
