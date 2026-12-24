"""Operator-facing log rendering: stage-based human log vs JSON machine log.

``sms_tool.log`` must read as normalized stage lines (no schema_version /
command_id / run_id envelope metadata, no raw JSON); ``sms_tool.jsonl`` keeps
the full telemetry envelope for tooling.
"""

import re
import json
import logging

from sms_tool.observability.logging_setup import (
    CorrelatedJsonFormatter,
    HumanLogFormatter,
    module_label,
    stage_display,
)


def _record(message, *, name="sms_tool.registration.progress", level=logging.INFO, args=None):
    return logging.LogRecord(name, level, __file__, 0, message, args, None)


class TestStageDisplayTests:
    def test_known_stage_renders_chinese_label_and_status(self):
        assert stage_display("email_otp_send", "running") == "阶段 · 发送邮箱验证码 (email_otp_send) — 进行中"
        assert stage_display("completed", "success") == "阶段 · 完成 (completed) — 成功"

    def test_retry_suffix_renders_against_the_base_stage(self):
        assert stage_display("auth_flow_retry", "running") == "阶段 · 授权流程（重试） (auth_flow_retry) — 进行中"

    def test_unknown_stage_falls_back_to_the_raw_code(self):
        assert stage_display("some_future_stage", "failed") == "阶段 · some_future_stage — 失败"


class TestModuleLabelTests:
    def test_known_loggers_map_to_module_labels(self):
        assert module_label("sms_tool.registration.progress") == "注册"
        assert module_label("sms_tool.registration_drivers.browser_flow.orchestrator") == "浏览器注册"
        assert module_label("proxy_bridge") == "代理桥接"
        assert module_label("sms_tool.commands.one_click") == "一键接码"
        assert module_label("sms_tool.accounts.account_liveness") == "账号测活"
        assert module_label("sms_tool.accounts.account_promotion") == "优惠检测"
        assert module_label("py.warnings") == "告警"

    def test_most_specific_prefix_wins(self):
        assert module_label("sms_tool.registration.orchestrator") == "注册"
        assert module_label("sms_tool.registration.retry_guard") == "注册"

    def test_unknown_logger_uses_the_last_dotted_segment(self):
        assert module_label("third_party.noisy") == "noisy"


class TestHumanLogFormatterTests:
    def test_stage_line_is_normalized_without_envelope_metadata(self):
        line = HumanLogFormatter().format(_record("Registration stage=%s status=%s", args=("user_register", "running")))
        assert re.search(r"^\d{2}:\d{2}:\d{2} \[\*\] \[注册\] 阶段 · 提交注册 \(user_register\) — 进行中$", line)
        assert "run_id" not in line
        assert "schema_version" not in line

    def test_level_markers(self):
        assert "[*]" in HumanLogFormatter().format(_record("note"))
        assert "[!]" in HumanLogFormatter().format(_record("warn", level=logging.WARNING))
        assert "[x]" in HumanLogFormatter().format(_record("boom", level=logging.ERROR))
        assert "[.]" in HumanLogFormatter().format(_record("dbg", level=logging.DEBUG))

    def test_proxy_credentials_are_sanitized(self):
        line = HumanLogFormatter().format(_record("upstream http://user:pass@proxy.test:8000", name="proxy_bridge"))
        assert "user:pass" not in line
        assert "[代理桥接]" in line

    def test_account_email_is_masked_in_persisted_log_text(self):
        line = HumanLogFormatter().format(_record("registration failed for user.name@example.com"))
        assert "user.name@example.com" not in line
        assert "us***@example.com" in line

    def test_account_ref_is_appended_to_the_operator_line(self):
        """Concurrent attempts must be attributable from ``sms_tool.log`` alone.

        Before this, the human channel had *zero* occurrences of ``account_ref``
        (the desktop progress line and the JSONL envelope both carry it), so
        telling two interleaved registrations apart needed time adjacency --
        which this repo's playbook explicitly rules out.
        """
        record = _record("Registration stage=%s status=%s", args=("user_register", "running"))
        record.account_ref = "77011ced116a1194"
        assert re.search(
            r"^\d{2}:\d{2}:\d{2} \[\*\] \[注册\] 阶段 · 提交注册 \(user_register\)"
            r" — 进行中 · account_ref=77011ced116a1194$",
            HumanLogFormatter().format(record),
        )

    def test_records_without_an_account_ref_keep_the_plain_shape(self):
        line = HumanLogFormatter().format(_record("Registration stage=%s status=%s", args=("user_register", "running")))
        assert "account_ref" not in line

    def test_json_machine_envelope_keeps_full_metadata(self):
        record = _record("Registration stage=%s status=%s", args=("user_register", "running"))
        data = json.loads(CorrelatedJsonFormatter().format(record))
        assert data["schema_version"] == 1
        assert "timestamp" in data
        assert data["message"] == "Registration stage=user_register status=running"

    def test_json_machine_envelope_keeps_structured_event_fields(self):
        record = _record("stage")
        record.event = "registration_stage"
        record.stage = "auth_flow"
        record.previous_stage_duration_ms = 1250
        data = json.loads(CorrelatedJsonFormatter().format(record))
        assert data["event"] == "registration_stage"
        assert data["stage"] == "auth_flow"
        assert data["previous_stage_duration_ms"] == 1250

    def test_warnings_records_drop_the_raw_path_prefix(self):
        # captureWarnings() messages look like "<abs path>.py:339: LeakWarning: <text>"
        # plus an indented copy of the offending source line. The human log keeps
        # only the category and the warning text.
        message = (
            "F:\\epsoft\\GPT-Register-Tool\\sms_tool\\managed.py:339: LeakWarning: "
            "When using a proxy, it is heavily recommended that you pass `geoip=True`.\n"
            "  self.context = self._camoucat_ctx.__enter__()"
        )
        line = HumanLogFormatter().format(_record(message, name="py.warnings", level=logging.WARNING))
        assert re.search(r"^\d{2}:\d{2}:\d{2} \[!\] \[告警\] LeakWarning: When using a proxy.*geoip=True`\.$", line)
        assert "managed.py:339" not in line
        assert "__enter__" not in line


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
