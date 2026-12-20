//! Thin delegates to the shared mailbox-pool parser (`sms_py_common::mailbox_pool`).

#![forbid(unsafe_code)]

pub use sms_py_common::mailbox_pool::{
    ParsedPasswordRow,
    ParsedPoolLine as ParsedMailboxRow,
    PoolParseEvent as MailboxParseEvent,
};

/// Single-line mailbox pool parser (`sms_tool/mailbox/parsers.py::parse_mailbox_pool_line`).
pub fn parse_mailbox_pool_line(
    line: &str,
    source_path: &str,
    line_no: i64,
) -> (Option<ParsedMailboxRow>, Vec<MailboxParseEvent>) {
    sms_py_common::mailbox_pool::parse_mailbox_pool_line(line, source_path, line_no)
}

/// Whole-file mailbox pool parser (`sms_tool/mailbox/parsers.py::_parse_mailbox_pool_text`).
pub fn _parse_mailbox_pool_text(
    text: &str,
    source_path: &str,
) -> (Vec<ParsedMailboxRow>, Vec<MailboxParseEvent>) {
    sms_py_common::mailbox_pool::_parse_mailbox_pool_text(text, source_path)
}

/// Whole-file password mailbox parser (`sms_tool/mailbox/parsers.py::_parse_mailbox_password_text`).
pub fn _parse_mailbox_password_text(
    text: &str,
    source_path: &str,
) -> (Vec<ParsedPasswordRow>, Vec<MailboxParseEvent>) {
    sms_py_common::mailbox_pool::parse_mailbox_password_text(text, source_path)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_pool_and_password_files() {
        let rt = "M.C500_BAY.0.U.-".to_string() + &"AbCdEf1234".repeat(10);
        let pool = format!(
            "# comment\nremail://a@example.com---tok1---ord1---pid1\n\
             b@outlook.com----pw----{rt}----12345678-1234-1234-1234-123456789abc\n\
             badline\n"
        );
        let (rows, events) = _parse_mailbox_pool_text(&pool, "pool.txt");
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].provider, "remail");
        assert_eq!(rows[1].provider, "chatai");
        assert_eq!(events.len(), 1);

        let single = "remail://single@example.com---tok---ord---pid";
        let (s_row, s_events) = parse_mailbox_pool_line(single, "x.txt", 3);
        let s_row = s_row.expect("row");
        assert_eq!(s_row.provider, "remail");
        assert_eq!(s_row.email, "single@example.com");
        assert!(s_events.is_empty());
        let (empty_row, empty_events) = parse_mailbox_pool_line("  # comment", "x.txt", 4);
        assert!(empty_row.is_none());
        assert!(empty_events.is_empty());

        let pw_text = "alice@gmail.com:app_pw\nbob@outlook.com:ms_pw\nno_colon\n";
        let (p_rows, p_events) = _parse_mailbox_password_text(pw_text, "pw.txt");
        assert_eq!(p_rows.len(), 2);
        assert_eq!(p_rows[0].provider, "gmail");
        assert_eq!(p_rows[0].auth_mode, "app_password");
        assert_eq!(p_rows[1].provider, "graph");
        assert_eq!(p_events.len(), 1);
    }
}
