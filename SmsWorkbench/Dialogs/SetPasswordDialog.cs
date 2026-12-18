using SmsWorkbench.Localization;

namespace SmsWorkbench.Dialogs
{
    public class SetPasswordDialog : Window
    {
        private readonly int initialWorkers;
        private readonly TextBox workerTextBox;
        private readonly CheckBox forceBox;

        internal SetPasswordDialogOptions? SelectedOptions { get; private set; }

        public SetPasswordDialog(Window owner, int count, int defaultWorkers)
        {
            initialWorkers = Math.Min(Math.Max(1, defaultWorkers), Math.Max(1, count));
            Title = Loc.T("批量设置密码");
            Width = 460;
            Height = 286;
            MinWidth = 440;
            MinHeight = 266;
            ResizeMode = ResizeMode.NoResize;
            WindowStartupLocation = WindowStartupLocation.CenterOwner;
            Owner = owner;
            WindowThemeService.Attach(this);
            SetResourceReference(BackgroundProperty, "AppBg");

            var panel = new StackPanel { Margin = new Thickness(20) };
            var hint = new TextBlock
            {
                Text = Loc.F("将为所选 {0} 个账号通过邮箱验证码设置密码。", count),
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 12),
            };
            hint.SetResourceReference(TextBlock.ForegroundProperty, "TextMain");
            panel.Children.Add(hint);

            var workerLabel = new TextBlock { Text = Loc.T("并发数") };
            workerLabel.SetResourceReference(TextBlock.ForegroundProperty, "TextMain");
            panel.Children.Add(workerLabel);

            workerTextBox = new TextBox
            {
                Width = 260,
                HorizontalAlignment = HorizontalAlignment.Left,
                Margin = new Thickness(0, 0, 0, 12),
                Text = initialWorkers.ToString(CultureInfo.InvariantCulture),
            };
            panel.Children.Add(workerTextBox);

            forceBox = new CheckBox
            {
                Content = Loc.T("同时重置已有密码账号"),
                IsChecked = false,
                Margin = new Thickness(0, 0, 0, 12),
            };
            forceBox.SetResourceReference(Control.ForegroundProperty, "TextMain");
            panel.Children.Add(forceBox);

            var note = new TextBlock
            {
                Text = Loc.T("密码通过邮箱验证码设置并自动生成，结果写回本地账号库。"),
                TextWrapping = TextWrapping.Wrap,
            };
            note.SetResourceReference(TextBlock.ForegroundProperty, "TextSub");
            panel.Children.Add(note);

            var buttons = new StackPanel
            {
                Orientation = Orientation.Horizontal,
                HorizontalAlignment = HorizontalAlignment.Right,
                Margin = new Thickness(0, 16, 0, 0),
            };
            var cancel = new Button
            {
                Content = Loc.T("取消"),
                Width = 80,
                IsCancel = true,
                Margin = new Thickness(0, 0, 8, 0),
            };
            cancel.Click += CancelButton_Click;
            buttons.Children.Add(cancel);

            var ok = new Button
            {
                Content = Loc.T("开始"),
                Width = 80,
                IsDefault = true,
            };
            ok.SetResourceReference(StyleProperty, "PrimaryButton");
            ok.Click += OkButton_Click;
            buttons.Children.Add(ok);
            panel.Children.Add(buttons);

            Content = panel;
        }

        private void OkButton_Click(object sender, RoutedEventArgs e)
        {
            int workers = RegisterViewModel.ParsePositiveInt(workerTextBox.Text, 1, 16, initialWorkers);
            SelectedOptions = new SetPasswordDialogOptions(workers, forceBox.IsChecked == true);
            DialogResult = true;
            Close();
        }

        private void CancelButton_Click(object sender, RoutedEventArgs e)
        {
            DialogResult = false;
            Close();
        }
    }
}
