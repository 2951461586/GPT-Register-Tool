"""Pins the pure-email TXT export branch and phone settings exposure in WPF."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_export_format_dialog_offers_plain_email_tag():
    xaml = (ROOT / "SmsWorkbench/Dialogs/ExportFormatDialog.xaml").read_text(encoding="utf-8")
    assert 'Tag="emails"' in xaml
    assert "纯邮箱 TXT - 一行一个邮箱（含 CFWorker）" in xaml


def test_main_window_dispatches_emails_before_fallback_converter():
    cs = (ROOT / "SmsWorkbench/Views/MainWindow.Export.cs").read_text(encoding="utf-8")
    emails_branch = cs.index('format.Equals("emails", StringComparison.OrdinalIgnoreCase)')
    fallback_branch = cs.index("await ExportAccountsConvertedJsonAsync(")
    assert emails_branch < fallback_branch
    assert "ExportPlainEmailsAsync(rows, rootDir, Log)" in cs


def test_settings_catalog_exposes_phone_country_and_price_fields():
    cs = (ROOT / "SmsWorkbench/Services/SettingsCatalog.cs").read_text(encoding="utf-8")
    for key in (
        "phone_provider_country",
        "phone_provider_service",
        "phone_provider_min_price",
        "phone_provider_target_price",
        "phone_provider_max_price",
        "phone_provider_number_attempts",
    ):
        assert key in cs
