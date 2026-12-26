"""Typed account lifecycle operations shared by CLI and desktop adapters."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Any, Mapping, Iterable

from ..config import ConfigInput, LegacyConfigView, resolve_config_file, resolve_runtime_config
from ..storage import database_path
from ..kernel.native_loader import load_native_module

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

_NATIVE_ACCOUNT_LIFECYCLE = load_native_module(
    "sms-accounts-rs", "sms_accounts_rs.account_lifecycle", "RUST_ANYTHING_UNIT_ACCOUNT_LIFECYCLE"
)
_NATIVE_EMAIL_CORE = getattr(_NATIVE_ACCOUNT_LIFECYCLE, "_email_core", None)


@dataclass(frozen=True)
class AccountDeleteRequest:
    email: str
    mailbox_files: tuple[str, ...] = ()
    include_session: bool = True


@dataclass(frozen=True)
class AccountDeleteResult:
    email: str
    removed_mailbox_lines: int
    removed_database_rows: int
    archived_sessions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "removed_mailbox_lines": self.removed_mailbox_lines,
            "removed_database_rows": self.removed_database_rows,
            "archived_sessions": list(self.archived_sessions),
        }


class AccountLifecycle:
    def __init__(self, runtime_config: ConfigInput = None) -> None:
        if isinstance(runtime_config, LegacyConfigView):
            # ``CFG`` is a mutable compatibility view, not a mapping snapshot:
            # passing it to ``resolve_runtime_config`` builds an injected config
            # with ``source == <injected>``, which made relative pool paths
            # resolve against cwd instead of the active config directory.
            # Resolve the active RuntimeConfig instead so ``source`` stays real.
            runtime_config = None
        self.config = resolve_runtime_config(runtime_config)
        self._database_lock = Lock()
        self._mailbox_locks: dict[str, Lock] = {}
        self._mailbox_locks_lock = Lock()

    def delete_many(
        self,
        requests: Iterable[AccountDeleteRequest],
        *,
        workers: int = 4,
    ) -> list[AccountDeleteResult | Exception]:
        unique: dict[str, AccountDeleteRequest] = {}
        for request in requests:
            email = str(request.email or "").strip()
            if email:
                unique.setdefault(email.casefold(), request)
        if not unique:
            return []
        ordered = list(unique.values())
        results: list[AccountDeleteResult | Exception | None] = [None] * len(ordered)
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(ordered)))) as executor:
            pending = {executor.submit(self.delete, request): index for index, request in enumerate(ordered)}
            for future in as_completed(pending):
                index = pending[future]
                try:
                    results[index] = future.result()
                except Exception as exc:
                    results[index] = exc
        return [result for result in results if result is not None]

    def delete(self, request: AccountDeleteRequest) -> AccountDeleteResult:
        email = str(request.email or "").strip()
        if not email:
            raise ValueError("email is required")
        db = database_path(self.config)
        removed_rows = 0
        if db.exists():
            import sqlite3

            with self._database_lock:
                # `with sqlite3.connect(...)` is a TRANSACTION context manager,
                # not a resource one: it commits/rolls back but never closes the
                # connection, so every delete leaked a handle (and its file lock)
                # until GC. `closing()` closes it; the inner `with conn:` keeps
                # the commit-on-success / rollback-on-error behaviour.
                with closing(sqlite3.connect(db)) as conn:
                    with conn:
                        cursor = conn.execute("DELETE FROM accounts WHERE lower(email)=lower(?)", (email,))
                        removed_rows = max(0, int(cursor.rowcount or 0))
                        if removed_rows == 0:
                            # The WPF shell normalizes "@+" to "+@" (e.g.
                            # "user@+tag@hotmail.com" -> "user+tag@hotmail.com") via
                            # MailboxPoolFileStore.NormalizeEmailKey, but the database
                            # may store the original "@+" form.  The normalization is
                            # lossy (it splits "taghotmail.com" into "tag" + "hotmail.com"
                            # and reassembles with a "." that wasn't there), so a
                            # simple reverse doesn't work.  Fall back to a two-step
                            # approach: use a LIKE prefix scan to find candidates, then
                            # verify each candidate with _email_core (separator-
                            # insensitive) before deleting — this prevents accidental
                            # deletion of unrelated accounts that happen to share a
                            # prefix.
                            pattern = _email_fuzzy_pattern(email)
                            if pattern:
                                target_core = _email_core(email)
                                candidate_rows = conn.execute(
                                    "SELECT rowid, email FROM accounts WHERE lower(email) LIKE ? ESCAPE '\\'",
                                    (pattern,),
                                ).fetchall()
                                doomed_ids = [row[0] for row in candidate_rows if _email_core(row[1]) == target_core]
                                for rowid in doomed_ids:
                                    conn.execute("DELETE FROM accounts WHERE rowid=?", (rowid,))
                                removed_rows = len(doomed_ids)
        removed_lines = 0
        mailbox_files = tuple(request.mailbox_files) or self._configured_mailbox_files()
        for raw_path in mailbox_files:
            path = Path(raw_path)
            lock = self._mailbox_lock(path)
            with lock:
                if not path.is_file():
                    continue
                lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
                kept = [line for line in lines if not self._mailbox_line_matches(line, email)]
                removed_lines += len(lines) - len(kept)
                if len(kept) != len(lines):
                    path.write_text("".join(kept), encoding="utf-8")
        archived: list[str] = []
        if request.include_session:
            # Resolve relative session dirs against the project root
            # (``sms_tool/accounts/../..``) rather than ``sms_tool/sessions``
            # (``parent.parent`` from this file).
            sessions = Path(self.config.workflow("output").get("directory") or "sessions")
            if not sessions.is_absolute():
                sessions = _PROJECT_ROOT / sessions
            if sessions.is_dir():
                # Sessions are named `session_{email with '+' stripped}_{ts}.json`,
                # so one account's files share an exact filename prefix. Globbing
                # that prefix instead of parsing every session file turns a
                # ~797-file scan into a handful of opens per delete.
                archive = sessions / "_deleted"
                prefix = f"session_{email.replace('+', '').lower()}"
                for path in sessions.glob(f"{prefix}_*.json"):
                    try:
                        value = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(value, Mapping) and str(value.get("email") or "").lower() == email.lower():
                            archive.mkdir(parents=True, exist_ok=True)
                            target = archive / path.name
                            path.replace(target)
                            archived.append(str(target))
                    except Exception:
                        continue
        return AccountDeleteResult(email, removed_lines, removed_rows, tuple(archived))

    def _mailbox_lock(self, path: Path) -> Lock:
        key = str(path.resolve()).casefold()
        with self._mailbox_locks_lock:
            return self._mailbox_locks.setdefault(key, Lock())

    def _configured_mailbox_files(self) -> tuple[str, ...]:
        email_cfg = self.config.workflow("email_registration")
        candidates: list[str] = []
        for key in ("token_file", "mailbox_file", "chatai_mailbox_file"):
            value = email_cfg.get(key)
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
        for value in email_cfg.get("pool_files", ()) if isinstance(email_cfg.get("pool_files"), (list, tuple)) else ():
            if str(value).strip():
                candidates.append(str(value).strip())
        source = self.config.source
        resolved: list[str] = []
        for value in candidates:
            path = Path(value).expanduser()
            if path.is_absolute():
                resolved.append(str(path))
            else:
                # Mirror ``read_mailbox_pool``'s ``_known_mailbox_pool_files``:
                # relative token_file paths live in the config dir, falling back
                # to legacy project-root / cwd locations via resolve_config_file.
                resolved.append(str(resolve_config_file(value)))
        return tuple(dict.fromkeys(resolved))

    @staticmethod
    def _mailbox_line_matches(line: str, email: str) -> bool:
        normalized = line.strip()
        if not normalized:
            return False
        prefix = email.casefold()
        # URI-scheme pool lines (``cfworker://user@domain``, ``remail://...``,
        # ``smailr://...``, ``gmail://...``) put the scheme before the email.
        # Strip a known mailbox scheme before splitting on field separators so
        # the email field matches the plain address stored in ``accounts``.
        lowered = normalized.casefold()
        for scheme in ("cfworker://", "remail://", "smailr://", "gmail://"):
            if lowered.startswith(scheme):
                normalized = normalized[len(scheme) :]
                break
        first = normalized.split("----", 1)[0].split("---", 1)[0].split("|", 1)[0].strip().casefold()
        if first == prefix or first.startswith(prefix + "-"):
            return True
        # Also try a separator-insensitive match for the @+/+@ alias issue
        # (see _email_fuzzy_pattern for the full explanation).
        return _fuzzy_match(first, email.casefold())


def _email_core(email: str) -> str:
    """Extract the alphanumeric core (lowercased) by removing separators.

    ``sampleaccount66@+oai01hotmail.com`` and
    ``sampleaccount66+oai01@hotmail.com`` both yield
    ``sampleaccount66oai01hotmailcom``.
    """
    if _NATIVE_EMAIL_CORE is not None and isinstance(email, str):
        return _NATIVE_EMAIL_CORE(email)
    return "".join(ch for ch in email.lower() if ch.isalnum())


def _fuzzy_match(stored: str, target: str) -> bool:
    """Separator-insensitive comparison for the @+/+@ alias issue."""
    return _email_core(stored) == _email_core(target)


def _email_fuzzy_pattern(email: str) -> str:
    """Build a SQLite LIKE pattern that matches an email ignoring the
    positions of ``@`` and ``+`` separators.

    The WPF shell's ``MailboxPoolFileStore.NormalizeEmailKey`` rewrites
    ``user@+tag@hotmail.com`` to ``user+tag@hotmail.com``, but this is lossy:
    ``oai01hotmail.com`` is split into ``oai01`` + ``hotmail.com`` and
    reassembled with a ``.`` that wasn't in the original.  A simple reverse
    cannot recover the original, so we fall back to matching the alphanumeric
    characters of the local part with ``%`` wildcards between them.
    """
    local = email.split("@", 1)[0].lower()
    if not local:
        return ""
    # Extract the core local part (before any + or @)
    core = local.split("+", 1)[0]
    if not core:
        return ""
    # Build a LIKE pattern: core% — this matches any email whose local part
    # starts with the same alphanumeric core, regardless of separator placement.
    # Escape LIKE special characters in the core.
    escaped = core.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"
