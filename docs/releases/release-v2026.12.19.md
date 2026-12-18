# v2026.12.19

自 v2026.12.08 以来的 WPF 密码管理、协议注册密码泳道稳定性与住宅池/2FA 批量修复：新增注册时设置密码与批量补设/重置密码，密码泳道遇到服务端 pending 标记不再提前中止，并修复住宅代理池下测活/优惠检测与批量 2FA 若干问题。

## 新增功能

- **WPF 注册密码设置与批量补设密码** —— 一键/选中注册对话框新增「注册时设置密码（随机强密码）」，通过 `--registration-mode password` 走密码泳道；侧栏与账号右键新增「批量设置密码」，支持自动探测密码重置/新增路径、邮箱 OTP、已有 TOTP 2FA 挑战、并发处理、跳过已有本地密码账号（`--set-password-force` 强制重置），成功后写回 `accounts.password` 与 session JSON，并新增 `--set-password*` CLI 参数。
- **Camoucat 驱动命名切换** —— 浏览器驱动、配置、日志和文档由 `camoufox` 迁移为 `camoucat`；旧 `camoufox` 配置键仍可被 schema 兼容读取。

## 修复问题

- **密码泳道协议注册被 `email_otp_send_stuck` 提前中止** —— 服务端在 `user/register` 返回 200 后仍可能保留 `passwordless_email_otp_send_pending=true`；此前在邮箱轮询前直接止损，导致地址被消耗且注册必失败。现在密码泳道与 reference lane 一致继续轮询邮箱取码，仅在真正 OTP 超时时失败。
- **住宅代理池下测活/优惠检测卡住或误判** —— 修复 `proxy.lanes.*` 配置未传入桌面批处理、优惠预检对显式代理/池成员的处理、`promotion_state=auth_invalid` 未计入异常/待处理、`promotion_marker_is_stale` 时间比较、以及重型测活 lane 并发与重登候选轮换规则。
- **批量 2FA 与无密码账号重登失败** —— 拆分并精简 `scripts/batch_enable_2fa.py`，lane A 不再预热会话、激活后不再重复查询 `mfa_info`；lane B 不再向 passwordless 账号提交本地密码，并支持越南语登录 OTP 主题关键词。
- **依赖与审计修复** —— 固定 `System.Text.Json 11.0.1` 消除 NU1903 审计错误，并更新 Python/.NET 依赖补丁版本。
