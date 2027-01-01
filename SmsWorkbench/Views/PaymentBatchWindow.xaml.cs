namespace SmsWorkbench.Views
{
    public partial class PaymentBatchWindow : FluentWindow
    {
        public PaymentBatchWindow(PaymentBatchViewModel viewModel)
        {
            InitializeComponent();
            WindowThemeService.Attach(this);
            DataContext = viewModel;
            viewModel.PropertyChanged += (_, args) =>
            {
                if (args.PropertyName == nameof(PaymentBatchViewModel.IsPayPalSelected))
                    UpdateAuthorizationColumnVisibility(viewModel.IsPayPalSelected);
            };
            UpdateAuthorizationColumnVisibility(viewModel.IsPayPalSelected);
            Closing += (_, args) =>
            {
                if (!viewModel.IsRunning) return;
                args.Cancel = true;
                if (viewModel.RunCancelCommand.CanExecute(null))
                    viewModel.RunCancelCommand.Execute(null);
            };
        }

        private void UpdateAuthorizationColumnVisibility(bool visible)
        {
            AuthorizationQueueColumn.Visibility = visible ? Visibility.Visible : Visibility.Collapsed;
        }

        private async void OnResolvePaymentOperationClick(object sender, RoutedEventArgs e)
        {
            if (DataContext is not PaymentBatchViewModel viewModel) return;
            string id = (viewModel.PaymentOperationId ?? "").Trim();
            string verdict = viewModel.PaymentOperationVerdict ?? "";
            if (id.Length == 0)
            {
                // The view model reports the same refusal; let it own the wording.
                if (viewModel.ResolvePaymentOperationCommand.CanExecute(null))
                    viewModel.ResolvePaymentOperationCommand.Execute(null);
                return;
            }
            bool confirmed = await SmsWorkbench.Dialogs.DialogFactory.ShowConfirmAsync(
                this,
                SmsWorkbench.Localization.Loc.T("结案支付对账记录？"),
                SmsWorkbench.Localization.Loc.F("将把记录 {0} 结案为 {1}：paid 保持禁止重放，failed 允许用新卡重试。", id, verdict),
                SmsWorkbench.Localization.Loc.T("结案"),
                isDanger: verdict == "failed");
            if (!confirmed) return;
            if (viewModel.ResolvePaymentOperationCommand.CanExecute(null))
                viewModel.ResolvePaymentOperationCommand.Execute(null);
        }

        private void CopyRowResult_Click(object sender, RoutedEventArgs e)
        {
            if (sender is Button button)
            {
                MotionBehaviors.TriggerCopyFeedback(button);
            }
        }
    }
}
