using SmsWorkbench.Localization;

namespace SmsWorkbench.ViewModels
{
    /// <summary>
    /// Registration form state (the batch count) and the pure rules behind the
    /// register / scan flows: worker defaults, number parsing, which rows still
    /// need registering and which mailbox argument a batch uses. Window-independent
    /// so those rules are xunit-testable (placement rule 8); dialogs and backend
    /// calls stay in MainWindow.Register.cs.
    /// </summary>
    public sealed class RegisterViewModel : ObservableObject
    {
        private string countText = "1";

        public string CountText
        {
            get => countText;
            set => SetProperty(ref countText, value ?? "1");
        }

        private string chataiMailboxFilePath = "";

        /// <summary>Mailbox file chosen by the last import; the pool reload reads it back.</summary>
        public string ChataiMailboxFilePath
        {
            get => chataiMailboxFilePath;
            set => SetProperty(ref chataiMailboxFilePath, value ?? "");
        }

        public int CountValue()
        {
            return int.TryParse(CountText, out int value) && value > 0 ? value : 1;
        }

        public int DefaultWorkerCount()
        {
            return Math.Max(1, Math.Min(8, CountValue()));
        }

        /// <summary>
        /// Workers forwarded to the promotion scan (<c>--quota-workers</c>).
        /// </summary>
        /// <remarks>
        /// The count box bounds the *registration* batch and defaults to "1", so
        /// inheriting <see cref="DefaultWorkerCount"/> made a 100-account promotion
        /// scan serial: measured 2026-12-16 at 8.8s per account (48 done in 6 min).
        /// The probe is a read-only idempotent GET, so the scan takes the backend's
        /// cap for that pool size (8) regardless of the count box.
        /// </remarks>
        public int PromotionWorkerCount() => 8;

        public static int ParsePositiveInt(string text, int min, int max, int fallback)
        {
            if (!int.TryParse((text ?? "").Trim(), out int value)) return fallback;
            return Math.Max(min, Math.Min(max, value));
        }

        /// <summary>
        /// True when the row is already registered. Machine state
        /// (<c>registration_status</c>) wins over the display label; the label is
        /// read only for legacy rows that predate that field.
        /// </summary>
        public static bool HasRegisteredAccountState(PoolRow row)
            => AccountMachineState.StatusSaysRegistered(row);

        /// <summary>
        /// Decides from local fields alone whether a row still needs registering.
        /// Null means every local field was empty, so only a backend lookup of the
        /// mailbox line can tell.
        /// </summary>
        public static bool? LocalUnregisteredVerdict(PoolRow? row, bool isCfWorker)
        {
            if (row == null) return false;
            if (RegistrationStatusPresentation.IsPartial(row.RegistrationStatus)
                || RegistrationStatusPresentation.IsPartial(row.Status)) return false;
            if (HasRegisteredAccountState(row)) return false;
            if (isCfWorker) return true;
            if (!string.IsNullOrWhiteSpace(row.MailboxLine)) return true;
            if (!string.IsNullOrWhiteSpace(row.RawRefreshToken)) return true;
            if (!string.IsNullOrWhiteSpace(row.RawLine) && BackendCommandPlanner.MailboxArgumentForLine(row.RawLine).Length > 0) return true;
            return null;
        }

        /// <summary>
        /// One provider's argument when the batch is homogeneous; otherwise the
        /// legacy parser, which is the compatibility superset for mixed selections.
        /// </summary>
        public static string MailboxArgument(ISet<string> argumentsInBatch)
        {
            return argumentsInBatch.Count == 1 ? argumentsInBatch.First() : "--chatai-mailbox-file";
        }
    }
}
