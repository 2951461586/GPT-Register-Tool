# ADR-0006: 浏览器进程池与脉冲波调度

- Status: Accepted
- Date: 2026-08-31（2026-09-05/06 随 browser_flow 拆分接线复核）

## 浏览器进程池

`sms_tool/browser/pool.py` 的 `BrowserProcessPool` 以进程为单位复用本地
Playwright 浏览器：账号级值（代理、locale、时区、identity、viewport）每次
会话传入，昂贵的浏览器进程按 `registration.browser_process_pool.*` 配置
（enabled / max_concurrent / max_uses_per_process / recycle_on_error）跨账号
复用，降级进程按使用次数回收重启。进程池由 `flow_steps._browser_session_scope`
按进程级单例接线，默认关闭（每次注册独立会话，行为与历史一致）。

槽位获取走 `_lock` 串行化；池键包含 `id(session_factory)`，配置不同的作用域
不会互相复用进程。

## 脉冲波调度

`batch_runner` 在 `workers > 1` 时可启用 `registration.pulse.enabled` 的
脉冲调度（`registration_pulse.run_pulse_batch`）：批次拆成离散波，波间检测
OTP 派发侧失败聚集。默认第一波只运行一个 canary；整波受阻后，下一波也退回
单账号 canary，避免继续批量消耗邮箱。

阻断判定通过回调要求 `batch_runner` 推进代理池游标。只有游标确实推进时日志才
报告已轮换；代理池只有一个槽位时只报告冷却，不再声称发生代理轮换。已启动账号
仍固定原槽位，只有尚未启动的账号读取新游标。波间延迟与阻断冷却使用可取消的
分片睡眠（见 ADR-0005）。

## Consequences

- `camoucat` 未实现 `release_account_context` / `renew_account_context`，
  池化对它退化为每次全量重启（已知能力缺口）。
- "池禁用"路径每次注册调用 `close_browser_process_pool()`，进程级单例
  在配置翻转时正确重建。

## 2026-12-25 修订：按 context 复用能力准入池，池关闭不伤在途会话

- 进程池只用于 `DRIVERS[driver].supports_context_reuse=True` 的驱动（当前仅
  `playwright`）；Camoucat、Cloak、Browser302 等不支持 context 续建的驱动与
  云端容器一样直接走每会话独立生命周期，不再在池里抛异常退化重启。Camoucat
  默认使用自动清理的临时 profile（除非显式配置 `user_data_dir` 或
  `persist_profile_per_account: true`），不再默认落 `<email>` 持久目录。
- `browser_identity`（每账号邮箱/重试序号）不再触发进程重launch——隔离由每
  账号全新 context 承担；代理变化仍会重launch以隔离出口。池 key 只哈希该驱动
  的 `registration.drivers.<driver>` 段，不再哈希整份 config。
- `BrowserProcessPool.close()` 立即关闭空闲 resident，仍在被线程使用的
  resident 等该次 `session()` 退出时再关闭，共享池重建不再误关其他线程的活浏览器。
- Roxy 自建 profile 恢复 `delete_profile_after_run=True` 默认清理（`_inject_browser_profile`
  不再默认覆盖为 `False`）。
- 浏览器启动前准入改走独立 `browser_slot` 门闩组（默认跨进程 cap=4），
  `AUTH_FLOW` 转换时再切换为 `auth` 组，浏览器冷启动不再占用协议 `auth` 单槽。
