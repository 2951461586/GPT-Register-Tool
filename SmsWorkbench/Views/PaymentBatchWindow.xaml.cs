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

        private void CopyRowResult_Click(object sender, RoutedEventArgs e)
        {
            if (sender is Button button)
            {
                MotionBehaviors.TriggerCopyFeedback(button);
            }
        }
    }
}
