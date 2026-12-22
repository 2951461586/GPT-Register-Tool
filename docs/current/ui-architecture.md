# 桌面端（WPF）UI 架构

本文回答「改界面该动哪个文件、哪些逻辑不能留在界面里」。协议与后端行为见
[`registration-and-proxy-architecture.md`](registration-and-proxy-architecture.md)、
[`protocol-payment-enhancement.md`](protocol-payment-enhancement.md)；
物理目录归属见 [`directory-map.md`](../directory-map.md) 第 10/11 条规则。

## 1. 分层与所有权

| 层 | 位置 | 拥有 | 不拥有 |
| --- | --- | --- | --- |
| 应用壳 | `SmsWorkbench/App.xaml(.cs)`、`AppHost.cs`、`Themes/` | 依赖注入容器、启动窗口、全局资源字典合并（令牌 / 字形 / 光暗色板 / 控件样式） | 任何业务流程 |
| 窗口与呈现 | `Views/`（`MainWindow.*` 分部类、`TitleBar`、`TitleBarStatusPill`、`SecondaryTitleBar`、`Sidebar`、`SidebarFooterBar`、`AccountFilterBar`、`AccountGridView`、`WorkbenchConsole`、`WorkflowStepper`、`MotionBehaviors`、`SettingsWindow`、`PaymentBatchWindow`、`ProtocolCardPaymentWindow`、`ProxyPoolWindow`） | 布局、绑定、克制微交互与无边框壳层、窗口级状态（主题/预设、侧栏折叠、分页游标） | 命令语义、HTTP、持久化 |
| 视图模型 | `ViewModels/`（`PoolViewModel`、`TaskListViewModel`、`LogViewModel`、`StatusBarViewModel`、`SettingsViewModel`、`PaymentBatchViewModel`、`ProtocolCardPaymentViewModel`、`ExportViewModel`、`RegisterViewModel`） | 可观察状态、展示格式化、输入校验 | 直接写配置或发 HTTP |
| 服务 | `Services/`（`ConfigStore`、`SettingsService`、`WorkbenchSettingsResolver`、`PaymentBatchService`、`ProtocolCardPaymentService`、`MailboxPoolFileStore`、`WindowThemeService`、`ThemePresetEngine`、`ThemeResourceApplier`、`DesktopAppearancePreference`、`ApplicationPaths`、`FileLauncher`、`LegacyConfigMigration`、`BackendTaskCoordinator`、`BackendBatchCoordinator`、`BackendLogPresenter`、`AccountStatusInterpreter`、`MailBodyFormatter`、`RegistrationRequestBuilder`、`AccountExportAssembler`、`AccountDeleteService`、`AccountRowFactory`、`TransientArtifactCleanup`、`AppVersion`、`VersionComparer`、`UpdateChecker`） | 读写本地配置/池文件、主题预设与 tweakcn CSS 解析、设置与路由解析、组装后端任务与展示解释、迁移旧配置、清理临时凭据 | 解析厂商协议 |
| 后端边界 | `Interop/`（`PythonBackendClient`、`DesktopReadClient`、`BackendResultInterpreter`、`PythonPathResolver`、`SmsVendorPayloadMapper`） | 启动 Python 进程、只读快照、把 JSON 结果翻译成领域对象 | 业务规则 |
| 模型 | `Models/` | 桌面侧契约（`AccountBatchProgress`、`DesktopThemePreference`、`PaymentBatchModels`、`ProtocolCardPaymentModels`、`RegistrationModels`、`SettingsModels`、`SmsProviderCatalog`…）**不含窗口**（窗口在 `Views/` 或 `Dialogs/`） | 与 `SmsWorkbench.Contracts` 重复的定义 |
| 对话框 | `Dialogs/`（`DialogFactory`、`SettingsDialogService`、`RegisterDialogService`、`ExportDialogService`、`SmsProviderDialogService`、`PaymentBatchDialogService`、`ProtocolCardPaymentDialogService`、`ChangeEmailDialogService`、`SetPasswordDialogService`、`AccountBatchProgressDialog`） | 代码构造的对话框：窗口外壳、表单行、动作行、异步信息/确认框 | 业务流程；对话框里不拼 CLI 参数 |

硬边界：界面只**发起**命令并展示结果，注册/支付/邮箱改写全部在 `sms_tool`。
`SmsWorkbench/` 不得内联协议端点、重试策略或代理串解析（Rule 03/05/13；
`scripts/architecture_scan.py` 与 `tests/governance/test_architecture_rules.py` 守着）。

## 2. 启动与资源

`App.xaml` 合并十个字典，顺序即优先级。其中**两套**主题字典各自换：Wpf.Ui 的
`Resources/Theme/*.xaml` 归 `ApplicationThemeManager`，`Themes/Colors.*.xaml` 归
`MainWindow.SwapColorScheme`。

```text
Wpf.Ui.xaml -> Wpf.Ui Theme/Light.xaml -> Themes/Tokens.xaml -> Themes/Glyphs.xaml -> Themes/Colors.Light.xaml -> Themes/Controls*.xaml
基础模板        WPF-UI 主题键（换主题）      间距/圆角/字阶/动效     字形几何            颜色（运行时整体替换）        工作台覆盖样式（基础/按钮/输入/表格/侧栏）
```

| 文件 | 行数 | 内容 |
| --- | ---: | --- |
| `SmsWorkbench/App.xaml` | 39 | `ResourceDictionary.MergedDictionaries`，无内联样式 |
| `SmsWorkbench/Themes/Tokens.xaml` | 105 | 与主题无关的刻度：同心圆角（`Corner.*` / `Radius.*`）、间距、图标光学刻度（`Icon.Size.*` / `Icon.Stroke.*`）、字阶（`Type.Display/Kpi/Title/Subtitle/Data/Body/Mono/Caption/Micro.Size`）、`Font.Ui`（内嵌 `Atkinson Hyperlegible Next` + `Microsoft YaHei UI` 复合栈）、`Font.Mono`、`Size.ScrollBar.*`（8px 轨道 / 4px 滑块）/`Size.Splitter.*` |
| `SmsWorkbench/Themes/Glyphs.xaml` | 132 | 50 个 Tabler v3.50.0 线框字形（`Glyph.*`，MIT）+ 4 个手绘窗口 chrome 字形；全仓清零内联路径与 `Segoe MDL2 Assets`，每个键上方注明来源图标名 |
| `SmsWorkbench/Themes/Colors.Light.xaml` | 104 | 光色：DeepAI 壳层-悬浮画布表面阶梯（`Surface.Chrome/Page/Card/Block/Inset/Terminal` + `WorkspaceFrameOutline`）、3 级文字 + `IconMuted`、紫罗兰聚焦主色（`#6A20D0`）、状态徽章、`Divider`、`ShadowColor`、ComboBox 弹层键 |
| `SmsWorkbench/Themes/Colors.Dark.xaml` | 99 | 暗色，**与光色同一套键**（含深曜石画布 `#141416`、抬升石墨壳层 `#202023`、独立深色日志井 `Surface.Terminal=#111113` 与 `#7C3AED`/`#9D6BFF` 聚焦色） |
| `SmsWorkbench/Themes/Controls.xaml` | 366 | 窗口外壳、`DialogWindow`、滚动条与分隔条重模板、`FocusRingStyle` 与公共呈现模板 |
| `SmsWorkbench/Themes/Controls.Buttons.xaml` | 134 | 主按钮、次按钮、危险按钮与工具栏幽灵按钮样式；四种变体共享同一套由 `MotionBehaviors` 附加属性驱动的 `ControlTemplate` 与瞬时 `Setter` 态切换（无匿名 `BeginStoryboard` 时钟堆积） |
| `SmsWorkbench/Themes/Controls.Inputs.xaml` | 362 | 单行/多行 `TextBox`、`PasswordBox`、`ComboBox`、`CheckBox` 与设置表单输入样式 |
| `SmsWorkbench/Themes/Controls.DataGrid.xaml` | 139 | 账号表与任务表 `DataGrid` 行、表头、单元格与低饱和徽章样式 |
| `SmsWorkbench/Themes/Controls.Sidebar.xaml` | 300 | 侧栏导航与底部工具坞按钮样式（`SidebarNavButtonStyle` / `IconNavButtonStyle` / `SidebarUtilityDockButtonStyle`）、折叠标签与分组标题样式 |

三条规则，来自 WPF 的解析时机与类型而不是口味：

1. **颜色一律 `DynamicResource`，令牌一律 `StaticResource`。** 换主题是替换整个
   `Colors.*` 字典（`MainWindow.SwapColorScheme`），只有 `DynamicResource` 会跟着
   重解析；`Tokens.xaml` / `Glyphs.xaml` 合并在色板之前且不随主题变化，所以
   `Corner.*` / `Type.*` / `Glyph.*` 用 `StaticResource` 是确定性的 —— 顺序写错会在
   首次解析时**硬失败**，而不是静默降级成默认笔刷。
2. **`CornerRadius` 用 `Corner.*`，`RadiusX/Y` 用 `Radius.*`。** 同名不同型
   （`CornerRadius` vs `double`），拿错会在模板加载时抛 `XamlParseException`；
   2026-10-28 实际踩过一次，被 `DesktopWindowSmokeTests` 抓到。
3. **色板键名是对外契约。** `WindowThemeService` 从 `PanelBg`/`TextMain` 取 DWM
   标题栏色，`DesktopWindowSmokeTests` 断言 `SettingsSelectionBg`/`…Border`，所以旧
   键在 `Colors.*` 里保留为别名，不删。
4. **Wpf.Ui 的主题字典必须出现在合并列表里，而且位置有讲究。** Wpf.Ui 4.3.0 的
   `Wpf.Ui.xaml` 只合并控件模板与静态色表，**不含** `Resources/Theme/{Light,Dark}.xaml`；
   而 `ApplicationThemeManager.Apply` 只会替换「Source 同时含 `wpf.ui;` 与 `theme`」
   的那个合并字典，找不到就在写缓存前 `return`。缺这一行时 `Apply` 是**静默 no-op**：
   `GetAppTheme()` 永远 `Unknown`、`Changed` 不触发、未被 `Controls.xaml` 覆盖的
   WPF-UI 模板键（`TextFillColor*Brush`、`MenuItem`/`DataGrid` 禁用态…）全部悬空。
   位置必须在 `Wpf.Ui.xaml` 之后（主题键通过它解析 `SystemAccentColorPrimary`）、
   `Themes/Colors.Light.xaml` 之前（两套字典共有的 `ComboBoxDropDown*` 键由工作台
   色板胜出，否则深色模式会继承 Wpf.Ui 的浅色弹层）。
5. **启动主题只有一条日志。** `MainWindow` 构造函数用 `ApplyStartupTheme(theme, log: false)`
   静默播种色板（供 `DesktopWindowSmokeTests` 这类不走 `App.OnStartup` 的场景），
   `App.OnStartup` 是**唯一**写「启动主题已应用」的调用点。两处都写时，每次启动会先
   打印构造函数的猜测（`Unknown` 不是 `Dark`，于是 `Light`）再打印偏好值（`Dark`）。

`tests/workbench/test_sms_workbench_layout.py` 钉住「根目录只有应用壳」「`Themes/`
是纯资源目录（无 code-behind）」「`Source=` 相对路径必须从 XAML 自身目录可解析」；
`tests/workbench/test_theme_palette_consistency.py` 钉住两套色板的键集与阶梯；
`tests/workbench/test_startup_theme_contract.py` 钉住上面第 4、5 条（合并项及其位置、
日志调用点唯一），行为面由 `DesktopWindowSmokeTests` 兜底（字典真的换、构造函数真的
不打日志）。

## 3. `MainWindow` 的组合方式

`MainWindow.xaml`（127 行）只保留窗口骨架与五个 UserControl 的摆放；
`MainWindow.xaml.cs` 与 19 个 `MainWindow.*.cs` 分部类（共 20 个文件）合计 2,915 行，
按**功能**而不是按控件切分。

| 分部类 / 关联服务 | 行数 | 职责 |
| --- | ---: | --- |
| `MainWindow.xaml.cs` | 243 | 字段/依赖注入、`INotifyPropertyChanged`、窗口生命周期、主题与图标几何 |
| `MainWindow.Commands.cs` | 51 | 工具栏命令（注册、支付、导出、体检）到 `IPaymentBatchService` / 后端的编排 |
| `MainWindow.ContextMenu.cs` | 236 | 账户右键菜单与批量操作 |
| `MainWindow.Detail.cs` | 102 | 详情面板入口委托（面板 XAML 在 `Dialogs/AccountDetailDialog.xaml`，数据在 `AccountDetailAssembler`） |
| `MainWindow.Export.cs` | 125 | 导入/导出流程：选格式 → 收集 → 落盘 → 调用 converter |
| `Services/AccountExportAssembler.cs` | 173 | 行 → TXT 凭据行 / 原始 session JSON；不引用任何 WPF 类型（`ModuleSizeTests` 钉住） |
| `Dialogs/ExportDialogService.cs` | 429 | 导出格式、导出完成、账号批结果面板、导入目标四个 XAML 对话框编排 |
| `Dialogs/SmsProviderDialogService.cs` | 341 | 一键接码对话框：供应商目录、国家/档位、选择写回配置 |
| `Services/AccountRowFactory.cs` | 178 | 后端账号 JSON → `PoolRow`（含 identity 块渲染）；不引用任何 WPF 类型 |
| `Services/BackendRunService.cs` | 129 | 后端运行的**非窗口**部分：捕获流、进度信封折叠、任务行结果 |
| `Services/AccountRefreshPlan.cs` | 122 | accounts 载荷分类（全量/增量/形状漂移）与增量游标预算 |
| `Services/DesktopEgress.cs` | 160 | 桌面进程唯一的直连 HTTP 入口：host 白名单（仅 GitHub Release）、mailbox lane 代理、每请求一行日志 |
| `SmsWorkbench.Contracts/DesktopEgressAllowlist.cs` | 32 | 允许直连的 host 集合（**仅 GitHub Release**；厂商目录已走 Python 通道），仅 HTTPS |
| `Services/AccountDetailAssembler.cs` | 185 | 详情面板的数据：AT 解析、JSON 路径、脱敏明细 |
| `Services/InboxReader.cs` | 43 | 收件箱失败文案与 OTP 提取 |
| `Services/MailboxRowClassifier.cs` | 45 | CFWorker / ReMail / Smailr 行判别（注册与收件箱共用） |
| `Interop/SmsVendorPayloadMapper.cs` | 96 | 后端 `provider-catalog`/`provider-balance` 载荷 → 对话框视图类型 |
| `Models/SmsProviderChoices.cs` | 84 | `SmsProviderCountryChoice` / `SmsProviderPriceTier` |
| `Models/MailItem.cs` | 25 | 收件箱消息模型 |
| `Services/AccountDeleteService.cs` | 88 | 批量删除命令、失败计数与临时文件清理；不引用任何 WPF 类型 |
| `MainWindow.Helpers.cs` | 451 | 剪贴板、对话框、日志落盘与共用小工具 |
| `MainWindow.Inbox.cs` | 148 | 收件箱与邮件详情对话框（窗口在 `Dialogs/InboxDialogWindow.xaml`，判别在 `MailboxRowClassifier`） |
| `MainWindow.Language.cs` | 33 | EN/CN 切换：`Loc` 切换、偏好落盘、刷新缓存的展示串 |
| `MainWindow.Navigation.cs` | 147 | 分页游标、筛选导航与选中行回退 |
| `MainWindow.Payment.cs` | 95 | 支付链接提取与协议绑卡支付窗口入场 |
| `MainWindow.Pools.cs` | 53 | 池文件切池与刷新委托（协调逻辑在 `Services/PoolRefreshCoordinator.cs`，行映射在 `AccountRowFactory`） |
| `MainWindow.Register.cs` | 232 | 注册/接码/测活动作接线：CLI 参数交给 `BackendCommandPlanner`，批次文件交给 `RegistrationRequestBuilder`，选项弹窗交给 `RegisterDialogService` |
| `MainWindow.SetPassword.cs` | 62 | 批量设置密码动作接线：选择账号、弹窗选项、`BackendCommandPlanner.CreateSetPassword`、结果汇总与刷新 |
| `Dialogs/SetPasswordDialog.cs` | 105 | 批量设置密码对话框（代码构建）：并发、强制重置已有密码选项 |
| `Services/RegistrationRequestBuilder.cs` | 115 | 选中行 → 临时邮箱批次文件；不引用任何 WPF 类型（`ModuleSizeTests` 钉住） |
| `Models/RegistrationModels.cs` | 58 | `RegisterOptions` / `ScanOptions` / `MailboxFileSelection` / `PendingMailboxSelection` |
| `Dialogs/RegisterDialogService.cs` | 241 | 一键注册 / 选中邮箱注册 / 账号测活三个 XAML 选项对话框服务 |
| `MainWindow.Shell.cs` | 74 | 托盘驻留、全局热键与外壳设置弹窗（`Dialogs/ShellSettingsDialog.xaml`）接线 |
| `MainWindow.Sidebar.cs` | 225 | 侧栏单次布局 + GPU `TranslateTransform` 滑动动效与底部控制台折叠（不再逐帧修改 `ColumnDefinition.Width`） |
| `MainWindow.SmsProvider.cs` | 18 | 一键接码入口委托（对话框在 `SmsProviderDialogService`） |
| `MainWindow.Tasks.cs` | 327 | 启动自检、任务列表、后端运行与取消（批量删除在 `AccountDeleteService`） |
| `MainWindow.Theme.cs` | 139 | 浅/深/跟随系统三态主题切换：换色板字典 + DWM 标题栏 + `DesktopThemePreference` 落盘 |
| `MainWindow.NavigationState.cs` | 33 | 侧栏「运行中」状态：`ActiveNavKey` DP、pending key 的交接与清除 |
| `MainWindow.Update.cs` | 244 | 版本号展示、自动/手动检查更新与跳转 GitHub Release 下载页 |
| `MainWindow.Workspace.cs` | 64 | 工作区一键备份与恢复动作接线（核心逻辑在 `Services/WorkspaceBackupService.cs`） |

三条阅读要点：

* **窗口自己就是 `DataContext`。** `Pool`、`TaskList`、`LogPanel`、`StatusBar` 是
  `MainWindow` 上的视图模型属性，XAML 里直接 `{Binding Pool.PagedRows}`；没有
  单独的中介 ViewModel。五个 UserControl **都不设置自己的 DataContext**，直接继承
  窗口的，所以抽取没有改动任何绑定路径；窗口只通过 DP 传状态（`Sidebar.IsCollapsed`、
  `AccountGridView.Pool`、`WorkbenchConsole.TaskList/LogPanel`）和方法收回操作。
* **代码后置按名字抓控件。** XAML 里有 34 个 `x:Name`（`AccountGrid`、
  `AccountCardList`、`CompactColumnsToggle`、`TaskGrid`、`LogTextBox`、
  `SidebarColumn`、`SearchClearButton`…），分部类跨文件读写它们 —— 分部类里「本文件
  没有引用」不代表没人用。**新增的控件名一律不直接用生成的字段**：`AccountGridView`
  已把这个约定写在文件头（「per-file analyzers do not see AccountGridView.g.cs」），
  用 `FindName` 装进自己声明的只读字段。
* **副作用都在服务里。** 界面只调用 `IPaymentBatchService` /
  `IConfigStore` / `IFileLauncher` 等接口，
  `AppHost` 负责注入具体实现；视图模型的构造参数因此可测试
  （`tests/SmsWorkbench.Tests/PaymentBatchViewModelTests.cs` 等）。

## 4. 命令与结果路径

```text
按钮 -> MainWindow.Commands（规划） -> *Service（组装 CLI 参数）
     -> Interop.PythonBackendClient（子进程，JSON 行协议）
     -> sms_tool（真正执行）
     <- BackendResultInterpreter（JSON -> 领域对象 / 展示文本）
     <- ViewModel（可观察状态）  <- 绑定  <- XAML
```

* **写**走 CLI：界面不拼 HTTP，只拼命令行；`--json` 输出由
  `BackendResultInterpreter` 解析成 `PaymentBatchModels` 等契约。
* **读**走只读快照：`DesktopReadClient` 消费 Python 侧 `desktop_ipc` 的只读契约
  （Rule 09：IPC writer 在 Python 侧）。
* 进度是事件，不是轮询：`BackendTaskCoordinator` 把 stdout 的 JSON 行转成
  `AccountBatchProgress`，`TaskListViewModel` 消费（Rule 11：进度与并发分离）。
* **代理不进 argv**：计划里仍然拼 `--proxy` / `--proxy-pool` / `--checkout-proxy-pool`
  / `--approve-proxy-pool`（CLI 契约不变、`BackendCommandPlanner` 保持纯函数），但
  `PythonBackendClient` 启动子进程前把这四个值换成
  `SMS_TOOL_PROXY` / `SMS_TOOL_PROXY_POOL` / `SMS_TOOL_CHECKOUT_PROXY_POOL` /
  `SMS_TOOL_APPROVE_PROXY_POOL` 环境变量并从 argv 移除 —— 住宅代理串带
  `user:pass`，而 Windows 上同用户进程可读彼此的命令行。四个 flag 全部登记在
  `sensitive_policy.json` 的 `sensitive_options`，所以任务日志里的参数展示也是脱敏的。
  详见 `PROXY_GUIDE.md` 的 *Desktop transport*。

### 侧栏顶部 Logo 的版本号与更新检查

标题栏（`Views/TitleBar.xaml`，高 38px）坐落于右侧悬浮画布上方，只保留拖拽区、批次运行中动态浮现的脉冲状态胶囊与右侧三个尺寸与动效完全统一的窗口按钮（最小化 / 最大化还原 / 关闭，46×38、10×10 字形、`Icon.Stroke.Chrome=1.15` 描边）。版本号与更新入口收纳在通顶左侧栏顶部 `SidebarBrandLogoButton`：有新版本时 Logo 右上角显示小圆点，点击品牌区域弹出 `VersionPopup`，展示当前版本号、`检查更新` 按钮及有更新时的 `发现新版本` 下载按钮。

| 关注点 | 归属 |
| --- | --- |
| 版本号来源 | `Directory.Build.props` 的 `Version`（默认 `0.0.0`），发布时由 `build_dotnet.ps1 -Version` 盖戳；运行时读 `AssemblyInformationalVersion` → `Services/AppVersion.cs` |
| 昵称 | 未盖戳的构建显示 `dev` 而不是 `v0.0.0`：没人盖的号不是发布 |
| 比较 | `Services/VersionComparer.cs`，按段数值比较（日历版本 `2026.10.28` 用 `System.Version` 会抛或错序） |
| 数据源 | `Services/UpdateChecker.cs`，GitHub Releases API；仓库默认 `2951461586/GPT-Register-Tool`，可用 `GRT_UPDATE_REPO` 覆盖（fork 或测试夹具）；`GRT_UPDATE_TOKEN` 可选，把未认证的 60 次/时提到 5000 次/时 |
| 节流 | 6 小时，缓存写在 `runtime/update_check.json`（含 `etag`）；请求带 `If-None-Match`，`304` 不计配额，只把 `checked_at` 前移 |
| 限流窗口 | `403` 且 `X-RateLimit-Remaining: 0`（或 `429`）→ 读 `X-RateLimit-Reset` / `Retry-After` 写 `retry_after_unix`；窗口内启动和手动点击都**不再发请求**，直接返回 `FromCache` + `rate_limited` + 剩余分钟。单次上限 65 分钟，防时钟偏差把检查钉死 |
| `403` 的两种含义 | `X-RateLimit-Remaining` 仍 > 0（或缺失）记 `forbidden`——secondary limit 或出口地址被封，**等待治不了它**，所以文案是「请求被 GitHub 拒绝」而不是「稍后再试」 |
| 失败 | 一律返回结果对象，不抛异常（离线 / 限流 / JSON 畸形）；手动检查才弹提示，自动检查静默。纯网络失败**不写窗口**（重试零成本），只有带窗口的拒绝才落盘 |
| 手动检查 | `MainWindow.Update.cs` 的 `CheckUpdatesCommand`（点版本号）；启动时 `Loaded` 跑一次自动检查。`force` 只跳过 6 小时节流，跳不过限流窗口 |
| 打开下载页 | `OpenReleaseCommand` → 既有的 `OpenUrl`（只放行 http/https） |

四条不变量：**自动检查不打扰**（无更新或失败都不弹 snackbar）、**缓存答案要标注是缓存**
（`UpdateCheckResult.FromCache`，UI 才能区分"昨天是最新"和"现在是最新"）、
**绝不自动下载或替换文件**——桌面端是"exe + Python 核心"的形态，更新只能是跳转下载页，
**已声明的限流窗口优先于任何点击**（host 已经说了什么时候才答，再问只会花掉下一个窗口的第一次请求）。

图标来源：`Themes/Glyphs.xaml` 的 50 个功能图标取自
[tabler-icons](https://github.com/tabler/tabler-icons) v3.50.0（MIT），逐条照抄上游
`icons/outline/<name>.svg` 的 `d` 属性，键上方注明来源图标名，便于对库复核；
窗口最小化 / 最大化 / 还原 / 关闭四个字形手绘于 0..10 坐标栅格（OS chrome，1.15px 描边对齐像素栅格）。

### 启动时主题的唯一来源（2026-10-28）

亮/暗由 `runtime/desktop_theme.txt` 决定：`App.OnStartup` 读它 →
`ApplicationThemeManager.Apply(theme)` → `MainWindow.ApplyStartupTheme(theme)`
（后者负责换色板字典与主题图标）。**不要**改用
`ApplicationThemeManager.GetAppTheme()` 作为启动依据 —— WPF-UI 的文档写明它在失败时
返回 `ApplicationTheme.Unknown`，而 Unknown 不等于 Dark，于是暗色安装每次启动都会被
悄悄刷回浅色板（实测日志：`启动主题已应用: Light` 紧跟着 `启动主题已应用: Dark`）。
构造函数的 `GetAppTheme()` 只作为测试/设计时的兜底。语言同理：`desktop_language.txt`
在 `MainWindow` 构造之前由 `Loc.SetLanguage` 应用。

### 三条面板布局约束（2026-10-28，均由界面实报倒查）

- **多行文本必须用 `MultilineTextBox` 样式**。隐式 `TextBox` 样式为了单行输入把
  `Height` 定成 32；本地 `MinHeight` **不能取消**样式里的 `Height`，只会把它抬高。
  日志区因此长期是固定 220px，行高不足时底部（连同滑块末端）被裁掉。多行区域一律
  套 `MultilineTextBox`（把 `Height` 重新设为 `NaN` = Auto），高度交给 Grid 行。
- **`SystemColors.ControlBrushKey` 是 WPF 的漏网之鱼**。`DataGrid` 自带模板用它在两条
  滚动条之间画一个不透明方块，且不理会主题色板；小窗口出现横向滚动条时，那块浅灰正好
  落在纵向滑块的末端，看起来像"滑块底部被遮挡"。`AccountGridView` 在自己的资源里把它
  覆盖为 `Transparent`。
- **位图缩放到小尺寸必须显式指定采样模式**。侧栏 Logo 曾在 22px 上用默认双线性缩放
  1024×1024 的 PNG（更早还是从 `app-icon.ico` 取帧，帧选择与 22px 无关）。现在用 PNG +
  `RenderOptions.BitmapScalingMode="HighQuality"` + 40px 底板内取偶数 24px。

这三条都有 XAML 结构守卫（`tests/workbench/test_sms_workbench_layout.py`），因为编译器
看不到任何一条。

### 徽章与圆角的两条硬约束

- **徽章底色/字色是低饱和矿物灰调**：`Badge*Bg` 为同色相柔洗、`Badge*Fg` 为低彩度矿物前景色（配 `Medium` 字重），六列状态并排时靠**色相**静默区分而不刺眼。改动后需验证徽章内文字对比度 ≥ 4.5:1（当前最差 **5.28:1**，暗色 Danger）。
- **`CornerRadius` 不得超过短边的一半**：WPF 不像 CSS 那样夹取半径，半径超过短边一半时
  四角弧线互相重叠，矩形会被画成**透镜（两头细中间粗）**。因此 3px 细条（选中竖条、
  分隔条手柄）用 `Corner.Hairline`(1.5)，4px / 6px 滚动条滑块分别用 `Corner.ThumbRest`(2) /
  `Corner.ThumbHover`(3)；弹层与下拉框严格遵循同心圆角（`Corner.Md=8` + `Padding=4` → `Corner.Xs=4`，`Corner.Lg=10` + `Padding=4` → `Corner.Sm=6`）。

### 徽章配色只读机器态（支付资格，2026-10-28）

其余徽章仍把**展示文案**喂给 `StatusSeverityConverter` 做子串匹配，因此每加一个
标签都要在两种语言里各加一条规则 —— 支付资格列就是这种做法的受害者：实测 2026-10-28，
只有 `AT失效` / `检测失败` 能命中，`可用` / `无可用方式` / `无0元优惠` / `币种不符` /
`出口被拒` / `未确定` 全部落回中性灰 `BadgeNeutralFg`(#57606A)。

该列改为由 `payment_qualification_state`（`sms_tool/payment/qualification_states.py`
的六态机器码）决定颜色，`PaymentQualificationSeverityConverter` 采用 MultiBinding：
`state`（权威）+ `label`（仅用于 state 字段出现之前写入的旧行回退）。映射：

| state | 徽章 |
| --- | --- |
| `eligible` | success（可用·方法） |
| `ineligible` | warn（无可用方式 / 无0元优惠 / 币种不符 / 地区不符） |
| `egress_denied` | warn（出口被拒：什么都没学到，换出口重试） |
| `auth_invalid` | danger（AT失效） |
| `probe_failed` | danger（检测失败 / 风控拦截） |
| `unknown` | info（未确定） |

这与 §4.1 的方向一致：判定读机器态，展示文案只是展示。守卫在
`tests/SmsWorkbench.Tests/AccountGridPresentationTests.cs`。

### 4.1 状态判定与展示的分界

账号行的文字是**展示**：`Loc.T` 在英文界面返回英文标签。因此：

* 判定（是否已注册 / 是否需要关注 / 能否导出）**不得**比较展示串的字面量，
  否则切换语言会改变行为（实测：英文下注册计数归零、已注册邮箱被重新排进批次）。
  判定统一走 `Loc.DisplayContains(text, marker)`：它对**每种已投放语言**的形态
  都匹配，且与当前语言设置无关；守卫在
  `tests/governance/test_wpf_localized_decision_guard.py`。
  它的词表按 **marker 与词条的两个方向**展开（`StartsWith` 覆盖标签族，如 `已导入`
  → `已导入CPA`；`EndsWith` 覆盖限定词，如 `失败` → `网络失败`）。只做单向曾经
  又造出同形的语言不对称：中文 `网络失败` 命中 `失败` 而需要关注，英文
  `Network failure` 里没有 `Failed`，于是同一行在英文界面下**静默漏出**关注筛选
  与关注计数（`network_failed` / `mailbox_failed` 两个机器码，2026-10-26 实测）。
  同一根因也体现在徽章颜色上：`StatusSeverityConverter` 的英文危险词表原只有
  `Failed`，现补 `failure`。
* **已 pin 的分类缺口（非语言问题）**：`auth_state_failed` 渲染成 `会话失效` /
  `Session invalid`，两种语言都不含关注 marker，所以它**不在**关注筛选/计数里，
  尽管徽章把它画成危险色。是否让“会话失效”计入关注属于**产品决定**，
  `LocalizedStatusDecisionTests.A_session_invalid_row_is_a_pinned_attention_gap`
  显式钉住现状，避免被误当成已覆盖。
* **2026-11-20 起判定改读机器态。** `Models/AccountMachineState.cs` 是唯一归属：
  `StatusSaysRegistered` / `NeedsRegistration` / `NeedsAttention` / `CanExport`
  与五个徽章色（`StatusSeverity` / `AccessTokenSeverity` / `RefreshTokenSeverity` /
  `TwoFactorSeverity` / `PromotionSeverity`）都从 `registration_status`、
  `refresh_token_status`、`at_probe_status_code`、`promotion_state`、
  `payment_qualification_state` 与 TOTP 布尔取值。
  * `PoolRow` 暴露 `StatusSeverity` 等计算属性，XAML 直接绑定，不再路过
    `StatusSeverityConverter`；该 converter 只剩**遗留行回退**（没有机器字段的
    旧 session），规则与 `PaymentQualificationSeverityConverter.SeverityFor`
    同形。`PoolRow` 同时从 `MainWindow.xaml.cs` 搬到 `Models/PoolRow.cs`。
  * 四个谓词（`RegistrationStatusPresentation.NeedsAttention`、
    `PoolViewModel.IsRegistered`、`RegisterViewModel.HasRegisteredAccountState`、
    `ExportViewModel.IsImportable`）改为委托机器态；`Loc.DisplayContains` 只出现在
    回退分支里。
  * `NeedsAttention` 自 2026-12-16 起也把 `promotion_state=auth_invalid` 的行
    计入“异常/待处理”：优惠检测按契约不写 `accounts.status`，之前这类行只有红色
    优惠徽章却不进待处理。由 `AccountMachineStateTests` 钉住。
  * 机器值优先于文案，且方向是双向的：`registration_status=pending` 的行即使文案
    仍是 `已注册` 也**不**计入已注册（陈旧文案不再掩盖未完成的行）；反之
    `registration_status=registered` 的行即使文案被改写成任何语言目录里都不存在
    的形态也照常计入。由 `tests/SmsWorkbench.Tests/AccountMachineStateTests.cs` 钉住。
  * 顺带修掉一个实测缺陷：RT 徽章此前拿**原始码**（`no_rt` / `oauth_present`）去匹配
    中英文展示串，一个都匹配不上，缺 RT 的行渲染成中性灰；现在按码取色，
    `no_rt` / `missing` → danger。
  * 立项文档 `docs/audits/plans/plan-2026-10-25-wpf-row-status-decoupling.md` 状态改为
    已落地，落地记录见其文末。
  * `at_probe_status_code` 是**读时推导**的字段，不是存储值：payload 由
    `desktop.read._access_token_probe_status_code` 按时间戳在
    `account_scan.token_probe` / `token_probe` / `scan.token_probe` /
    `quota.last_result` 之间取最新的一条。2026-11-20 起 `mark_quota_status`
    不再写任何拷贝（此前它只存 200，扫描治活账号不经它，于是 5 行的 401 拷贝
    比 200 活得久）；`scripts/repair_stale_probe_markers.py` 清掉了存量拷贝，
    且拒绝任何会让推导结果改变的行。状态列的同一轮修复见
    [`current/account-health.md`](account-health.md) 的 Result semantics。

## 5. 主题与配色

光/暗是**两个字典**（`Colors.Light.xaml` / `Colors.Dark.xaml`，同一套键）。
`MainWindow.SwapColorScheme` 用 **pack URI**（显式命名 assembly）替换合并列表里的
色板条目 —— 相对 URI 在 `dotnet test` 宿主里会「找不到资源」，2026-10-28 实际踩过。
所有 `DynamicResource` 随之重解析，**已打开的窗口不必逐个刷**；换成字典之前这里有
约 120 行 `SetBrush("#hex")`，且必须靠 `ApplyToOpenWindows` 追着刷。
`WindowThemeService.Attach(Window)` 在子弹窗构造期统一完成三件事：
1. 在 `SourceInitialized`（HWND 首帧绘制前）写入 DWM 标题栏颜色，避免深色模式开窗闪白；
2. 统一下发 `Font.Ui`（内嵌 `Atkinson Hyperlegible Next` + `Microsoft YaHei UI` 复合栈）、`Type.Body.Size` 与 `Ideal` + `ClearType` + `Fixed` 2D 对称清晰渲染（适配无微调 TTF，避免 `Display` 模式一维网格拟合带来的英文字形毛刺）；
3. 在 `Closing` 阶段主动激活可见的 `Owner`，避免关闭子弹窗后主窗口被 Win32 压到后台。
`ApplicationThemeManager.Apply` 仍然要调，那是 Wpf.Ui 自有控件的主题；
`DesktopThemePreference`（`Models/`）负责落盘。

2026-11-22 视觉重构（参考 DeepAI Code Desktop 设计体系）：
1. **排版**：`SmsWorkbench/Assets/Fonts/` 内嵌 SIL OFL 1.1 `Atkinson Hyperlegible Next`（400/500/600），与 `Microsoft YaHei UI` 组成 `Font.Ui` 复合字体栈；全站切换为 `Ideal` + `ClearType` + `Fixed` 2D 对称抗锯齿；KPI 指标、表格数据列与状态栏全面启用 `Typography.NumeralAlignment="Tabular"` 等宽数字。
2. **SVG 图标**：统一 `Icon.Size.*` / `Icon.Stroke.*` 光学线宽令牌与 `IconMuted` 常态退后色，清零 `PaymentBatchWindow` 的 `Segoe MDL2 Assets` 与 5 处内联路径，新增 `Glyph.Copy/Backup/Restore/Inspect/PanelLeftClose/PanelLeftOpen/Terminal/ListTasks` 等 16 个 Tabler 字形解除语义复用。
3. **壳层-画布配色（Scheme A）**：主窗口外框与通顶侧栏共用 `Surface.Chrome`（光 `#EEEEEE` / 暗 `#202023`），右侧工作区为带 `WorkspaceFrameOutline` 的圆角悬浮画布（光 `#F5F5F6` / 暗 `#141416`），日志井独立为 `Surface.Terminal`（光 `#FAFAFA` / 暗 `#111113`），主动作/聚焦态使用 DeepAI 紫罗兰高光（光 `#6A20D0` / 暗 `#7C3AED`），结构层保持中性，6 列状态徽章采用低饱和矿物灰调（≥ 5.28:1）；`ComboBox` / 右键菜单 / 弹层收敛为同心圆角并将阴影抽入 `ShadowColor`。
4. **模块布局**：通顶侧栏（展开 240px / 折叠 64px，折叠态伸缩按钮与导航图标中心严格像素对齐）拆出 Sticky Footer 固定「取消批次 / 设置 / 外壳·主题·语言」；顶栏收敛至 38px 并展示运行中脉冲胶囊；4 个 KPI 卡片（总记录 / 有试用 / 已注册 / 异常待处理，其中 `异常/待处理` 仅计入注册异常/未完成状态，RT 未获取不计入）压至 48px 并全部支持点击联动 `Pool.ScopeFilter`；账号表「创建时间 / 更新时间」列增宽至 176px；`WorkbenchConsole` 重构为「实时日志 / 任务队列」单栏分段切换 + 一键折叠抽屉，实时日志默认保持尾随最低行且允许自由拖动滑块暂停尾随，工具栏提供一键「跳至底部」按钮恢复尾随并直达末行；滚动条收细至 8px 轨道 / 4px 滑块。
5. **2026-12-02 帧率与交互性能加固**：侧栏伸/缩改由 `MainWindow.Sidebar.cs` 做**单次布局 + GPU `TranslateTransform` 合成器滑动**（`SidebarSlide` / `WorkspaceSlide`），彻底消除逐帧修改 `ColumnDefinition.Width` 导致的 `DataGrid` 全表重排；`Controls.Buttons.xaml` 四类按钮合并为单一 `ControlTemplate` 并改用瞬时 `Setter` 态切换（清除匿名 `BeginStoryboard` 时钟堆积）；`MotionBehaviors.cs` 与主题色板切换采用冻结笔刷/低分配路径；`WorkbenchConsole` 日志 `TextBox` 改用 `NoWrap` 消除长日志折行重算。
6. **2026-12-22 取消批次二次确认**：侧栏「取消批次」在运行中弹 `DialogFactory.ShowConfirmAsync` 确认（`MainWindow.Navigation.cs::CancelBatchAsync`），确认后先记「正在取消当前批次…」并 `await backendTasks.WaitForIdleAsync()`，等协作取消收尾后再记「已取消当前批次。」；确认期间若有其它启动动作，入口只对 `IsCancelling` 的批次等待（≤35s）后继续启动，不再误报「已有批次正在运行」。
`tests/workbench/test_theme_palette_consistency.py` 守卫双色板键对等、表面阶梯、`Surface.Terminal` 方向、`DynamicResource`/`StaticResource` 全仓解析与 `SidebarHover` 对比度。

配色的判定规则（结构用明度分层、颜色只给状态）与逐阶段证据见
[`plan-2026-10-28-wpf-visual-system.md`](../audits/plans/plan-2026-10-28-wpf-visual-system.md)；
源码里的事实归属是 `Themes/Controls.xaml` 的样式与 `Themes/Colors.*.xaml` 的键。

## 6. 测试与门禁

| 门禁 | 覆盖 |
| --- | --- |
| `tests/SmsWorkbench.Tests/DesktopWindowSmokeTests.cs` | 真实 `App` + `InitializeComponent()`，在 STA 线程打开设置/支付/主窗口，断言模板、`FindResource("SettingsSelectionBg")`、`PasswordBoxBinding` 往返；**这是资源字典与样式唯一的运行时证据** |
| `tests/workbench/test_sms_workbench_layout.py` | 根目录只放应用壳；角色目录集合；`Themes/` 是纯资源目录；XAML `Source=` 相对路径必须可解析 |
| `tests/workbench/test_localization_catalog.py` | 每个 `{loc:Tr}` / `Loc.T` / `Loc.F` 键都有英文；XAML 文本属性不得留中文；**`MessageBox.Show`、`Notify*`、`DialogFactory.Show*Async`、`Content`/`Text`/`Title` 等属性直接写字面中文即失败**（2026-10-25 新增，此前这类字符串静默漏了 25 条） |
| `tests/SmsWorkbench.Tests/BackendCommandPlannerSurfaceTests.cs` | `BackendCommandPlanner` 中「无生产调用方」的 builder 集合被冻结：新增死代码、接线、删除都要显式改白名单，且每个条目必须在 doc comment 里写明。**白名单自 2026-11-20 起为空白**——最后 6 个 test-only builder 已删除（它们声称唯一记录着 CLI 契约，但 `docs/current/cli-reference.md` 由 parser 生成，已单一权威） |
| `scripts/dotnet_warning_ratchet.py` | C# 构建告警零基线（见 [`dotnet-gates.md`](dotnet-gates.md)） |
| `dotnet test GPTRegisterTool.slnx -c Release` | 869 个测试（CI 必跑；含 `DesktopWindowSmokeTests`、`ModuleSizeTests` / `PartialSizeTests`） |

`SmsWorkbench.Tests` 里没有 UI 自动化：所有窗口级断言都在真实布局对象上做
（`ActualWidth`、`Template.FindName`、`FindVisualChildren`），不做像素比较。

## 7. 已知缺口与下一步

0. **全部 14 个对话框已完成 XAML 化。** `Dialogs/` 下的 `AccountBatchProgressWindow`、`AccountDetailDialog`、
   `AccountScanResultDialog`、`ChangeEmailDialog`、`ExportCompleteDialog`、`ExportFormatDialog`、
   `ImportTargetDialog`、`InboxDialogWindow`、`InfoConfirmDialogWindow`、`RegisterOptionsDialog`、
   `ScanOptionsDialog`、`SelectedRegisterOptionsDialog`、`ShellSettingsDialog`、`SmsProviderDialog`
   均采用独立 `.xaml` 模板（`DialogFactory` 仅保留打开 XAML 弹窗的薄辅助入口），行为经
   `DesktopWindowSmokeTests` 在真实模板上断言：格式选择器 9 个 tag 与 CPA 预选、详情面板 4 个按钮各自只到一个
   command、`CanStart=false` 时「开始接码」不可确认。新增的 `SetPasswordDialog` 为代码构建窗口
   （`Dialogs/SetPasswordDialog.cs`），复用同一套主题资源与本地化键。


1. **`MainWindow.xaml` 已从早期 874 行收敛至 127 行骨架（A0–A5 全部落地）。**
   五个控件：`TitleBar`、`Sidebar`、`AccountFilterBar`、`AccountGridView`、
   `WorkbenchConsole`；`MainWindow.WindowChrome.cs` 与 `Themes/MainWindowResources.xaml`
   已删除，窗口级样式/转换器分别归入各自的控件字典或 `Themes/Controls.xaml`。
   完整 seam 记录与剩余阶段（B3/B4 已落地）见
   [`plan-2026-10-24-mainwindow-and-handlers-decomposition.md`](../audits/plans/plan-2026-10-24-mainwindow-and-handlers-decomposition.md)。
   code-behind 对窗口内控件的按名访问只剩 **3 个**（`SidebarColumn`、
   `Chrome`（模板内）、`SnackbarPresenter`）；其余状态都走 DP 或方法
   （`Sidebar.IsCollapsed`、`AccountGridView.SelectedRow/ClearSelection`、
   `WorkbenchConsole.ScrollToLast/TryAppendLogLine`）。`DesktopWindowSmokeTests`
   已为每个控件补了运行时断言（筛选条清除按钮的可见性往返、标题栏三按钮、
   侧栏折叠路由、账号表列/上下文菜单、控制台布局）。
2. **`MainWindow.Commands.cs` 等分部类没有单测**：它们能测的部分（参数规划）应
   沉进 `Services/`，界面只保留「取值 → 调用」。
3. ~~**`Themes/Controls.xaml` 的滚动条模板仍绑着具体像素**~~ —— 2026-10-28 已收口：
   轨道 12 / 滑块 6（最小长度 18）与分隔条手柄改为 `Size.ScrollBar.*` /
   `Size.Splitter.*` 令牌；滑块 hover 时变粗 1px 并用 `TextMuted`，拖拽时 `TextSub`，
   分隔条手柄 `Opacity=0`，仅 hover/拖拽时显形（拖拽染 `Primary`）。

## 8. 事实归属

| 事实 | 权威位置 |
| --- | --- |
| 颜色令牌与控件样式 | `SmsWorkbench/Themes/Colors.{Light,Dark}.xaml` / `Controls.xaml` |
| 刻度与字形 | `SmsWorkbench/Themes/Tokens.xaml` / `Glyphs.xaml` |
| 侧栏运行中状态 | `Views/MainWindow.NavigationState.cs` + `Sidebar.ActiveKey` |
| 资源合并顺序 | `SmsWorkbench/App.xaml` |
| 窗口布局与绑定 | `SmsWorkbench/Views/MainWindow.xaml` |
| 命令规划 | `SmsWorkbench/Views/MainWindow.Commands.cs` + `Services/` |
| 后端 JSON → 领域对象 | `SmsWorkbench/Interop/BackendResultInterpreter.cs` |
| 只读桌面契约 | `SmsWorkbench/Interop/DesktopReadClient.cs` + Python `desktop_ipc` |
| 行状态判定（已注册 / 需注册 / 需关注 / 可导出 / 徽章色） | `SmsWorkbench/Models/AccountMachineState.cs`（机器态优先，遗留行回退到 `Loc.DisplayContains`） |
| C# 构建告警基线 | `scripts/dotnet_warning_ratchet.py` |

## 9. 外壳能力：主题三态 / 托盘 / 仪表盘 / 工作区

这一层是「窗口的外面」——它不属于任何业务面板，但决定长跑批次能不能活着。

| 能力 | 文件 | 契约 |
| --- | --- | --- |
| 主题三态 | `Models/DesktopThemeMode.cs`、`DesktopThemePreference.cs`、`Views/MainWindow.Theme.cs` | 持久化的是**模式**（`System`/`Light`/`Dark`），不是解析后的色板；`System` 由 `SystemThemeWatcher` 持续跟随，回调经 `ApplicationThemeManager.Changed` 把工作台色板一起换掉。侧栏按钮循环 `Light -> Dark -> System` |
| 托盘 + 关闭到托盘 | `Services/TrayIconService.cs`、`Services/CloseToTrayPolicy.cs` | `Shell_NotifyIcon` + 隐藏工具窗口（不引入 WinForms：一个 16px 图标不值得第二套 UI 栈，且消息窗口收不到 `TaskbarCreated`）；关闭时隐藏，只有托盘「退出」才真关 |
| 全局热键 | `Services/GlobalHotkeyService.cs` | `Ctrl+Alt+R` 显示/隐藏；注册失败只警告（组合可能已被占用），绝不阻塞启动 |
| 吞吐/成功率仪表盘 | `ViewModels/MetricsViewModel.cs`、`Views/Sparkline.cs` | 数据源是同一条 `BackendProgressEvent` 流（每个账号一个 terminal 事件），滚动窗口 10 分钟 / 10 秒一格；`cancelled` 不计入分母。**失败分类**按事件自带的 `FailureClass` 分桶（机器名原样显示，与日志可 grep 的词汇一致），无分类的归入本地化「未知」桶；没有失败时整段隐藏 |
| 池页内联测速 | `ViewModels/ProxyPoolViewModel.cs::MeasureRowAsync` | 复用单代理测试通道写回**该行**，不重建表格（保住选中、滚动与其它行的筛查结论） |
| 外壳开关（可关） | `Models/DesktopShellPreference.cs`、`Views/MainWindow.Shell.cs` | `runtime/desktop_shell.json` 存 `{tray, hotkey}`，默认都开；关掉托盘后「关闭」即退出（`CloseToTrayPolicy` 自然返回 false），关掉热键后 `Dispose` 释放注册 |
| 工作区备份/恢复 | `Services/WorkspaceBackupService.cs` | 显式白名单（配置 shard + 账号库 + 两个 UI 偏好）**加上配置里 `email_registration.token_file` 指向的邮箱池文件**；manifest 同时充当恢复时的允许名单；恢复前把现有文件复制到 `runtime/restore-<ts>/`，并做 zip-slip 双重校验 |

三条不变式，各有守卫：

1. **关闭 ≠ 退出。** `CloseToTrayPolicy` 的真值表是纯函数并被单测钉住；窗口级行为由 `DesktopWindowSmokeTests` 覆盖（有图标 → 隐藏且不销毁；托盘退出 → 真关且释放热键）。
2. **仪表盘只读事件，不猜日志。** 指标全部来自结构化 `BackendProgressEvent`；窗口算术显式接受 `nowUtc`，因此可以在不睡眠的情况下测过去。
3. **备份是白名单，不是目录复制。** `WorkspaceBackupServiceTests` 断言日志/缓存不会进包、恢复不会写出到根目录之外。

`scripts/broad_except_ratchet.py` + `scripts/broad_except_baseline.json` 是新增的 Python 侧闸门（
`tests/governance/test_broad_except_ratchet.py` 保护它），按三层判定（约束本身见
[Rule 26](../rules/rule-26-broad-except-marker.md)）：

* `whitelist`——**设计上就需要**宽泛处理的文件，每条必须写 `reason`，且声明的 `broad`/`silent` 数字
  必须等于实测值（目前 9 条：代理桥接清理、浏览器进程回收、desktop-serve 请求隔离、日志初始化、
  注册阶段的 finalize/handlers/preflight/probe，以及厂商适配器的清理点）。理由为空即失败，
  文件已没有宽泛处理器仍留在名单里也失败（那是过期许可），理由是旧的但计数变了同样失败——
  条目里的数字是复核者当时看到的证据，对不上说明文件在批准之后又动过。`--write` **不会**刷新这两个
  数字：只能重新测量、重新复核。
* `policy`——全局预算（`max_broad`/`max_silent`）与按 lane 的预算（协议注册 lane 的 `max_silent` 钉在 0）。
  只冻结单文件，等于允许“A 文件删一个、B 文件加一个”；预算堵住这条路。
  每次**刻意提高**上限都要在 `policy.budget_history` 留一条，并引用 `docs/audits/landings/` 下的复核记录
  （记录文件不存在则测试失败）。`--write` 会重新测量预算，但保故 `lanes` 与 `budget_history`——脚本可以重新测量，
  不可以重新决策。
* `files`——其余文件的冻结额度，是债务不是背书，只应下降。

宽泛处理器若确实要保留，写 `# broad-except: compat`（必要时补一句为什么此处不能失败）。这个标记是**给人看的**，
ratchet 用 AST 计数、**不读任何注释**；所以注释买不到额度，删注释也降不下计数。

和 `dotnet_warning_ratchet.py` / `pyright_ratchet.py` 同一套思路：先冻结、再加预算、最后逐条白名单化。
