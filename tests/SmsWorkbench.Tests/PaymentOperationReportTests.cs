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
    public void Ledger_rows_parse_into_grid_rows()
    {
        var rows = PaymentBatchReportParser.ParsePaymentOperations(Parse("""
            {"ok":true,"total":2,"replay_blocked":1,"records":[
              {"operation_id":"op_abc","idempotency_key_hash":"h1","status":"completed","stage":"completed",
               "payment_method":"oaics","operation":"protocol_card_pay","attempt":1,
               "replay_blocked":false,"requires_reconciliation":false,"reconciled_verdict":"paid",
               "error_code":"","updated_at":1700000000},
              {"operation_id":"","idempotency_key_hash":"h2","status":"unknown","stage":"confirm",
               "payment_method":"oaics","operation":"protocol_card_pay","attempt":2,
               "replay_blocked":true,"requires_reconciliation":true,"reconciled_verdict":"",
               "error_code":"payment_outcome_unknown","updated_at":1700000100}
            ]}
            """));

        Assert.Equal(2, rows.Count);
        Assert.Equal("op_abc", rows[0].RecordId);
        Assert.Equal("paid", rows[0].VerdictDisplay);
        Assert.False(rows[0].ReplayBlocked);
        // A record without an operation_id falls back to its idempotency key hash.
        Assert.Equal("h2", rows[1].RecordId);
        Assert.True(rows[1].ReplayBlocked);
        Assert.Equal("payment_outcome_unknown", rows[1].ErrorCode);
        Assert.Equal(2, rows[1].Attempt);
        Assert.Equal("-", rows[1].VerdictDisplay);
    }

    [Fact]
    public void Ledger_rows_are_empty_when_the_report_failed()
    {
        Assert.Empty(PaymentBatchReportParser.ParsePaymentOperations(Parse("""{"ok":false,"error":"x"}""")));
        Assert.Empty(PaymentBatchReportParser.ParsePaymentOperations(Parse("[]")));
    }

    [Fact]
    public void Resolve_arguments_carry_id_verdict_and_optional_note()
    {
        List<string> plain = PaymentBatchService.BuildResolvePaymentOperationArguments(" h1 ", "PAID");
        Assert.Equal(
            new[] { "--desktop-ipc", "--payment-operation", "resolve", "h1", "paid" },
            plain);

        List<string> withNote = PaymentBatchService.BuildResolvePaymentOperationArguments("h2", "failed", "  not charged in dashboard ");
        Assert.Equal("--payment-operation-note", withNote[^2]);
        Assert.Equal("not charged in dashboard", withNote[^1]);
    }

    [Fact]
    public void Resolve_arguments_refuse_a_blank_id_or_unknown_verdict()
    {
        Assert.Throws<InvalidOperationException>(() => PaymentBatchService.BuildResolvePaymentOperationArguments("  ", "paid"));
        Assert.Throws<InvalidOperationException>(() => PaymentBatchService.BuildResolvePaymentOperationArguments("h1", "maybe"));
    }

    [Fact]
    public void Resolve_failure_reports_the_error_code()
    {
        string text = PaymentBatchReportParser.FormatPaymentOperationResolve(Parse("""{"ok":false,"error":"payment_operation_not_found"}"""));

        Assert.Contains("payment_operation_not_found", text);
    }
}
