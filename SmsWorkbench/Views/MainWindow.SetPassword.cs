using SmsWorkbench.Localization;

namespace SmsWorkbench.Views
{
    public partial class MainWindow
    {
        private void ChangePassword() => RunUiTask(() => ChangePasswordAsync(_lifetimeCts.Token));

        private async Task ChangePasswordAsync(CancellationToken ct = default)
        {
            var rows = RegistrationWorkflowCoordinator.SelectDistinctAccountRows(SelectedRowsOrCurrent(), Pool);
            if (rows.Count == 0)
            {
                ShowThemedInfoDialog(Loc.T("未选择邮箱"), Loc.T("请先勾选要设置密码的账号。"));
                return;
            }
            SetPasswordDialogOptions? options = SetPasswordDialogService.Show(
                this,
                rows.Count,
                Register.DefaultWorkerCount());
            if (options is null) return;
            var plan = BackendCommandPlanner.CreateSetPassword(
                rows.Select(row => row.Identifier.Trim()).ToList(),
                options.Workers,
                options.Force,
                GetRegistrationProxyPool(),
                rootDir);
            string json;
            try
            {
                json = await RunBackendWithResultAsync(
                    plan.TaskName,
                    plan.Arguments.ToList(),
                    plan.TimeoutMilliseconds ?? 7200000,
                    ct);
            }
            finally
            {
                foreach (string path in plan.TempFiles) TryDeleteFile(path);
            }
            try
            {
                using var doc = JsonDocument.Parse(json);
                JsonElement root = doc.RootElement;
                bool ok = root.TryGetProperty("ok", out JsonElement okEl) && okEl.GetBoolean();
                int success = ReadInt(root, "success");
                int skipped = ReadInt(root, "skipped");
                int failed = ReadInt(root, "failed");
                string summary = ok
                    ? Loc.F("密码设置完成：成功 {0}，跳过 {1}，失败 {2}。", success, skipped, failed)
                    : Loc.F("密码设置部分失败：成功 {0}，跳过 {1}，失败 {2}。", success, skipped, failed);
                await DialogFactory.ShowInfoAsync(this, Loc.T("批量设置密码"), summary);
                RefreshPools();
            }
            catch (JsonException)
            {
                await DialogFactory.ShowInfoAsync(this, Loc.T("批量设置密码"), Loc.T("未收到有效结果，请查看运行日志。"));
            }
        }

        private static int ReadInt(JsonElement root, string name)
        {
            if (!root.TryGetProperty(name, out JsonElement value)) return 0;
            if (value.ValueKind == JsonValueKind.Number && value.TryGetInt32(out int number)) return number;
            return value.ValueKind == JsonValueKind.String && int.TryParse(value.GetString(), out int parsed) ? parsed : 0;
        }
    }
}
