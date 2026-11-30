using SmsWorkbench.Localization;

namespace SmsWorkbench.Dialogs
{
    /// <summary>
    /// Visual progress window for a long account batch. Layout is XAML since
    /// 2026-11-20; <see cref="AccountBatchProgressDialog"/> preserves the existing
    /// non-Window adapter API used by the task runner.
    /// </summary>
    internal partial class AccountBatchProgressWindow : FluentWindow
    {
        private readonly Action cancel;
        private readonly string cancellingText = Loc.T("正在取消...");
        private readonly WorkflowStepper? batchStepper;
        private bool cancellationRequested;
        private bool allowClose;

        public bool CancellationRequested => cancellationRequested;

        public void ForceClose()
        {
            allowClose = true;
            Close();
        }

        public AccountBatchProgressWindow(Window owner, string title, int total, Action cancel)
        {
            InitializeComponent();
            WindowThemeService.Attach(this);
            Owner = owner;
            Title = title;
            this.cancel = cancel;
            batchStepper = FindName("BatchStepper") as WorkflowStepper;
            ProgressIndicator.Maximum = Math.Max(1, total);
            CountText.Text = $"0 / {Math.Max(0, total)}";
            Closing += OnClosing;
            Loaded += (_, _) =>
            {
                if (FindName("ContentSheet") is UIElement sheet)
                {
                    MotionBehaviors.PlaySoftEntrance(sheet, offsetY: 5.0, durationMs: 145);
                }
            };
        }

        public void UpdateProgress(int completed, int total, string accountRef, string detail)
        {
            int safeTotal = Math.Max(0, total);
            int safeCompleted = Math.Min(Math.Max(0, completed), safeTotal > 0 ? safeTotal : completed);
            ProgressIndicator.Maximum = Math.Max(1, safeTotal);
            ProgressIndicator.Value = Math.Min(safeCompleted, ProgressIndicator.Maximum);
            CountText.Text = $"{safeCompleted} / {safeTotal}";
            string account = string.IsNullOrWhiteSpace(accountRef) ? "" : accountRef.Trim();
            DetailText.Text = account.Length > 0 && !string.IsNullOrWhiteSpace(detail)
                ? $"{account}  {detail.Trim()}"
                : account.Length > 0 ? account : detail ?? "";

            if (batchStepper is not null && !cancellationRequested)
            {
                if (safeTotal > 0 && safeCompleted >= safeTotal)
                {
                    batchStepper.ActiveStepIndex = 3;
                    batchStepper.StepState = "success";
                }
                else if (safeCompleted > 0 || account.Length > 0)
                {
                    batchStepper.ActiveStepIndex = 1;
                    batchStepper.StepState = "running";
                }
                else
                {
                    batchStepper.ActiveStepIndex = 0;
                    batchStepper.StepState = "running";
                }
            }
        }

        private void Cancel_Click(object sender, RoutedEventArgs e) => RequestCancellation();

        private void OnClosing(object? sender, CancelEventArgs e)
        {
            if (allowClose || cancellationRequested) return;
            e.Cancel = true;
            RequestCancellation();
        }

        private void RequestCancellation()
        {
            if (cancellationRequested) return;
            cancellationRequested = true;
            CancelButton.IsEnabled = false;
            DetailText.Text = cancellingText;
            if (batchStepper is not null)
            {
                batchStepper.StepState = "warn";
            }
            cancel();
        }
    }
}
