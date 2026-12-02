# v2026.12.02

自 v2026.11.28 以来的性能、桌面端 UI、协议注册/支付与原生 Rust 演进：将 `rust-anything` 热点扩展收口为 **5 个领域 PyO3 扩展（82 个热点单元 · 160 个函数）** 并新增 Tokio 原生 SOCKS5 代理池；WPF 桌面端落地主题预设引擎、统一微交互与 GPU 侧栏渲染重构；协议注册与优惠检测完成高并发提速与实网缺陷修复；协议绑卡支付对齐统一 `curl_cffi` 指纹与 `oaics_` 协议细节；完成多层解耦与依赖更新（#33、#34）。

## 新增功能

- **5 大领域 PyO3 扩展与 Tokio 原生代理池（Wave-15 ~ Wave-20）** —— 将全仓 `rust-anything` 扩展收口为 `rust/sms-accounts-rs/`、`rust/sms-kernel-rs/`、`rust/sms-messaging-rs/`、`rust/sms-payment-rs/`、`rust/sms-registration-rs/` 五个领域扩展及共享支撑库 `rust/sms-py-common/`，覆盖 **82 个热点单元 · 160 个函数**（**26,446 / 26,446 录制用例 100% 一致**、**984 / 984 `rust-anything gate` 全部通过**、0 `unsafe`、总编译体积由 223.9 MB 缩减至 ~18.9 MB，含 `desktop_read_batch` 批量冷读加速）；新增 `native/proxy_pool_rs/` 异步 Tokio SOCKS5 代理池与二级代理桥，支持 HTTP/SOCKS5 全组合级联、`blocked_hosts` 屏蔽及 `/stats`、`/health`、`/traffic` 端点。
- **WPF 桌面端主题预设引擎与 GPU 渲染重构** —— 引入 tweakcn 风格 `ThemePresetEngine`（5 套内置预设、OKLCH/HSL/Hex CSS 导入、圆角密度调节与自动 WCAG AA 对比度门禁）、统一 `Motion` / `Shadow` 令牌、脉冲状态胶囊、滑动控制台页签与次级窗口统一标题栏；以单次布局 + GPU `TranslateTransform` 替代逐帧 `GridLength` 侧栏动画，合并按钮模板并切换日志为 `NoWrap`，显著降低主线程与内存分配开销。
- **协议注册高并发链路提速** —— 新增网关级 `singleflight` 预检/GeoIP 缓存与 300s 滑动预检 TTL、启动测速国家信息复用与非重叠阶段计时；`create_account` 回调跳转在收到 `__Secure-next-auth.session-token` 后立即停止并跳过首页重型 HTML 下载；邮箱 OTP 轮询新增渐进首轮探测（`0.8s → 1.2s → interval`）；精简 Session 与 SQLite 中的冗余嵌套字段。
- **协议绑卡支付 P0 协议对齐** —— 将 `sms_tool/payment/wire.py` 会话统一到 `curl_cffi` 并与结账请求共享同一 Chrome TLS/UA/`Sec-CH-UA*` 指纹配置；新增纯内核态 `project_elements_context` 脱敏投影 `/v1/elements/sessions` 元数据与 `passive_captcha` 信号；对齐 `oaics_` 自定义结账的设备标识、归因参数与确定性 `/confirm` 立即消费路径，同时保留 5xx/传输异常不重试对账保护。
- **架构解耦、README 展示与依赖升级** —— 将支付市场目录（统一 30 个账单市场映射）、促销状态、账号终态与错误分类下沉至第五层 `sms_tool/kernel/`，打破 3 组目录互引环并收紧全部架构与文档门禁；README 新增工作台深浅双主题界面概览、系统架构概览图与 IPOasis 代理入口；升级 `pyotp` 至 `2.12.1`、`ruff` 至 `0.17.6`（#33）及 `Serilog.Extensions.Hosting` 至 `11.0.0`（#34）。

## 修复问题

- **账号 `plan_type`、异步优惠队列阻塞与 CLI 参数透传** —— 修复新注册账号 `accounts.plan_type` 停留 `"unknown"` 及促销探测未回写 `current_plan_type` 的缺陷；优惠探测改为复用单 `curl_cffi.Session` 并增加 1 次瞬态传输重试；修复 `AsyncPromotionQueue` 首号持锁阻断后续并发的问题，并修复 `sms_tool/cli.py` 转发优惠检测时遗漏 `emit_batch_events` / `skip_preflight` / `on_preflight_done` 参数的缺陷。
- **协议注册边缘稳定性与代理健康表清理** —— 修复认证前粘性会话传输断连重试、带 Cookie 空 AT 会话恢复、重复 `deep_liveness` 探测、`pool_index=0` 丢失、`batch_id` 写入以及 `-sess-`/`_sess_` 粘性会话 Python/Rust 解析一致性；修复 `ProxyHealthTracker._prune_stale` 无法清理无时间戳遗留旧行及显式禁用动态代理时仍打印警告日志的问题。
- **WPF 视觉巡检与 CI 治理门禁修复** —— 修复暗色 DataGrid 复选框对比度、侧栏/列宽裁切与输入框双重内边距；修复 `sms_tool/kernel/payment_contract.py` 延迟导出触发的 `ruff F822`、干净 CI 检出下 `scripts/docs_consistency_scan.py` 对 Cargo `rust/target/` 的误报，以及 PR #34 升级 `Serilog.Extensions.Hosting 11.0.0` 时测试工程锁文件 `tests/SmsWorkbench.Tests/packages.lock.json` 不同步导致的 `NU1004` 还原失败。
