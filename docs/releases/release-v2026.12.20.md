# v2026.12.20

自 v2026.12.19 以来的架构升级与稳定性收尾：新增 Seashore/CDK 提链适配与 Rust 代理引擎 `https://`/原生边缘探测，落地桌面列表读取物化列与协议注册多项修复，并完成 rust-anything 单元精简与测试语料补强。

## 新增功能

- **Seashore 与 CDK 提取适配** —— 新增 Seashore 一站式提链适配器（`team`/普通 CDK 登录与会话复用），WPF 支付批量窗口、CLI 与配置新增 CDK 余额/额度查询；补充外部提取服务器配置与错误分类文档。
- **Rust 代理池引擎原生能力补全** —— `proxy-pool-rs` 支持 `https://` 上游与 `hop` 的 TLS 建连及原生 TLS ChatGPT 边缘探测（`--health-edge-probe`），`engine=auto` 在存在二进制时优先走 Rust，并将原生桥接的启动/配置/流量解析拆到 `proxy/bridge_native.py`。
- **桌面账号列表读取提速** —— 将优惠/支付资格/导入状态/PayPal 金额/AT 探针/身份等派生字段物化为 `accounts` 表列（schema v3，旧库自动回填），列表读取不再加载和解析 `raw_json`；真实 1,840 行本地库实测列表读 243 ms（会话详情读 315 ms）。
- **注册阶段契约与测试语料升级** —— 为 12 个注册 stage 声明显式 `Inputs`/`Outputs` 契约并拆出 stage-local 字段；Rust 加速收敛为 88 单元 / 199 函数 / 32,252 条录制用例（1,672 gate），邮箱池语法合并到 `sms_py_common::mailbox_pool`。

## 修复问题

- **密码泳道 OTP 重发烧号** —— 重发时直接再次 POST `/api/accounts/email-otp/send` 会消耗账号或返回业务失败；现在先 `POST /api/accounts/email-otp/resend` rearm 当前 challenge，拒绝时回退 `passwordless/send-otp`，最后才用 GET 导航重建页面，并识别 2xx 响应体里的业务失败。
- **代理出口国家审计全部 unknown** —— 优惠复用预检跳过真实测量，699/699 行 `egress_country_consistency` 变成 `unknown`；恢复在复用判定无国家码时执行出口探测，并纠正住宅池代理的显式/池成员判断。
- **Rust/Python 解析边界不一致** —— 修复账户优惠解析与地理 ASN 提取在非 mapping 输入下抛 `TypeError` 而非 `AttributeError`、`_endpoint_matches` 对非字典 affinity 返回 `True`、CFWorker 邮件空批次被当错误等问题；修复邮箱池/预览解析中若干编码与筛选差异。
- **低于 1.1× 门槛的 Rust 单元拖慢调用** —— 复测 16 个低倍率单元后，回退 `wham-usage-rs`、`paypal-proxy-rank-rs` 及 `proxy_affinity`/`_endpoint_matches`/`classify_edge_challenge` 到纯 Python，保留其余达标函数。
- **测试与工程清理** —— 补齐注册/电话接码/密码补设等流程测试与薄语料单元；修复 `pay_link` 共享会话模块命名被 `.gitignore` 忽略导致 CI 无法导入、注册命令拆分模块未登记目录映射等问题；全量 pytest 6,922 passed、.NET 测试 886 passed、全量 Rust/cargo 测试通过。
