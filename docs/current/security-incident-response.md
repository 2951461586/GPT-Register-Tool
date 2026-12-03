# 凭据泄漏应急响应（泄露即轮换）

本文是**常设流程**，不是某次事故的记录。它回答一个问题：发现一个凭据可能泄漏时，
按什么顺序做什么，以及怎么证明做完了。

历史记录（一次性、带日期）在别处：

- 暴露面核实与处置决定：[`../audits/records/security-exposure-assessment-2026-08-31.md`](../audits/records/security-exposure-assessment-2026-08-31.md)
- 三项凭据的轮换清单：[`../audits/records/credential-rotation-2026-09-01.md`](../audits/records/credential-rotation-2026-09-01.md)

---

## 一、顺序不可交换：先轮换，再清理

```text
判定通道  →  轮换  →  清理  →  验证  →  记录
```

**为什么轮换在最前**：清理历史（`git filter-repo`）只影响主仓库。已经 clone 的副本、
fork、下载过的发布包、抓取过页面的爬虫都不会因此失效。**清理不能让泄露"没发生"，
只有轮换能让泄漏出去的凭据变成废纸。** 反过来先清理，会让团队产生"已经处理完"的错觉。

**唯一例外**：凭据从未离开本机（从未 `git push`，也未进过发布包）。此时清理即闭环，
不必轮换。2026-12-03 核实的本地未推送提交 `d5b41fd` 属于此类：它里面有个一次性诊断脚本，
该脚本在工作树中不存在（`scripts/pick_final_replacements.py`），且内只有三个凭据的
**6 位前缀**，不足以还原。
决定：**不重写历史**，记录在此。重写的风险是实打实的——2026-08-30 那次 `filter-repo`
曾因 safe-delete 钩子清空过 `.git/objects`。

---

## 二、判定泄漏通道（六条，缺一条就等于没查）

根因不是"忘了加 `.gitignore`"，而是**清理动作没有按通道逐个重做**。每条通道都是独立的：

| 通道 | 怎么查 | 判据 |
| --- | --- | --- |
| git 对象与历史 | `python scripts/leak_scan.py --history` | 0 命中 |
| 已跟踪文件 | `python scripts/precommit_guard.py --all` | 0 命中 |
| 工作区硬编码 | `python scripts/scan_hardcoded_secrets.py` | 0 命中 |
| 发布包资产 | `python scripts/scan_release_payload.py <包>` | 0 命中；**清单里没有的项要单独确认** |
| CI 日志与缓存 | Actions 运行记录 + 该 job 是否能读到该文件 | 见下 |
| fork / 镜像 / 包仓库 | GitHub API 查老 sha；抽查 fork；查包仓库 | 任一可取即可取 |

**CI 通道的判据不是"有没有跑过"，而是"那个 job 有没有机会读到文件"**。2026-08-31 的
决定性证据正是这一条：凭据入库的提交落在 `08-22T15:05` 到 `08-30T15:49 UTC` 之间，
而这段时间**一次 CI 运行都没有**——CI 由 push 触发，这些提交从未被推送，日志里自然没有。

**fork 是不可撤回的**。本仓库公开且被 fork 了 187 次，每份 fork 都是旧的完整快照。
删主仓库的路径对 fork 零收益。能真止损的只有两条：轮换凭据，或让被泄漏的标识本身失效
（例如换掉已泄漏的邮箱域名）。

---

## 三、轮换清单

轮换必须在服务商后台操作，只能由凭据所有者完成。**每个凭据一个环境变量**，
这样可以分别签发、不必等所有服务同时就绪。

| 凭据 | 配置位置 | 环境变量 | 换完怎么验证 |
| --- | --- | --- | --- |
| CF Worker admin token | `runtime.json` → `email_registration.cfworker_admin_token` | `CFWORKER_ADMIN_TOKEN` | 取一封邮件 |
| CF Worker API token | `runtime.json` → `email_registration.cfworker_api_token` | （无，单独轮换） | 同上 |
| CPA token | `payment.json` → `cpa_mode.api_token` | `CPA_API_TOKEN` | `--cpa-api-url` 导入一次 |
| SUB2API 登录口令 | `payment.json` → `sub2api.password` | `SUB2API_PASSWORD` | 一次无 token 登录导入 |
| Roxy token | `runtime.json` → `registration.drivers.roxy.api_token` | （无，单独轮换） | 拉起一次浏览器 |
| smailr key | `runtime.json` → `email_registration.smailr.api_key` | `SMAILR_API_KEY` | 收一封 |
| 代理账号口令 | `proxy.json` / `payment.json` 的 URL password 部分 | （无） | 单笔协议支付走一次出口 |

### 一值多用必须先拆分

`cfworker_admin_token`、`cpa_mode.api_token`、`sub2api.password` 曾经是**同一个字符串**。
一处失守等于三处失守，且轮换必须三家同时就绪。现在三处各自支持独立环境变量注入：

```bat
set CFWORKER_ADMIN_TOKEN=<新值>
set CPA_API_TOKEN=<另一个新值>
set SUB2API_PASSWORD=<第三个新值>
```

**不要设成同一个值。** 值一律走环境变量，不要写在命令行里（会进 shell history）。
`$OTHER_NAME` 写法也支持（复用 `sms_tool/phone/config.py` 的既有约定）：
配置里写 `"$CFWORKER_ADMIN_TOKEN"` 表示"读这个变量"。

优先级由 `sms_tool/kernel/env_loader.py::secret_or_env` 定义：
`$OTHER_NAME` 显式间接 > 环境变量 > 配置文件字面量。

**环境变量故意优先于配置文件**——否则"导出变量"这一步在配置文件仍留着旧值时会被无视，
看起来换了实际没换。代价是：上次轮换留下的导出变量会继续生效，所以解析器会在首次覆盖时
打一行提示（只打印变量名，不打印任何值），提示出现就去把它 unset。
轮换完成后**不要把新旧两套同时留着**。

### 三个凭据都必须拆开（本次核实结论）

2026-12-03 全历史扫描的结论是：**上面这些值一个都没有进过 git**。全历史 722 个提交、
45 MB 里非空凭据字段 0 个；`Zhy.…` 只以脱敏形式出现在审计文档中。
所以本轮**没有**因为 git 泄漏而触发的强制轮换。

遗留的真实问题是复用本身：上面那条"一值三用"。它不在本文处理的"泄漏"范畴里，
但它是同一类风险，处置入口只有这里，故一并登记。

---

## 四、清理历史（仅在凭据已推送时才考虑）

```bash
# 备份在前，且必须是完整拷贝
git clone --mirror . ../backup.git
git filter-repo --path <泄漏路径> --invert-paths
git reflog expire --expire=now --all && git gc --prune=now --aggressive
```

执行前必读：

1. **这会重写所有 sha**。之后必须 `push --force-with-lease`，并通知所有协作者重新 clone。
2. **fork 不受影响**。收益只在主仓库，判断是否值得时把这点算进去。
3. **先备份**。2026-08-30 那次 `.git/objects` 被清空过，恢复靠的是备份。
4. 重写后立刻跑 `python scripts/leak_scan.py --history` 确认该路径已不在任何提交里。

---

## 五、验证（缺一步就不算完成）

1. `python scripts/leak_scan.py --history` → `clean`
2. `python scripts/precommit_guard.py --all` → 0 命中
3. `python scripts/scan_hardcoded_secrets.py` → 0 命中
4. 重启桌面端（常驻 Python 进程会缓存配置，改完不重启等于没改）
5. `python chatgpt_phone_reg.py --doctor` 检查环境
6. **单点烟测**：换过哪个凭据，就跑那条链路一次——一封邮件、一次导入、一笔支付。
   跑通不代表换对了，**跑不通一定代表没换对**，这是唯一能发现"新值和配置不匹配"的手段。
7. 确认服务商侧旧值已失效，然后删掉 `.bak` 备份

最后一条容易漏：**旧值失效要主动确认**。服务商后台通常不会在换发时自动作废旧 token。

---

## 六、现行门禁

| 位置 | 脚本 | 覆盖 |
| --- | --- | --- |
| pre-commit + CI | `scripts/precommit_guard.py` | 已跟踪文件：文件名 + 内容 + 代理出口 |
| pre-commit + CI | `scripts/leak_scan.py` | gitleaks，`--staged`（钩子）/ `--history`（CI 独立 job） |
| CI | `scripts/scan_hardcoded_secrets.py` | 工作区源码硬编码 |
| CI | `scripts/scan_sensitive_history.py` | 六个已知路径的最新版本 |
| CI | `scripts/sensitive_field_scan.py` | 日志/输出脱敏 |
| 打包前 | `scripts/scan_release_payload.py` | 发布包：`.gitignore` 拒绝的文件一律不许进包 |

`leak_scan.py` 是唯一能读历史的门禁。规则在 `.gitleaks.toml`：

- 它**被调过**：默认规则在本仓库历史报 711 条，**全部是误报**（公开的 captcha site key、
  OAuth `client_id`、`pk_live_` publishable key、fixture 语料）。一个吵的门禁会被
  `--no-verify` 绕过，等于没有，所以按类别收窄。
- 它补了两条上游没有的规则：`cfat_` 厂商 token 和带口令的代理 URL——正是本仓库实际持有的形状。
- **收窄是有回归测试的**：`tests/governance/test_leak_scan.py::test_config_flags_real_credentials`
  用真实格式的假凭据验证五类仍会被拦下。放宽 allowlist 之前先跑它。

收到 `leak-scan: BLOCKED` 时：

1. **先当它已泄漏**——按本文顺序处置，不要先争论是不是误报。
2. 确认是误报后，才在 `.gitleaks.toml` 的 `allowlist` 加条目，并写一行理由。
3. 把该样例加进 `tests/governance/test_leak_scan.py` 的公共标识用例，防它下次再报。

CI 里它是独立 job（名为 `secrets`），因为它需要 `fetch-depth: 0` 拉全历史，且
**红色意味着"凭据已公开、需要轮换"，不是"测试没通过"**——两种失败的处置完全不同。

---

## 七、未关闭事项

| 事项 | 状态 | 处置入口 |
| --- | --- | --- |
| `cfworker_admin_token` / `cpa_mode.api_token` / `sub2api.password` 一值三用 | **未关闭**，代码已支持拆分 | 本文第三节 |
| `gmail.app_password` 与 `gmail.password` 同值 | **未关闭** | 服务商后台 |
| `kyl_state.json` PII 已公开（183 条，187 个 fork） | **不可撤回** | 仅换邮箱域名可止损 |
| 本地未推送提交 `d5b41fd` 含三个 6 位真实前缀 | **记录，不重写** | 本文第一节例外条款 |
| 硬编码的 Stripe `pk_live_` key | publishable key，公开无害 | 代码质量，非安全问题 |
