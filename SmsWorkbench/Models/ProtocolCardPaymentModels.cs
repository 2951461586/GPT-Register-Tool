using SmsWorkbench.Localization;

namespace SmsWorkbench.Models
{
    public sealed record ProtocolCardCountryOption(string Code, string DisplayName);

    public sealed record ProtocolCardPlanOption(string Code, string DisplayName);

    public sealed record ProtocolCardCheckoutOption(string Plan, bool Promo, string DisplayName);

    public sealed record ProtocolCardCheckoutLinkRequest(
        string Plan,
        bool Promo,
        string BillingCountry,
        string Proxy,
        string Email,
        string SessionFile,
        int TimeoutSeconds = 60);

    public sealed record ProtocolCardPaymentRequest(
        string CheckoutUrl,
        string PublishableKey,
        string BillingCountry,
        string Proxy,
        string PaymentMethodId,
        string CardNumber,
        string CardExpMonth,
        string CardExpYear,
        string CardCvc,
        bool ReadOnly,
        string Email,
        string SessionFile,
        bool QuoteOnly,
        int TimeoutSeconds = 60,
        string CheckoutPlan = "",
        bool Auto3ds = false);

    public sealed record ProtocolCardPaymentResult(
        bool Ok,
        bool QuoteOnly,
        string State,
        string Mode,
        string SessionId,
        string CheckoutUrl,
        long? AmountMinor,
        string Currency,
        string AmountDisplay,
        string PaymentMethodId,
        string IntentStatus,
        string ChargeId,
        string ChallengeType,
        bool ManualActionRequired,
        string Code,
        string DeclineCode,
        string ErrorCode,
        string ErrorStage,
        string Message,
        string FailureDetail,
        string RawJson,
        string PublishableKey = "",
        string Plan = "",
        long? PlanAmountMinor = null)
    {
        private static readonly JsonSerializerOptions IndentedJson = new() { WriteIndented = true };

        private static readonly HashSet<string> ZeroDecimalCurrencies = new(StringComparer.OrdinalIgnoreCase)
        {
            "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW",
            "MGA", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
        };

        public string BadgeSeverity => State switch
        {
            "paid" or "quoted" or "read_only" when Ok => "success",
            "challenge_required" or "pending" or "unknown" => "warn",
            "card_declined" or "confirm_error" or "failed" => "danger",
            _ => Ok ? "success" : "danger",
        };

        public string BadgeLabel => State switch
        {
            "quoted" => Loc.T("报价成功"),
            "paid" => Loc.T("支付成功"),
            "read_only" => Loc.T("只读核账完成"),
            "challenge_required" => Loc.T("需要人工验证"),
            "card_declined" => Loc.T("银行卡被拒"),
            "confirm_error" => Loc.T("确认失败"),
            "pending" => Loc.T("处理中"),
            "unknown" => Loc.T("结果未知（需核账）"),
            "failed" => Loc.T("执行失败"),
            _ => string.IsNullOrWhiteSpace(State) ? (Ok ? Loc.T("成功") : Loc.T("失败")) : State,
        };

        public string SummaryMessage
        {
            get
            {
                if (!string.IsNullOrWhiteSpace(Message)) return Message;
                if (!string.IsNullOrWhiteSpace(FailureDetail)) return FailureDetail;
                if (!string.IsNullOrWhiteSpace(DeclineCode)) return DeclineCode;
                if (!string.IsNullOrWhiteSpace(Code)) return Code;
                if (!string.IsNullOrWhiteSpace(ErrorCode)) return ErrorCode;
                if (ManualActionRequired)
                    return Loc.T("遇到 3DS / 人机挑战，请在浏览器打开结账页面手动完成验证。");
                return Ok ? BadgeLabel : Loc.T("协议卡付未完成，请查看返回详情。");
            }
        }

        /// <summary>
        /// 可读的执行结果：把后端返回的字段名与枚举值翻成中文逐行展示，
        /// 不再直接丢一段 JSON 元数据给操作者看。
        /// </summary>
        public string DisplayText
        {
            get
            {
                var lines = new List<string>();
                void Add(string label, string value)
                {
                    if (!string.IsNullOrWhiteSpace(value))
                        lines.Add($"{label}: {value}");
                }

                Add(Loc.T("状态"), BadgeLabel);
                Add(Loc.T("计划"), Plan);
                Add(Loc.T("金额"), AmountLine);
                Add(Loc.T("结账方式"), ModeLabel(Mode));
                Add(Loc.T("会话"), SessionId);
                Add(Loc.T("支付意图"), IntentLabel(IntentStatus));
                Add(Loc.T("挑战类型"), ChallengeLabel(ChallengeType));
                Add(Loc.T("支付方式"), PaymentMethodId);
                Add(Loc.T("交易号"), ChargeId);
                Add(Loc.T("结账链接"), CheckoutUrl);
                Add(Loc.T("错误码"), ErrorCode);
                Add(Loc.T("结果代码"), Code);
                Add(Loc.T("错误阶段"), ErrorStage);
                Add(Loc.T("拒绝码"), DeclineCode);
                Add(Loc.T("说明"), Message);
                Add(Loc.T("失败详情"), FailureDetail);
                return string.Join(Environment.NewLine, lines);
            }
        }

        /// <summary>目录价（计划价格）与应付金额并列，例如 ``20.00 USD / 0.00 USD``。</summary>
        public string PlanAmountDisplay => FormatAmount(PlanAmountMinor, Currency);

        public string AmountLine
        {
            get
            {
                if (PlanAmountMinor is null) return AmountDisplay;
                if (PlanAmountMinor == AmountMinor) return AmountDisplay;
                return $"{PlanAmountDisplay} / {AmountDisplay}";
            }
        }

        private static string ModeLabel(string mode) => mode.Trim().ToLowerInvariant() switch
        {
            "hosted_checkout" => Loc.T("Stripe Hosted 结账 (cs_)"),
            "custom_checkout" => Loc.T("ChatGPT 自定义结账 (oaics_)"),
            _ => mode,
        };

        private static string IntentLabel(string status) => status.Trim().ToLowerInvariant() switch
        {
            "requires_action" => Loc.T("需要验证"),
            "requires_confirmation" => Loc.T("待确认"),
            "requires_payment_method" => Loc.T("等待支付方式"),
            "processing" => Loc.T("处理中"),
            "succeeded" => Loc.T("已成功"),
            "canceled" or "cancelled" => Loc.T("已取消"),
            _ => status,
        };

        private static string ChallengeLabel(string challengeType)
        {
            string raw = challengeType.Trim().ToLowerInvariant();
            if (raw.StartsWith("three_d_secure", StringComparison.Ordinal) || raw == "3ds")
                return Loc.T("3DS 验证");
            if (raw is "captcha" or "turnstile")
                return Loc.T("人机验证");
            return challengeType;
        }

        public static ProtocolCardPaymentResult Parse(
            JsonElement payload,
            bool quoteOnly,
            string fallbackCheckoutUrl = "")
        {
            string rawJson = SensitiveDataSanitizer.Redact(JsonSerializer.Serialize(payload, IndentedJson));
            if (payload.ValueKind != JsonValueKind.Object)
            {
                return new ProtocolCardPaymentResult(
                    Ok: false,
                    QuoteOnly: quoteOnly,
                    State: "failed",
                    Mode: "",
                    SessionId: "",
                    CheckoutUrl: fallbackCheckoutUrl,
                    AmountMinor: null,
                    Currency: "",
                    AmountDisplay: "",
                    PaymentMethodId: "",
                    IntentStatus: "",
                    ChargeId: "",
                    ChallengeType: "",
                    ManualActionRequired: false,
                    Code: "",
                    DeclineCode: "",
                    ErrorCode: "invalid_payload",
                    ErrorStage: "",
                    Message: Loc.T("后端返回了无效的 JSON 对象。"),
                    FailureDetail: "",
                    RawJson: rawJson);
            }

            bool ok = ReadBool(payload, "ok");
            string rawState = ReadString(payload, "state").ToLowerInvariant();
            string status = ReadString(payload, "status").ToLowerInvariant();
            string mode = ReadString(payload, "mode");
            string sessionId = ReadString(payload, "session_id");
            string checkoutUrl = ReadString(payload, "checkout_url");
            if (checkoutUrl.Length == 0) checkoutUrl = fallbackCheckoutUrl;

            long? amountMinor = ReadNullableLong(payload, "amount_minor");
            string currency = ReadString(payload, "currency").ToUpperInvariant();
            string amountDisplay = FormatAmount(amountMinor, currency);
            long? planAmountMinor = ReadNullableLong(payload, "plan_amount_minor");

            string paymentMethodId = ReadString(payload, "payment_method_id");
            string intentStatus = ReadString(payload, "intent_status");
            string chargeId = ReadString(payload, "charge_id");
            string challengeType = ReadString(payload, "challenge_type");
            bool manualActionRequired = ReadBool(payload, "manual_action_required")
                || string.Equals(rawState, "challenge_required", StringComparison.OrdinalIgnoreCase);

            string code = ReadString(payload, "code");
            string declineCode = ReadString(payload, "decline_code");
            string errorCode = ReadString(payload, "error_code");
            string errorStage = ReadString(payload, "error_stage");
            string message = ReadString(payload, "message");
            if (message.Length == 0) message = ReadString(payload, "error");
            string failureDetail = ReadString(payload, "failure_detail");
            string publishableKey = ReadString(payload, "publishable_key");
            string plan = ReadString(payload, "plan");

            string resolvedState;
            if (quoteOnly)
            {
                resolvedState = ok ? "quoted" : "failed";
            }
            else if (rawState.Length > 0)
            {
                resolvedState = rawState;
            }
            else if (string.Equals(status, "read_only", StringComparison.OrdinalIgnoreCase))
            {
                resolvedState = "read_only";
            }
            else
            {
                resolvedState = ok ? "paid" : "failed";
            }

            return new ProtocolCardPaymentResult(
                Ok: ok,
                QuoteOnly: quoteOnly,
                State: resolvedState,
                Mode: mode,
                SessionId: sessionId,
                CheckoutUrl: checkoutUrl,
                AmountMinor: amountMinor,
                Currency: currency,
                AmountDisplay: amountDisplay,
                PaymentMethodId: paymentMethodId,
                IntentStatus: intentStatus,
                ChargeId: chargeId,
                ChallengeType: challengeType,
                ManualActionRequired: manualActionRequired,
                Code: code,
                DeclineCode: declineCode,
                ErrorCode: errorCode,
                ErrorStage: errorStage,
                Message: SensitiveDataSanitizer.Redact(message),
                FailureDetail: SensitiveDataSanitizer.Redact(failureDetail),
                RawJson: rawJson,
                PublishableKey: publishableKey,
                Plan: plan,
                PlanAmountMinor: planAmountMinor);
        }

        public static string FormatAmount(long? amountMinor, string currency)
        {
            string code = (currency ?? "").Trim().ToUpperInvariant();
            if (!amountMinor.HasValue) return code;
            long value = amountMinor.Value;
            if (code.Length == 0)
                return value.ToString(CultureInfo.InvariantCulture);
            if (ZeroDecimalCurrencies.Contains(code))
                return $"{value.ToString(CultureInfo.InvariantCulture)} {code}";
            decimal major = value / 100m;
            return $"{major.ToString("0.00", CultureInfo.InvariantCulture)} {code}";
        }

        private static string ReadString(JsonElement obj, string name)
        {
            if (!obj.TryGetProperty(name, out JsonElement element)) return "";
            return element.ValueKind switch
            {
                JsonValueKind.String => (element.GetString() ?? "").Trim(),
                JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False => (element.ToString() ?? "").Trim(),
                _ => "",
            };
        }

        private static bool ReadBool(JsonElement obj, string name)
            => obj.TryGetProperty(name, out JsonElement element) && element.ValueKind == JsonValueKind.True;

        private static long? ReadNullableLong(JsonElement obj, string name)
        {
            if (!obj.TryGetProperty(name, out JsonElement element)) return null;
            if (element.ValueKind == JsonValueKind.Number && element.TryGetInt64(out long parsed))
                return parsed;
            if (element.ValueKind == JsonValueKind.String
                && long.TryParse(element.GetString(), NumberStyles.Integer, CultureInfo.InvariantCulture, out long fromString))
                return fromString;
            return null;
        }
    }

    /// <summary>
    /// 25-region billing country catalog aligned with
    /// <c>sms_tool/payment/protocol_codec.py::BILLING_REGIONS</c>.
    /// </summary>
    public static class ProtocolCardPaymentCatalog
    {
        /// <summary>
        /// Plans accepted by <c>--checkout-plan</c> (the catalog price guard),
        /// aligned with <c>sms_tool/payment/checkout_contract.py::CHECKOUT_PLAN_NAMES</c>.
        /// </summary>
        public static IReadOnlyList<string> CheckoutPlans { get; } =
        [
            "plus",
            "go",
            "pro_lite",
            "pro",
            "pro_max",
            "team",
        ];

        public static IReadOnlyList<ProtocolCardCountryOption> BillingCountries { get; } =
        [
            new("US", "US (USD)"),
            new("JP", "JP (JPY)"),
            new("GB", "GB (GBP)"),
            new("DE", "DE (EUR)"),
            new("NL", "NL (EUR)"),
            new("PL", "PL (PLN)"),
            new("CA", "CA (CAD)"),
            new("AU", "AU (AUD)"),
            new("SG", "SG (SGD)"),
            new("KR", "KR (KRW)"),
            new("PH", "PH (PHP)"),
            new("VN", "VN (VND)"),
            new("TH", "TH (THB)"),
            new("MY", "MY (MYR)"),
            new("ID", "ID (IDR)"),
            new("IN", "IN (INR)"),
            new("TR", "TR (TRY)"),
            new("BR", "BR (BRL)"),
            new("MX", "MX (MXN)"),
            new("CL", "CL (CLP)"),
            new("AR", "AR (ARS)"),
            new("EG", "EG (EGP)"),
            new("SA", "SA (SAR)"),
            new("AE", "AE (AED)"),
            new("ZA", "ZA (ZAR)"),
        ];
    }
}
