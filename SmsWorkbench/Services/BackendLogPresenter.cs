using SmsWorkbench.Localization;

namespace SmsWorkbench.Services
{
    /// <summary>
    /// Turns raw backend stdout into the operator-facing log panel story.
    ///
    /// stdout is the desktop IPC channel: result envelopes, per-run prints and
    /// pretty-printed JSON reports all share it. Machine consumers parse the
    /// raw stream (BackendJsonProtocol, the scan-result dialog) upstream of
    /// this presenter, so folding here is display-only. What the panel keeps:
    /// staged `[*]`/`[!]` lines, batch banners translated into stage headers,
    /// one folded line per JSON block instead of dozens of raw JSON lines, and
    /// nothing from the known hot-path noise sources (see
    /// <see cref="NoiseLinePrefixes"/>).
    ///
    /// Why the noise rule is a denylist and not an allowlist: the obvious
    /// allowlist -- keep only `[*]`/`[!]`/`[-]` lines and anything containing
    /// CJK -- also drops lines the operator genuinely needs, e.g. Python's
    /// `Skipped: phone number already registered, not saving to database`,
    /// which carries no marker and no Chinese but explains a missing row. The
    /// noisy emitters, by contrast, are a fixed and enumerable set.
    /// </summary>
    public static class BackendLogPresenter
    {
        private const string EnvelopePrefix = "@@SMSWORKBENCH_V2@@";

        /// <summary>Whole-line prefixes the panel never shows.
        ///
        /// Every entry fires per account per stage, so 26 accounts of
        /// `Existing account ...` step tracing is ~150 lines that carry
        /// nothing an operator can act on. Matched as a prefix and never as a
        /// substring: `Email OTP validate: ... 403 {...}` has to survive,
        /// because for some deactivated accounts that line is the only place
        /// the reason is spelled out.</summary>
        /// <summary>Known registration stage ids mapped to their Chinese display keys.
        /// Values live in <see cref="StringsEn"/> and are pinned by a unit test.</summary>
        public static readonly IReadOnlyDictionary<string, string> RegistrationStageKeys =
            new Dictionary<string, string>(StringComparer.Ordinal)
            {
                ["started"] = "开始注册",
                ["mailbox_ready"] = "邮箱就绪",
                ["identity_ready"] = "准备身份与设备",
                ["sentinel"] = "准备 Sentinel 令牌",
                ["browser_session_open"] = "建立云浏览器会话",
                ["auth_flow"] = "授权登录流",
                ["browser_navigate"] = "打开注册页面",
                ["browser_signup_ready"] = "等待注册表单就绪",
                ["browser_email_fill"] = "填写邮箱地址",
                ["auth_flow_retry"] = "重试授权页面加载",
                ["user_register"] = "提交注册信息",
                ["email_otp_send"] = "发送邮箱验证码",
                ["email_otp_wait"] = "等待邮箱验证码",
                ["email_otp_validate"] = "校验邮箱验证码",
                ["create_account"] = "创建账号",
                ["create_account_retry"] = "重试补全资料",
                ["auth_session"] = "获取登录会话",
                ["access_token_probe"] = "探测 AT 可用性",
                ["totp_enroll"] = "绑定 2FA 验证器",
                ["totp_bind_api"] = "绑定 2FA 密钥",
                ["twofa_relogin_start"] = "2FA 后重新登录",
                ["twofa_relogin_nav"] = "2FA 后打开重登页面",
                ["twofa_relogin_email_fill"] = "2FA 后填写重登邮箱",
                ["twofa_relogin_email_wait"] = "2FA 后等待邮箱提交响应",
                ["twofa_relogin_otp"] = "2FA 后获取登录验证码",
                ["twofa_mint_session"] = "签发 2FA 后新会话",
                ["finalize"] = "收尾与保存",
            };

        private static readonly string[] NoiseLinePrefixes =
        {
            "Protocol diagnostic[",
            "Existing account ",
            "Redirect[",
            "Signup username continue:",
            "Email verification page",
            "code:",
            "[*] Protocol auth session refreshed",
            "[*] Waiting for protocol auth session",
            "[*] Auth session refreshed",
            "[*] Waiting for auth session",
            "[*] Codex OAuth protocol stage",
            "[*] Passwordless OTP send",
            // Same emitter as the Passwordless pair above, different noun:
            // one fires per resend, the other per "still waiting" poll.
            "[*] Email OTP resend",
        };

        /// <summary>Whether a line comes from a known hot-path noise source.
        ///
        /// Leading progress dots are stripped before matching: dots are written
        /// with `end=""`, so a dot run can still glue itself to the head of a
        /// line when a worker flushes mid-poll. Stripping keeps the denylist
        /// effective even if the Python-side dot suppression is bypassed.
        /// </summary>
        public static bool IsNoiseLine(string trimmed)
        {
            if (trimmed.Length == 0)
                return false;
            string stripped = trimmed.TrimStart('.').TrimStart();
            if (stripped.Length == 0)
                return true;
            foreach (string prefix in NoiseLinePrefixes)
            {
                if (stripped.StartsWith(prefix, StringComparison.Ordinal))
                    return true;
            }
            return false;
        }

        /// <summary>Friendly task-start line; full CLI args stay in the task
        /// grid and the file log, not in the panel.
        ///
        /// Rendered as a banner bar so a new run is visually separable from the
        /// previous one. It is intentionally not a pure `====` bar — those are
        /// dropped by <see cref="IsBannerBar"/>.</summary>
        public static string TaskStartLine(string taskName)
            => Loc.F("=========== 启动：{0} ==========", taskName);

        /// <summary>True for legacy text stage headers/timing rows that structured
        /// stage events already cover (hidden only when events are active).</summary>
        private static bool IsLegacyStageTextLine(string body)
            => Regex.IsMatch(body, @"^Account \d+/\d+$")
                || Regex.IsMatch(body, @"^\[\d+[a-z]?-[^\]]+\]$")
                || Regex.IsMatch(body, @"^Step\s+Time \(s\)$")
                || Regex.IsMatch(body, @"^-{5,}$")
                || Regex.IsMatch(body, @"^TOTAL\s+\d")
                || Regex.IsMatch(body, @"^\d+[a-z]?-.*\s+\d+\.\d{2}$");

        private static string LocalizePythonSummary(string body)
        {
            Match m;
            if ((m = Regex.Match(body, @"^\[\*\] Account (\d+)/(\d+) (\S+): registered$")).Success)
                return Loc.F("[*] 账号 {0}/{1} {2}：注册成功", m.Groups[1].Value, m.Groups[2].Value, m.Groups[3].Value);
            if ((m = Regex.Match(body, @"^\[!\] Registration failed for (\S+): (.+)$")).Success)
                return Loc.F("[!] 账号 {0} 注册失败：{1}", m.Groups[1].Value, m.Groups[2].Value);
            if ((m = Regex.Match(body, @"^\[!\] Post-2FA token refresh failed \(([^)]+)\); kept pre-2FA AT$")).Success)
                return Loc.F("[!] 2FA 后新令牌刷新失败（{0}），已保留 2FA 前令牌", m.Groups[1].Value);
            if ((m = Regex.Match(body, @"^\[\*\] Done\. (\d+)/(\d+) registered successfully, (\d+) session file\(s\) saved\.$")).Success)
                return Loc.F("[*] 完成：{0}/{1} 注册成功，已保存 {2} 个会话文件", m.Groups[1].Value, m.Groups[2].Value, m.Groups[3].Value);
            if (body.StartsWith("[*] Saved session: ", StringComparison.Ordinal))
                return Loc.F("[*] 会话已保存：{0}", body["[*] Saved session: ".Length..]);
            if ((m = Regex.Match(body, @"^\[\*\] SQLite index: (.+) \((\d+) record\(s\) upserted\)$")).Success)
                return Loc.F("[*] 数据库已入库：{0}（写入 {1} 条记录）", m.Groups[1].Value, m.Groups[2].Value);
            if ((m = Regex.Match(body, @"^\[\*\] Promotion check: success=(\d+)/(\d+) trial_eligible=(\d+) team_trial_eligible=(\d+)", RegexOptions.None)).Success)
                return Loc.F("[*] 优惠检测：成功 {0}/{1} · 可试优惠 {2} · Team 试用 {3}", m.Groups[1].Value, m.Groups[2].Value, m.Groups[3].Value, m.Groups[4].Value);
            if ((m = Regex.Match(body, @"^\[\*\] Promotion check: probing (\d+) saved")).Success)
                return Loc.F("[*] 优惠检测：正在检测 {0} 个已保存的成功账号...", m.Groups[1].Value);
            return body;
        }

        /// <summary>
        /// Map one raw backend line to its panel form. Returns null when the
        /// line carries no operator value (protocol envelopes, banner bars).
        /// </summary>
        public static string? FormatLine(string? rawLine, bool structuredStageEventsActive = false)
        {
            string line = rawLine ?? "";
            string trimmed = line.Trim();
            if (trimmed.Length == 0)
                return "";

            // Progress dots are written with `end=""`, so a dot run can glue
            // itself to the head of whichever line another worker flushes
            // next. Strip that run *before* any line-anchored test: a leading
            // dot run is precisely what used to defeat them, and it is how a
            // structured envelope escaped as raw JSON into the panel.
            string body = trimmed.TrimStart('.').TrimStart();
            if (body.Length == 0)
                return null;

            // A prefixed line that reaches the presenter failed event parsing.
            // The terminal `result` frame is dropped outright: every lane
            // prints its own human-readable summary immediately before it
            // (`[*] Done. N/M registered successfully`, `[*] 优惠检测完成：…`,
            // `[*] 测活完成：…`), the `batch_completed` stage line already closes
            // scan and promotion runs, and the outcome also lands in the task
            // grid and the result dialog -- so the pointer line only ever
            // repeated "go look at the dialog". A malformed `event` frame keeps
            // the pointer, so a bad envelope cannot vanish silently.
            if (body.StartsWith(EnvelopePrefix, StringComparison.Ordinal))
                return IsTerminalResultFrame(body)
                    ? null
                    : Loc.T("[*] 任务返回结构化结果（详情见结果弹窗与任务列表）");

            if (IsNoiseLine(body))
                return null;

            if (IsBannerBar(body))
                return null;

            if (structuredStageEventsActive && IsLegacyStageTextLine(body))
                return null;

            Match batchHeader = Regex.Match(
                body, @"^ChatGPT Email Batch Registration - (\d+) accounts?$");
            if (batchHeader.Success)
                return Loc.F("── 批量注册开始 · 共 {0} 个账号 ──", batchHeader.Groups[1].Value);

            Match accountHeader = Regex.Match(body, @"^Account (\d+)/(\d+)$");
            if (accountHeader.Success)
                return Loc.F("── 账号 {0}/{1} ──", accountHeader.Groups[1].Value, accountHeader.Groups[2].Value);

            // Strip the Python-side indent. `print(f"  Protocol ...")` exists
            // to make terminal output readable; in the panel the `[HH:mm:ss]`
            // stamp is prepended *after* this point (MainWindow.Helpers) so
            // the indent here is pure decoration. Keeping it meant bodies
            // started at two different columns and the wrapped continuation of
            // a long line -- which the TextBox flushes to the left edge --
            // lined up with neither. Cost: the nesting that `Phone Pool
            // Status` sub-lines used to express is gone; the panel trades it
            // for one shared left edge.
            //
            // Safe for pretty-printed JSON: those lines are captured by
            // BackendLogFolder before they ever reach here.
            return LocalizePythonSummary(body);
        }

        /// <summary>Whether an envelope line carries the terminal `result`
        /// frame rather than a progress `event` frame.
        ///
        /// The Python side emits exactly two frame kinds
        /// (`sms_tool/desktop/ipc.py`): one terminal `result` per invocation,
        /// and any number of progress `event` frames. An `event` frame that
        /// reaches <see cref="FormatLine"/> already failed event parsing, so it
        /// is a real diagnostic; a `result` frame is routine. Anything that
        /// cannot be parsed is treated as not-a-result, i.e. kept visible.
        /// </summary>
        private static bool IsTerminalResultFrame(string body)
        {
            try
            {
                using JsonDocument document = JsonDocument.Parse(body[EnvelopePrefix.Length..]);
                return document.RootElement.ValueKind == JsonValueKind.Object
                    && document.RootElement.TryGetProperty("type", out JsonElement type)
                    && type.ValueKind == JsonValueKind.String
                    && string.Equals(type.GetString(), "result", StringComparison.Ordinal);
            }
            catch (JsonException)
            {
                return false;
            }
        }

        private static readonly string[] ScanLikeDomains = { "account_scan", "account_promotion", "one_click_sms" };

        /// <summary>
        /// Panel line for one structured progress event, or null when the event
        /// carries no operator value for the log panel.
        ///
        /// The liveness, promotion and one-click SMS backends emit structured
        /// batch/account events. The task runner consumes them for progress
        /// tracking and this method renders the operator-facing subset without
        /// leaking raw envelopes into the panel.
        /// </summary>
        public static string? ProgressEventLine(BackendProgressEvent? progressEvent)
        {
            if (progressEvent == null) return null;
            string domain = progressEvent.Domain ?? "";
            if (string.Equals(domain, "registration", StringComparison.Ordinal))
                return RegistrationEventLine(progressEvent);
            if (Array.FindIndex(ScanLikeDomains,
                    d => string.Equals(d, domain, StringComparison.OrdinalIgnoreCase)) < 0)
                return null;

            string label = string.Equals(domain, "account_promotion", StringComparison.OrdinalIgnoreCase)
                ? Loc.T("账号优惠检测")
                : string.Equals(domain, "one_click_sms", StringComparison.OrdinalIgnoreCase)
                    ? Loc.T("一键接码")
                    : Loc.T("账号测活");

            switch (progressEvent.Stage)
            {
                case "batch_started":
                    return progressEvent.Total > 0
                        ? Loc.F("── {0}开始 · 共 {1} 个账号 ──", label, progressEvent.Total)
                        : Loc.F("── {0}开始 ──", label);
                case "batch_completed":
                    {
                        string detail = (progressEvent.Detail ?? "").Trim();
                        return detail.Length > 0
                            ? Loc.F("── {0}结束 · {1} ──", label, detail)
                            : Loc.F("── {0}结束 ──", label);
                    }
                case "proxy_attempt":
                    {
                        if (!string.Equals(domain, "account_promotion", StringComparison.OrdinalIgnoreCase))
                            return null;
                        string promoTarget = progressEvent.AccountLabel.Length > 0
                            ? progressEvent.AccountLabel
                            : (progressEvent.AccountRef ?? "");
                        string proxyDetail = (progressEvent.Detail ?? "").Trim();
                        // Backend detail is the pinned contract "代理 x/y"; render the
                        // ratio through Loc so English UI never shows raw Chinese.
                        string ratio = proxyDetail.StartsWith("代理 ", StringComparison.Ordinal)
                            ? proxyDetail.Substring(3).Trim()
                            : proxyDetail;
                        return ratio.Length > 0
                            ? Loc.F("优惠检测 · {0} · 正在尝试代理 {1}", promoTarget, ratio)
                            : Loc.F("优惠检测 · {0} · 正在尝试下一代理", promoTarget);
                    }
                default:
                    // One-click SMS has no other operator-facing stream: retain
                    // account stages and terminal outcomes while keeping the
                    // high-volume scan/promotion rows folded as before.
                    if (!string.Equals(domain, "one_click_sms", StringComparison.OrdinalIgnoreCase))
                        return null;
                    string account = progressEvent.AccountRef ?? "";
                    string suffix = progressEvent.Detail?.Trim() ?? "";
                    if (suffix.Length == 0 && progressEvent.FailureClass.Length > 0)
                        suffix = progressEvent.FailureClass;
                    string prefix = Loc.T("一键接码");
                    if (account.Length == 0)
                        return suffix.Length > 0 ? $"{prefix} · {suffix}" : null;
                    string state = progressEvent.Status switch
                    {
                        "success" or "completed" => Loc.T("成功"),
                        "failed" or "error" => Loc.T("失败"),
                        "unknown" => Loc.T("未知"),
                        "cancelled" => Loc.T("已取消"),
                        "skipped" => Loc.T("已跳过"),
                        _ => Loc.T("进行中"),
                    };
                    return suffix.Length > 0
                        ? $"{prefix} · {account} · {progressEvent.Stage} · {state} · {suffix}"
                        : $"{prefix} · {account} · {progressEvent.Stage} · {state}";
            }
        }

        private static string? RegistrationEventLine(BackendProgressEvent progressEvent)
        {
            string label = progressEvent.AccountLabel.Length > 0
                ? progressEvent.AccountLabel
                : progressEvent.AccountRef;
            string detail = (progressEvent.Detail ?? "").Trim();
            switch (progressEvent.Stage)
            {
                case "registration_status_changed":
                    return Loc.F("注册 · {0} · 半注册", label);
                case "mailboxes_skipped":
                    return detail.Length > 0
                        ? Loc.F("注册 · {0}", detail)
                        : Loc.T("注册 · 后端剔除部分邮箱（详见后端日志）");
                case "batch_started":
                case "batch_progress":
                    // batch_started is already rendered from the text banner;
                    // batch_progress duplicates account_completed per account.
                    return null;
                case "batch_completed":
                    if (detail.Length > 0)
                        return Loc.F("── 批量注册结束 · {0} ──", detail);
                    return progressEvent.Total > 0
                        ? Loc.F("── 批量注册结束 · 共 {0} 个账号 ──", progressEvent.Total)
                        : Loc.T("── 批量注册结束 ──");
                case "account_completed":
                    if (string.Equals(progressEvent.Status, "success", StringComparison.Ordinal))
                        return progressEvent.DurationMs >= 1000
                            ? Loc.F("注册 · {0} · 成功（耗时 {1:F0}s）", label, progressEvent.DurationMs / 1000.0)
                            : Loc.F("注册 · {0} · 成功", label);
                    if (string.Equals(progressEvent.Status, "cancelled", StringComparison.Ordinal))
                        return Loc.F("注册 · {0} · 已取消", label);
                    return detail.Length > 0
                        ? Loc.F("注册 · {0} · 失败：{1}", label, TrimTo(detail, 110))
                        : Loc.F("注册 · {0} · 失败", label);
                default:
                    // Failed transitions are reported once by account_completed
                    // with the richer sanitized reason.
                    if (!string.Equals(progressEvent.Status, "running", StringComparison.Ordinal))
                        return null;
                    if (!RegistrationStageKeys.TryGetValue(progressEvent.Stage, out string? key))
                        return null;
                    string stageLabel = Loc.T(key);
                    if (progressEvent.PreviousStageDurationMs >= 1000)
                        return Loc.F(
                            "注册 · {0} · {1}（上步 {2:F1}s）",
                            label, stageLabel, progressEvent.PreviousStageDurationMs / 1000.0);
                    return Loc.F("注册 · {0} · {1}", label, stageLabel);
            }
        }

        private static string TrimTo(string value, int max)
        {
            string text = value.Replace("\n", " ").Replace("\r", " ").Trim();
            return text.Length <= max ? text : text[..max] + "…";
        }

        /// <summary>Whether the line is a pure `====`/`####` banner bar.</summary>
        public static bool IsBannerBar(string trimmed)
            => trimmed.Length >= 4
                && (trimmed.All(c => c == '=') || trimmed.All(c => c == '#'));

        /// <summary>Whether a line looks like pretty-printed JSON and must be
        /// folded instead of displayed.
        ///
        /// A `[`-prefixed line is only JSON when it is a *bare* array opener
        /// (see <see cref="IsBareArrayOpener"/>); every other bracketed line is
        /// a human marker and has to reach the panel. This used to accept any
        /// `[`-prefixed line except the `[*]`/`[!]`/`[-]` markers, which swept
        /// up the backend's whole bracketed vocabulary -- `[Error] ...`,
        /// `[WARN] ...`, `[ OK ] python: ...` and the twelve protocol stage
        /// headers `[0-Extract sentinel token]` .. `[10-Finalize registration]`.
        /// Each one opened a block that could never parse, so it was swallowed
        /// and replaced by the "无法解析的多行输出" line: measured on
        /// `runtime/logs/backend_stdout.log`, 231 of 240 such lines came from
        /// this rule alone.</summary>
        public static bool LooksLikeJson(string raw)
        {
            string trimmed = (raw ?? "").Trim();
            if (trimmed.StartsWith('{'))
                return true;
            if (trimmed.StartsWith('['))
                return IsBareArrayOpener(trimmed);
            return trimmed.StartsWith('"')
                || trimmed.StartsWith('}')
                || trimmed.StartsWith(']');
        }

        /// <summary>Whether a `[`-prefixed line opens a JSON array rather than
        /// being a bracketed marker such as `[Error]` or `[2-Auth flow]`.
        ///
        /// Only a bare opener qualifies: `[` alone (what `json.dumps(indent=2)`
        /// emits for a top-level array) or a one-line opener `[{`/`[[`/`[]`.
        /// Anything else after the bracket -- a letter, a digit, a space, `*`,
        /// `!`, `-` -- is a marker. Known cost: a single-line JSON array such
        /// as `[1, 2, 3]` now reaches the panel verbatim instead of folding; no
        /// emitter in this repo produces one.</summary>
        private static bool IsBareArrayOpener(string trimmed)
            => trimmed.Length == 1
                || (trimmed.Length >= 2
                    && (trimmed[1] == '{' || trimmed[1] == '[' || trimmed[1] == ']'));
    }

    /// <summary>
    /// Stateful line folder for one backend task run. Pretty-printed JSON
    /// blocks (multi-line) are buffered until they parse, then collapsed into
    /// a single summary line; everything else flows through FormatLine.
    /// </summary>
    public sealed class BackendLogFolder
    {
        /// <summary>Safety valve on a single buffered JSON block.
        ///
        /// 500 was below the only pretty-printed payload this repo actually
        /// emits: a `--doctor --json` report measures 569 lines, so the cap
        /// tripped mid-document, the partial buffer could not parse, and the
        /// block flushed as "无法解析的多行输出" -- twice per report (the 500
        /// lines, then the 69-line remainder). 2000 keeps ~3.5x headroom over
        /// the measured 569 while still bounding a runaway emitter
        /// (2000 x ~80 chars ~ 160 KB, against a panel that already caps
        /// retained history at LogViewModel.MaxBufferChars).</summary>
        private const int MaxBlockLines = 2000;
        private readonly List<string> block = new();

        /// <summary>Set once a structured registration progress event is parsed
        /// for this run: suppresses legacy text tick headers/timing tables that
        /// structured stage lines already replace.</summary>
        public bool StructuredEventsActive { get; set; }

        /// <summary>Feed one raw backend line; returns 0..n panel lines.</summary>
        public IReadOnlyList<string> Feed(string? rawLine)
        {
            string line = rawLine ?? "";
            string trimmed = line.Trim();

            if (block.Count > 0)
            {
                if (BackendLogPresenter.LooksLikeJson(trimmed) && block.Count < MaxBlockLines)
                {
                    block.Add(line);
                    if (TryParseBlock(out JsonDocument? parsed))
                        return FlushBlock(parsed);
                    return Array.Empty<string>();
                }
                // A non-JSON line ends an unterminated block: fold what was
                // buffered, then fall through to normal handling.
                TryParseBlock(out JsonDocument? dangling);
                List<string> prefix = FlushBlock(dangling);
                List<string> output = new(prefix);
                output.AddRange(Feed(line));
                return output;
            }

            if (BackendLogPresenter.LooksLikeJson(trimmed))
            {
                block.Add(line);
                if (TryParseBlock(out JsonDocument? parsed))
                    return FlushBlock(parsed);
                return Array.Empty<string>();
            }

            string? formatted = BackendLogPresenter.FormatLine(line, StructuredEventsActive);
            return formatted == null
                ? Array.Empty<string>()
                : new[] { formatted };
        }

        private bool TryParseBlock(out JsonDocument? parsed)
        {
            string candidate = string.Join("\n", block);
            try
            {
                parsed = JsonDocument.Parse(candidate);
                return true;
            }
            catch (JsonException)
            {
                parsed = null;
                return false;
            }
        }

        private List<string> FlushBlock(JsonDocument? parsed)
        {
            block.Clear();
            string summary = BackendJsonSummary.Summarize(parsed);
            parsed?.Dispose();
            return new List<string> { summary };
        }
    }

    /// <summary>One-line operator summaries for folded JSON payloads.</summary>
    public static class BackendJsonSummary
    {
        public static string Summarize(JsonDocument? parsed)
        {
            if (parsed == null)
                return Loc.T("[*] 后端返回了无法解析的多行输出（已在日志中折叠）");
            JsonElement root = parsed.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
                return Loc.T("[*] 后端返回了结构化结果（已在日志中折叠）");

            bool hasResults = root.TryGetProperty("results", out JsonElement results)
                && results.ValueKind == JsonValueKind.Array;
            if (hasResults)
            {
                int total = IntField(root, "total", results.GetArrayLength());
                int ok = 0;
                int deactivated = 0;
                var failures = new List<string>();
                foreach (JsonElement item in results.EnumerateArray())
                {
                    if (item.ValueKind != JsonValueKind.Object)
                        continue;
                    bool itemOk = item.TryGetProperty("ok", out JsonElement okElement)
                        && okElement.ValueKind == JsonValueKind.True;
                    if (itemOk)
                        ok++;
                    string email = item.TryGetProperty("email", out JsonElement emailElement)
                        ? emailElement.GetString() ?? ""
                        : "";
                    string reason = ReasonOf(item);
                    if (!itemOk)
                        failures.Add($"{email}: {reason}");
                    if (reason.Contains("account_deactivated", StringComparison.OrdinalIgnoreCase))
                        deactivated++;
                }
                var summary = new StringBuilder(Loc.T("[*] 汇总："));
                summary.Append(Loc.F("成功 {0}/{1}", ok, total));
                if (deactivated > 0)
                    summary.Append(Loc.F(" · 注销 {0}", deactivated));
                if (root.TryGetProperty("trial_eligible", out JsonElement trial)
                    && trial.ValueKind == JsonValueKind.Number
                    && trial.TryGetInt32(out int trialCount)
                    && trialCount > 0)
                    summary.Append(Loc.F(" · 可试优惠 {0}", trialCount));
                if (root.TryGetProperty("team_trial_eligible", out JsonElement teamTrial)
                    && teamTrial.ValueKind == JsonValueKind.Number
                    && teamTrial.TryGetInt32(out int teamTrialCount)
                    && teamTrialCount > 0)
                    summary.Append(Loc.F(" · Team 5席试用 {0}", teamTrialCount));
                summary.Append(Loc.F("（{0} 项失败明细已折叠）", failures.Count));
                return summary.ToString();
            }

            if (root.TryGetProperty("ok", out JsonElement okFlag)
                && okFlag.ValueKind == JsonValueKind.False)
            {
                string error = root.TryGetProperty("error", out JsonElement errorElement)
                    ? errorElement.ToString() ?? ""
                    : "";
                return Loc.F("[!] 后端返回失败：{0}", Trim(error, 160));
            }

            return Loc.T("[*] 后端返回了结构化结果（已在日志中折叠）");
        }

        private static string ReasonOf(JsonElement item)
        {
            foreach (string container in new[] { "probe", "relogin" })
            {
                if (item.TryGetProperty(container, out JsonElement nested)
                    && nested.ValueKind == JsonValueKind.Object
                    && nested.TryGetProperty("status", out JsonElement status))
                {
                    string value = status.GetString() ?? "";
                    if (value.Length > 0)
                        return value;
                }
            }
            if (item.TryGetProperty("error", out JsonElement error))
            {
                string value = error.ValueKind == JsonValueKind.String
                    ? error.GetString() ?? ""
                    : error.ToString();
                if (value.Length > 0)
                    return Trim(value, 80);
            }
            return "failed";
        }

        private static int IntField(JsonElement root, string name, int fallback)
            => root.TryGetProperty(name, out JsonElement value)
                && value.ValueKind == JsonValueKind.Number
                && value.TryGetInt32(out int number)
                ? number
                : fallback;

        private static string Trim(string value, int max)
        {
            string text = value.Replace("\n", " ").Trim();
            return text.Length <= max ? text : text[..max] + "…";
        }
    }
}
