using System.Text.Json;

using SmsWorkbench.Services;

namespace SmsWorkbench.Tests;

public sealed class PaymentOperationReportTests
{
    private static JsonElement Parse(string json) => JsonDocument.Parse(json).RootElement;

    [Fact]
    public void Ledger_list_summarizes_counts_and_blocked_records()
    {
        string text = PaymentBatchReportParser.FormatPaymentOperations(Parse("""
            {"ok":true,"total":2,"replay_blocked":1,"records":[
              {"operation_id":"op_abc","idempotency_key_hash":"h1","status":"completed","replay_blocked":false,"error_code":""},
              {"operation_id":"op_def","idempotency_key_hash":"h2","status":"unknown","replay_blocked":true,"error_code":"payment_outcome_unknown"}
            ]}
            """));

        Assert.Contains("2", text);
        Assert.Contains("op_def", text);
        Assert.Contains("payment_outcome_unknown", text);
        Assert.DoesNotContain("op_abc", text);
    }

    [Fact]
    public void Ledger_list_failure_reports_the_error_code()
    {
        string text = PaymentBatchReportParser.FormatPaymentOperations(Parse("""{"ok":false,"error":"payment_operation_usage"}"""));

        Assert.Contains("payment_operation_usage", text);
    }

    [Fact]
    public void Resolve_reports_verdict_status_and_replay_state()
    {
        string paid = PaymentBatchReportParser.FormatPaymentOperationResolve(Parse("""
            {"ok":true,"status":"completed","reconciled_verdict":"paid","replay_allowed":false}
            """));
        string failed = PaymentBatchReportParser.FormatPaymentOperationResolve(Parse("""
            {"ok":true,"status":"failed","reconciled_verdict":"failed","replay_allowed":true}
            """));

        Assert.Contains("paid", paid);
        Assert.Contains("completed", paid);
        Assert.Contains("failed", failed);
        Assert.NotEqual(paid, failed);
    }

    [Fact]
    public void Resolve_failure_reports_the_error_code()
    {
        string text = PaymentBatchReportParser.FormatPaymentOperationResolve(Parse("""{"ok":false,"error":"payment_operation_not_found"}"""));

        Assert.Contains("payment_operation_not_found", text);
    }
}
