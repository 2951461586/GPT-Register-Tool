namespace SmsWorkbench.Dialogs;

internal sealed record SetPasswordDialogOptions(int Workers, bool Force);

internal static class SetPasswordDialogService
{
    public static SetPasswordDialogOptions? Show(Window owner, int count, int defaultWorkers)
    {
        var dialog = new SetPasswordDialog(owner, count, defaultWorkers);
        return dialog.ShowDialog() == true ? dialog.SelectedOptions : null;
    }
}
