# v2027.01.01

🎉 新年快乐！愿新的一年里账号长青、通道顺畅、每次支付都一次成功。本版聚焦协议支付（协议直充 / 协议卡付）与桌面端体验：新增协议直充入口与价格护栏、被动人机验证求解、可读执行结果，并补齐协议注册的纯 Python 兜底与一批稳定性修复。

## 新增功能

- **协议直充** —— 桌面端「协议直充」弹窗与侧栏入口可直接按计划生成结账链接（Plus 试用 / Plus / Go / Pro 5x / Pro 20x / Pro Max / Team），对应 CLI `--create-plan-checkout PLAN` 与 `--plan-promo`；生成成功后自动回填结账链接与 Stripe 公钥。
- **价格护栏与报价金额** —— `--checkout-plan` 用官方 `checkout_pricing_config` 校验应付金额，报价结果同时显示目录价与应付（如 `20.00 USD / 0.00 USD`），零应付的试用不再被判为金额不符。
- **被动人机验证求解** —— `/v1/elements/sessions` 要求 passive hCaptcha 时自动求解并作为 `radar_options[hcaptcha_token]` 随建卡提交；求解先走支付代理池、失败回落直连（`PROTOCOL_CAPTCHA_DIRECT=1` 可强制直连），并在建卡阶段真正创建 PaymentMethod 而不是停在 `passive_captcha_required`。
- **可读执行结果** —— 结果面板不再直接展示原始 JSON，改为逐行中文结果（状态 / 计划 / 金额 / 结账方式 / 会话 / 支付意图 / 挑战 / 错误码等），并修复窗口底部被遮挡的问题。
- **Sentinel 纯 Python 兜底** —— 新增 `sentinel/pow.py::forge_token` 组装完整 `{p,t,c,id,flow}`，原生 VM 缺失且挑战不需要 Turnstile/Session-Observer 时自动兜底。
- **T0 支付 canary** —— 无账号无卡的五项巡检（出口 / sentinel / 认证形态 / Stripe 可达 / Stripe.js 版本盐），`unknown` 计入失败；配套 `scripts/payment_canary.py` 与 `scripts/stripe_js_probe.py`。
- **依赖升级** —— `wreq 0.13.1`、`pyotp 2.12.5`、`qrcode 8.3.1`、`numpy 2.5.5`、`httpx 0.29.0`、`pytest-xdist 3.9.0`、`ruff 0.17.8`（#53）。

## 修复问题

- **结账链接生成结果无法解析** —— `stripe_session_id=…` 脱敏规则会连 JSON 收尾引号一起吞掉，导致桌面端 IPC 信封不是合法 JSON、弹窗无结果返回；改为成对引号匹配，`sk_` 仍脱敏而公开的 `pk_live_` 不再被抹掉。
- **前置读代理抖动即整单失败** —— `ProxyError` 会让协议卡付在未产生副作用时直接 `request_rejected`；前置读（结账会话 / 税费同步 / elements）现最多重试 3 次，失败信息带上出口主机而不泄露凭据。
- **被动验证码走代理卡死** —— 浏览器求解器把 percent-encoded 代理密码原样交给 Playwright 导致代理认证失败；Rust `_playwright_proxy` 现正确解码，求解预算收紧到 45 秒并避免触发命令超时。
- **桌面端人工验证提示笼统** —— 横幅现区分 passive CAPTCHA 与 3DS，结果文本补充「结果代码」行；协议卡付命令超时预留 150 秒给求解与重试。
- **协议注册/查优惠/测活代理池** —— 桌面端默认代理与注册泳道统一取注册代理池，测活与优惠检测共用同一条池，不再各自漂移。
