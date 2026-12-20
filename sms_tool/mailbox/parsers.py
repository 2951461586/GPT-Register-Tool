import logging
import re
from pathlib import Path

from .mail_otp import load_native_module
from .types import MailboxAccount
from ..observability.operator_output import emit
from ..providers import mailbox_icloud_url

_NATIVE_MAILBOX_PARSERS = load_native_module(
    "sms-messaging-rs", "sms_messaging_rs.mailbox_parsers", "RUST_ANYTHING_UNIT_MAILBOX_PARSERS"
)
_NATIVE_PARSE_MAILBOX_POOL_TEXT = getattr(_NATIVE_MAILBOX_PARSERS, "_parse_mailbox_pool_text", None)
_NATIVE_PARSE_MAILBOX_PASSWORD_TEXT = getattr(_NATIVE_MAILBOX_PARSERS, "_parse_mailbox_password_text", None)
_NATIVE_PARSE_MAILBOX_POOL_LINE = getattr(_NATIVE_MAILBOX_PARSERS, "parse_mailbox_pool_line", None)


_LOGGER = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MS_CLIENT_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
KNOWN_EMAIL_DOMAINS = (
    "hotmail.com",
    "outlook.com",
    "live.com",
    "msn.com",
    "gmail.com",
    "googlemail.com",
)


def _looks_ms_client_id(value):
    return bool(MS_CLIENT_ID_RE.fullmatch(str(value or "").strip()))


#: Refresh-token floors, per identity provider.  Real Microsoft refresh tokens are
#: long opaque blobs (measured: 800+ characters) and Google's start with ``1//``
#: and run 100+.  The floors sit far below those sizes on purpose -- the check
#: exists to catch a truncated paste off a supplier card, not to re-derive either
#: vendor's format, and a floor set at the real size would reject every token the
#: day a vendor shortens one.
REFRESH_TOKEN_MIN_LENGTH = {"microsoft": 100, "google": 40}
REFRESH_TOKEN_MIN_LENGTH_DEFAULT = 20

#: Substrings that only ever appear in a template or a hand-filled placeholder.
#: Matched case-insensitively against the whole value.
_PLACEHOLDER_MARKERS = (
    "your_refresh",
    "your-refresh",
    "your_token",
    "your-token",
    "refresh_token_here",
    "refresh-token-here",
    "changeme",
    "change_me",
    "replace_me",
    "replaceme",
    "placeholder",
    "fill_me",
    "fillme",
    "dummy_token",
    "dummy-token",
)
_TEMPLATE_SHAPE_RE = re.compile(r"^[<\[{].*[>\]}]$")


def refresh_token_finding(value, *, provider=""):
    """Classify a refresh token off a pool line.

    Returns ``(severity, reason)`` where severity is:

    * ``"reject"`` -- unambiguously a template or filler.  No working mailbox
      carries these, so the row is dropped rather than imported and left to fail
      later as an indistinguishable ``invalid_grant``.
    * ``"warn"`` -- too short to be a real token for this provider.  Reported
      with the measured length but **kept**: a false positive here silently
      deletes a working mailbox, which costs more than the placeholder it might
      catch, and this repo has never actually observed the short-token case.
    * ``""`` -- nothing to report.
    """
    token = str(value or "").strip()
    if not token:
        return "", ""
    lowered = token.lower()
    if _TEMPLATE_SHAPE_RE.match(token):
        return "reject", "wrapped in template brackets"
    for marker in _PLACEHOLDER_MARKERS:
        if marker in lowered:
            return "reject", f"contains placeholder marker {marker!r}"
    if len(set(token)) <= 2:
        return "reject", "repeated-character filler"
    floor = REFRESH_TOKEN_MIN_LENGTH.get(str(provider or "").strip().lower(), REFRESH_TOKEN_MIN_LENGTH_DEFAULT)
    if len(token) < floor:
        return "warn", f"length {len(token)} is below the {provider or 'known'} floor of {floor}"
    return "", ""


def _screen_refresh_token(value, *, provider, source_path, line_no, label):
    """Screen a refresh token off a pool line; return it, or None to drop the row.

    Rejection is reserved for values that cannot belong to a working mailbox (see
    ``refresh_token_finding``).  A short-but-plausible token is reported with its
    measured length and kept: silently dropping a working mailbox costs more than
    the placeholder this might catch.
    """
    severity, reason = refresh_token_finding(value, provider=provider)
    if severity == "reject":
        measured = len(str(value or "").strip())
        emit(
            _LOGGER,
            "[!] Skip %s %s:%s: refresh_token %s (len=%d)",
            label,
            source_path,
            line_no,
            reason,
            measured,
            extra={
                "event": "mailbox_refresh_token_rejected",
                "provider": provider,
                "line": line_no,
                "reason": reason,
            },
        )
        return None
    if severity == "warn":
        emit(
            _LOGGER,
            "[!] Suspicious %s %s:%s: refresh_token %s",
            label,
            source_path,
            line_no,
            reason,
            extra={
                "event": "mailbox_refresh_token_suspicious",
                "provider": provider,
                "line": line_no,
                "reason": reason,
            },
        )
    return value


def _split_chatai_client_refresh(p2, p3):
    p2 = str(p2 or "").strip()
    p3 = str(p3 or "").strip()
    if _looks_ms_client_id(p2):
        return p2, p3
    if _looks_ms_client_id(p3):
        return p3, p2
    return p2, p3


def _normalize_mailbox_email(email):
    value = str(email or "").strip().lstrip("\ufeff")
    if "@+" in value:
        local, suffix = value.split("@+", 1)
        suffix_lower = suffix.lower()
        for domain in KNOWN_EMAIL_DOMAINS:
            if suffix_lower.endswith(domain) and len(suffix) > len(domain):
                alias = suffix[: -len(domain)]
                repaired = f"{local}+{alias}@{domain}"
                if EMAIL_RE.match(repaired):
                    emit(_LOGGER, f"[!] Repaired malformed mailbox email: {value} -> {repaired.lower()}")
                    return repaired.lower()
    if EMAIL_RE.match(value):
        domain = value.rsplit("@", 1)[1]
        if not domain.startswith("+"):
            return value.lower()
    return ""


def _is_cfworker_line(line):
    lowered = line.lower()
    return (
        lowered.startswith("cfworker://") or lowered.endswith("@edu.liziai.cloud") or lowered.endswith("@liziai.cloud")
    )


def _is_gmail_line(line):
    return line.lower().startswith("gmail://")


def _is_remail_line(line):
    return line.lower().startswith("remail://")


def _is_smailr_line(line):
    return line.lower().startswith("smailr://")


def _parse_smailr_line(line, source_path, line_no):
    payload = line.split("://", 1)[1].strip() if "://" in line else line.strip()
    parts = [part.strip() for part in payload.split("---", 1)]
    email = _normalize_mailbox_email(parts[0] if parts else "")
    mailbox_id = parts[1] if len(parts) >= 2 else ""
    if not email or not mailbox_id:
        emit(_LOGGER, f"[!] Skip malformed Smailr mailbox line {source_path}:{line_no}")
        return None
    return MailboxAccount(
        email=email,
        source=str(source_path),
        provider="smailr",
        token=mailbox_id,
    )


def _is_icloud_url_line(line):
    return mailbox_icloud_url.is_icloud_url_line(line)


def _parse_cfworker_line(line, source_path, line_no):
    email = line.split("://", 1)[1].strip() if "://" in line else line
    email = _normalize_mailbox_email(email)
    if not email:
        emit(_LOGGER, f"[!] Skip malformed CFWorker email {source_path}:{line_no}")
        return None
    return MailboxAccount(email=email.lower(), source=str(source_path), provider="cfworker")


def _parse_remail_line(line, source_path, line_no):
    payload = line.split("://", 1)[1].strip() if "://" in line else line.strip()
    parts = [part.strip() for part in payload.split("---", 3)]
    email = _normalize_mailbox_email(parts[0] if parts else "")
    service_token = parts[1] if len(parts) >= 2 else ""
    order_no = parts[2] if len(parts) >= 3 else ""
    purchase_id = parts[3] if len(parts) >= 4 else ""
    # Older persisted ReMail rows may contain only ``email---token``.  The
    # provider can use that token first and recover the current order identity
    # through the API Key when necessary, so keep this compatibility form.
    if not email or not service_token:
        emit(_LOGGER, f"[!] Skip malformed ReMail mailbox line {source_path}:{line_no}")
        return None
    return MailboxAccount(
        email=email.lower(),
        source=str(source_path),
        provider="remail",
        token=service_token,
        order_no=order_no,
        purchase_id=purchase_id,
    )


def _parse_icloud_url_line(line, source_path, line_no):
    email, url = mailbox_icloud_url.split_icloud_url_line(line)
    email = _normalize_mailbox_email(email)
    if not email or not url:
        emit(_LOGGER, f"[!] Skip malformed iCloud OTP URL line {source_path}:{line_no}")
        return None
    return MailboxAccount(
        email=email,
        source=str(source_path),
        provider=mailbox_icloud_url.PROVIDER,
        token=url,
        auth_mode="otp_url",
    )


def _parse_gmail_line(line, source_path, line_no):
    payload = line.split("://", 1)[1].strip() if "://" in line else line.strip()
    if "----" in payload:
        parts = [part.strip() for part in payload.split("----")]
        email = _normalize_mailbox_email(parts[0] if parts else "")
        if not email:
            emit(_LOGGER, f"[!] Skip malformed Gmail email {source_path}:{line_no}")
            return None
        if len(parts) >= 4:
            client_id = parts[1]
            client_secret = parts[2]
            refresh_token = parts[3]
            access_token = parts[4] if len(parts) >= 5 else ""
            if not client_id or not client_secret or not refresh_token:
                emit(_LOGGER, f"[!] Skip malformed Gmail OAuth mailbox line {source_path}:{line_no}")
                return None
            refresh_token = _screen_refresh_token(
                refresh_token,
                provider="google",
                source_path=source_path,
                line_no=line_no,
                label="Gmail OAuth mailbox line",
            )
            if refresh_token is None:
                return None
            return MailboxAccount(
                email=email.lower(),
                refresh_token=refresh_token,
                access_token=access_token,
                source=str(source_path),
                provider="gmail",
                token=client_id,
                client_secret=client_secret,
                auth_mode="oauth_refresh",
            )
        if len(parts) == 3:
            login_password = parts[1]
            app_password = parts[2]
            if not app_password:
                emit(_LOGGER, f"[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}")
                return None
            return MailboxAccount(
                email=email.lower(),
                password=app_password,
                login_password=login_password,
                source=str(source_path),
                provider="gmail",
                auth_mode="app_password",
            )
        if len(parts) == 2:
            app_password = parts[1]
            if not app_password:
                emit(_LOGGER, f"[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}")
                return None
            return MailboxAccount(
                email=email.lower(),
                password=app_password,
                source=str(source_path),
                provider="gmail",
                auth_mode="app_password",
            )
        emit(_LOGGER, f"[!] Skip malformed Gmail mailbox line {source_path}:{line_no}")
        return None

    parts = [part.strip() for part in payload.split("---")]
    if len(parts) < 2:
        emit(_LOGGER, f"[!] Skip malformed Gmail mailbox line {source_path}:{line_no}")
        return None
    email = _normalize_mailbox_email(parts[0])
    app_password = parts[1]
    sender_name = parts[2] if len(parts) >= 3 else ""
    if not email or not app_password:
        if not email:
            emit(_LOGGER, f"[!] Skip malformed Gmail email {source_path}:{line_no}")
        return None
    return MailboxAccount(
        email=email.lower(),
        password=app_password,
        source=str(source_path),
        provider="gmail",
        auth_mode="app_password",
        sender_name=sender_name,
    )


def _native_parse_mailbox_pool_line(line: str, source_path: str | Path, source: str, line_no: int):
    native = _NATIVE_PARSE_MAILBOX_POOL_LINE
    if native is None:  # caller guards; keeps the type checker honest
        return None
    row, events = native(line, source, line_no)
    if events:
        _emit_native_parse_events(events, source_path)
    if row is None:
        return None
    return MailboxAccount(
        email=row[0],
        password=row[1],
        login_password=row[2],
        refresh_token=row[3],
        access_token=row[4],
        source=source,
        provider=row[5],
        order_no=row[6],
        token=row[7],
        client_secret=row[8],
        auth_mode=row[9],
        sender_name=row[10],
        purchase_id=row[11],
    )


def parse_mailbox_pool_line(line, source_path: str | Path = "", line_no=0):
    """Parse one mailbox-pool line with the canonical provider dispatch order.

    This is the single owner of pool-line format detection (used by both the
    file loaders below and the desktop mailbox-pool read). Returns a
    MailboxAccount, or None for blank/comment/malformed lines.
    """
    if (
        _NATIVE_PARSE_MAILBOX_POOL_LINE is not None
        and (line is None or isinstance(line, str))
        and isinstance(source_path, (str, Path))
        and isinstance(line_no, int)
        and -9223372036854775808 <= line_no < 9223372036854775808
        and _normalize_mailbox_email is _ORIG_NORMALIZE_MAILBOX_EMAIL
    ):
        return _native_parse_mailbox_pool_line(str(line or ""), source_path, str(source_path), line_no)
    line = str(line or "").strip().lstrip("\ufeff")
    if not line or line.startswith("#"):
        return None
    if _is_remail_line(line):
        return _parse_remail_line(line, source_path, line_no)
    if _is_smailr_line(line):
        return _parse_smailr_line(line, source_path, line_no)
    if _is_icloud_url_line(line):
        return _parse_icloud_url_line(line, source_path, line_no)
    if _is_cfworker_line(line):
        return _parse_cfworker_line(line, source_path, line_no)
    if _is_gmail_line(line):
        return _parse_gmail_line(line, source_path, line_no)
    if "----" in line:
        parts = line.split("----", 3)
        if len(parts) < 4:
            emit(_LOGGER, f"[!] Skip malformed chatai line {source_path}:{line_no}")
            return None
        email = _normalize_mailbox_email(parts[0].strip())
        password = parts[1].strip()
        client_id, refresh_token = _split_chatai_client_refresh(parts[2], parts[3])
        if not email or not refresh_token:
            if not email:
                emit(_LOGGER, f"[!] Skip malformed chatai email {source_path}:{line_no}")
            return None
        refresh_token = _screen_refresh_token(
            refresh_token,
            provider="microsoft",
            source_path=source_path,
            line_no=line_no,
            label="chatai line",
        )
        if refresh_token is None:
            return None
        return MailboxAccount(
            email=email.lower(),
            password=password,
            refresh_token=refresh_token,
            source=str(source_path),
            provider="chatai",
            token=client_id,
        )
    parts = line.split("---", 4)
    if len(parts) < 3:
        emit(_LOGGER, f"[!] Skip malformed mailbox line {source_path}:{line_no}")
        return None
    email, password, refresh_token = (part.strip() for part in parts[:3])
    email = _normalize_mailbox_email(email)
    access_token = parts[3].strip() if len(parts) >= 4 else ""
    if not email or not refresh_token:
        if not email:
            emit(_LOGGER, f"[!] Skip malformed mailbox email {source_path}:{line_no}")
        return None
    refresh_token = _screen_refresh_token(
        refresh_token,
        provider="microsoft",
        source_path=source_path,
        line_no=line_no,
        label="mailbox line",
    )
    if refresh_token is None:
        return None
    return MailboxAccount(
        email=email.lower(),
        password=password,
        refresh_token=refresh_token,
        access_token=access_token,
        source=str(source_path),
        provider="graph",
    )


_ORIG_PARSE_MAILBOX_POOL_LINE = parse_mailbox_pool_line
_ORIG_NORMALIZE_MAILBOX_EMAIL = _normalize_mailbox_email


def _emit_native_parse_events(events, source_path):
    for ev in events:
        kind = ev[0]
        if kind == "plain":
            emit(_LOGGER, ev[2])
        elif kind == "reject":
            _, line_no, label, provider, reason, measured = ev
            emit(
                _LOGGER,
                "[!] Skip %s %s:%s: refresh_token %s (len=%d)",
                label,
                source_path,
                line_no,
                reason,
                measured,
                extra={
                    "event": "mailbox_refresh_token_rejected",
                    "provider": provider,
                    "line": line_no,
                    "reason": reason,
                },
            )
        elif kind == "warn":
            _, line_no, label, provider, reason = ev
            emit(
                _LOGGER,
                "[!] Suspicious %s %s:%s: refresh_token %s",
                label,
                source_path,
                line_no,
                reason,
                extra={
                    "event": "mailbox_refresh_token_suspicious",
                    "provider": provider,
                    "line": line_no,
                    "reason": reason,
                },
            )


def _parse_mailbox_pool_text(text: str, source_path: str | Path = ""):
    source = str(source_path)
    if (
        _NATIVE_PARSE_MAILBOX_POOL_TEXT is not None
        and isinstance(text, str)
        and parse_mailbox_pool_line is _ORIG_PARSE_MAILBOX_POOL_LINE
    ):
        rows, events = _NATIVE_PARSE_MAILBOX_POOL_TEXT(text, source)
        if events:
            _emit_native_parse_events(events, source_path)
        return [
            MailboxAccount(
                email=row[0],
                password=row[1],
                login_password=row[2],
                refresh_token=row[3],
                access_token=row[4],
                source=source,
                provider=row[5],
                order_no=row[6],
                token=row[7],
                client_secret=row[8],
                auth_mode=row[9],
                sender_name=row[10],
                purchase_id=row[11],
            )
            for row in rows
        ]
    records = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        account = parse_mailbox_pool_line(raw, source_path, line_no)
        if account:
            records.append(account)
    return records


def _parse_mailbox_lines(path):
    """Load one mailbox text file, dispatching each line through the shared parser.

    This used to be duplicated: ``_parse_mailbox_token_file`` carried its own
    copy of the six-branch provider chain, and the two copies had drifted - the
    token-file copy had no ``----`` (chatai) branch, so a chatai line in a token
    file fell through to the ``---`` graph splitter and produced a silently
    corrupt record: ``email=a``, ``password='-b'``, ``refresh_token='-c'``.
    Format detection now lives in exactly one place.
    """
    file_path = Path(path)
    if not file_path.exists():
        return []
    return _parse_mailbox_pool_text(file_path.read_text(encoding="utf-8-sig"), file_path)


def _parse_mailbox_token_file(path):
    return _parse_mailbox_lines(path)


def _parse_mailbox_password_text(text: str, source_path: str | Path = ""):
    source = str(source_path)
    if (
        _NATIVE_PARSE_MAILBOX_PASSWORD_TEXT is not None
        and isinstance(text, str)
        and _normalize_mailbox_email is _ORIG_NORMALIZE_MAILBOX_EMAIL
    ):
        rows, events = _NATIVE_PARSE_MAILBOX_PASSWORD_TEXT(text, source)
        if events:
            _emit_native_parse_events(events, source_path)
        return [
            MailboxAccount(
                email=row[0],
                password=row[1],
                source=source,
                provider=row[2],
                auth_mode=row[3],
            )
            for row in rows
        ]
    records = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            emit(_LOGGER, f"[!] Skip malformed mailbox line {source_path}:{line_no}")
            continue
        email, password = (part.strip() for part in line.split(":", 1))
        email = _normalize_mailbox_email(email)
        if not email:
            emit(_LOGGER, f"[!] Skip malformed mailbox email {source_path}:{line_no}")
            continue
        provider = "gmail" if email.endswith(("@gmail.com", "@googlemail.com")) else "graph"
        records.append(
            MailboxAccount(
                email=email.lower(),
                password=password,
                source=source,
                provider=provider,
                auth_mode="app_password" if provider == "gmail" else "",
            )
        )
    return records


def _parse_mailbox_password_file(path):
    password_path = Path(path)
    if not password_path.exists():
        return []
    return _parse_mailbox_password_text(password_path.read_text(encoding="utf-8-sig"), password_path)


def _parse_chatai_mailbox_file(path):
    return _parse_mailbox_lines(path)
