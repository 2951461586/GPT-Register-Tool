namespace SmsWorkbench
{
    public sealed class BackendTaskAlreadyRunningException : InvalidOperationException
    {
        public BackendTaskAlreadyRunningException() : base("A backend task is already running.") { }
    }

    public interface IBackendTaskCoordinator
    {
        bool IsRunning { get; }

        /// <summary>True while the active run has a pending cancel request.</summary>
        bool IsCancelling { get; }

        /// <summary>
        /// Completes when the active run finishes (immediately when idle). The
        /// window awaits this after a confirmed cancel so a follow-up action can
        /// start instead of reporting "already running".
        /// </summary>
        Task WaitForIdleAsync(CancellationToken cancellationToken = default);
        Task<BackendCommandResult> RunAsync(
            BackendCommand command,
            IProgress<BackendOutputLine>? progress = null,
            CancellationToken cancellationToken = default);
        Task<string> RunForResultAsync(
            BackendCommand command,
            IProgress<BackendOutputLine>? progress = null,
            CancellationToken cancellationToken = default);
        bool Cancel();
    }
}
