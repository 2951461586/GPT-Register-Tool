"""Cross-batch retry circuit breaker for disposable mailbox registrations."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

from ..kernel.account_terminal import (
    PARTIAL_REGISTERED as PARTIAL_REGISTERED,
    _RETRY_GUARD_LOCK as _LOCK,
    mailbox_registration_status as mailbox_registration_status,
)
from ..kernel.failure_registry import (
    DEAD_END_MARKERS as DEAD_END_MARKERS,
    DEAD_END_SIGNUP_ROUTED_TO_LOGIN as DEAD_END_SIGNUP_ROUTED_TO_LOGIN,
)
from ..kernel.paths import runtime_file
from ..kernel.cross_process_gate import cross_process_write_lock
from .policy import RETRYABLE_CLASSES, dead_end_reason, registration_retry_decision
from ..kernel.sanitizer import sanitize_text
from typing import Any, cast


#: Expired non-dead-end rows older than 7 days are pruned on write so the guard
#: file stays bounded without ever discarding active cooldown/quarantine windows.
#: Permanent dead-end rows older than 90 days are also pruned on write so historical
#: addresses cannot grow the file unboundedly across months.
_STALE_EXPIRED_TTL_SECONDS = 7 * 86_400
_STALE_DEAD_END_TTL_SECONDS = 90 * 86_400
#: Schema/meta/legacy-import init and stale-row pruning run once per DB per window,
#: not on every hot-path connection / failed-attempt write.
_SQLITE_PRUNE_INTERVAL_SECONDS = 3600.0
_SQLITE_CACHE_LOCK = threading.Lock()
_SQLITE_INITIALIZED_PATHS: set[str] = set()
_SQLITE_LAST_PRUNE_AT: dict[str, float] = {}
_SQLITE_MAGIC = b"SQLite format 3\x00"

_SQLITE_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
CREATE TABLE IF NOT EXISTS retry_guard_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS registration_retry_guard (
    email TEXT PRIMARY KEY,
    consecutive INTEGER NOT NULL DEFAULT 0,
    otp_pending_count INTEGER NOT NULL DEFAULT 0,
    failure_class TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_attempt_at REAL NOT NULL DEFAULT 0,
    cooldown_until REAL NOT NULL DEFAULT 0,
    quarantined INTEGER NOT NULL DEFAULT 0,
    quarantine_reason TEXT NOT NULL DEFAULT '',
    quarantine_until REAL NOT NULL DEFAULT 0,
    dead_end INTEGER NOT NULL DEFAULT 0,
    registration_status TEXT NOT NULL DEFAULT '',
    dead_end_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_retry_guard_dead_end
    ON registration_retry_guard(dead_end) WHERE dead_end = 1;
CREATE INDEX IF NOT EXISTS idx_retry_guard_quarantined
    ON registration_retry_guard(quarantined) WHERE quarantined = 1;
CREATE INDEX IF NOT EXISTS idx_retry_guard_cooldown
    ON registration_retry_guard(cooldown_until) WHERE cooldown_until > 0;
"""

_UPSERT_ROW_SQL = """
INSERT OR REPLACE INTO registration_retry_guard (
    email, consecutive, otp_pending_count, failure_class, last_error,
    last_attempt_at, cooldown_until, quarantined, quarantine_reason,
    quarantine_until, dead_end, registration_status, dead_end_reason
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_IMPORT_ROW_SQL = _UPSERT_ROW_SQL.replace("INSERT OR REPLACE", "INSERT OR IGNORE", 1)


def _is_sqlite_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if path.stat().st_size == 0:
            return True
        with path.open("rb") as handle:
            return handle.read(16) == _SQLITE_MAGIC
    except OSError:
        return False


def _unlink_sqlite_bundle(path: Path) -> None:
    with _SQLITE_CACHE_LOCK:
        _SQLITE_INITIALIZED_PATHS.discard(str(path.resolve()))
        _SQLITE_LAST_PRUNE_AT.pop(str(path.resolve()), None)
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        with contextlib.suppress(OSError):
            candidate.unlink()


def _row_to_sql_params(email_key: str, row: Mapping[str, object]) -> tuple[object, ...]:
    dead_end = 1 if row.get("dead_end") else 0
    quarantined = 1 if row.get("quarantined") else 0
    reg_status = str(row.get("registration_status") or (PARTIAL_REGISTERED if dead_end else ""))
    return (
        email_key,
        _as_int(row.get("consecutive")),
        _as_int(row.get("otp_pending_count")),
        str(row.get("failure_class") or ""),
        str(row.get("last_error") or ""),
        _as_float(row.get("last_attempt_at")),
        _as_float(row.get("cooldown_until")),
        quarantined,
        str(row.get("quarantine_reason") or ""),
        _as_float(row.get("quarantine_until")),
        dead_end,
        reg_status,
        str(row.get("dead_end_reason") or ""),
    )


def _sqlite_row_to_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, object]:
    dead_end = bool(row["dead_end"])
    quarantined = bool(row["quarantined"])
    return {
        "consecutive": _as_int(row["consecutive"]),
        "otp_pending_count": _as_int(row["otp_pending_count"]),
        "failure_class": str(row["failure_class"] or ""),
        "last_error": str(row["last_error"] or ""),
        "last_attempt_at": _as_int(row["last_attempt_at"]),
        "cooldown_until": _as_int(row["cooldown_until"]),
        "quarantined": quarantined,
        "quarantine_reason": str(row["quarantine_reason"] or ""),
        "quarantine_until": _as_int(row["quarantine_until"]),
        "dead_end": dead_end,
        "registration_status": str(row["registration_status"] or (PARTIAL_REGISTERED if dead_end else "")),
        "dead_end_reason": str(row["dead_end_reason"] or ""),
    }


def _as_float(value: object) -> float:
    """``float(value or 0)`` with the object type narrowed for the checker.

    The values come from the retry-guard JSON store, so a missing key and an
    empty string both mean zero. ``cast`` is used instead of an ``isinstance``
    guard on purpose: an unexpected type must keep raising exactly as
    ``float()`` did before annotations existed, rather than silently becoming 0.
    """
    return float(cast("float | int | str", value or 0))


def _as_int(value: object) -> int:
    """``int(value or 0)`` with the same object-to-scalar narrowing as ``_as_float``."""
    return int(cast("float | int | str", value or 0))


def _dead_end_reason(error: object) -> str:
    """Return the matched marker when ``error`` is a permanent dead end."""
    return dead_end_reason(error)


class RegistrationRetryGuard:
    """Track consecutive retryable failures per mailbox.

    The guard is intentionally separate from account storage: a failed signup
    must not create a misleading account row, while repeated attempts still
    need a durable cooldown across WPF/CLI invocations.

    A cooldown and a dead end are deliberately different states: the first is
    released by the clock, the second never is (see ``DEAD_END_MARKERS``).
    """

    RETRYABLE_CLASSES = RETRYABLE_CLASSES

    def __init__(
        self,
        config: Mapping | None = None,
        *,
        path: Path | None = None,
        threshold: int = 2,
        cooldown_seconds: int | None = None,
        otp_pending_quarantine_threshold: int | None = None,
        otp_pending_quarantine_seconds: int | None = None,
    ) -> None:
        _raw_registration: object = config.get("registration") if isinstance(config, Mapping) else {}
        registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
        _raw_retry_policy: object = registration.get("retry_policy")
        retry_policy = _raw_retry_policy if isinstance(_raw_retry_policy, Mapping) else {}
        self.path = Path(path) if path is not None else runtime_file(config or {}, "registration_retry_guard.sqlite3")
        self._legacy_json_path: Path | None = (
            runtime_file(config or {}, "registration_retry_guard.json") if path is None else None
        )
        self._use_sqlite = self.path.suffix.lower() != ".json"
        self.threshold = max(1, int(threshold or 2))
        configured_cooldown = retry_policy.get("cross_batch_cooldown_seconds", 1800)
        self.cooldown_seconds = max(
            60,
            int(configured_cooldown if cooldown_seconds is None else cooldown_seconds),
        )
        configured_quarantine = retry_policy.get("otp_pending_quarantine_threshold", 2)
        self.otp_pending_quarantine_threshold = max(
            2,
            int(
                configured_quarantine if otp_pending_quarantine_threshold is None else otp_pending_quarantine_threshold
            ),
        )
        # 🔴 2026-09-18 拍板：OTP-pending 隔离**有期限**，不再是永久。
        #
        # 原先 ``quarantined: true`` 配合 ``cooldown_until: 0`` 表示「永久」，
        # 那只在「服务端对这个**地址**永久拒绝派发」的假设下成立。而
        # ``passwordless_email_otp_send_pending`` 是**服务端事务状态**，完全
        # 可能只反映一次灰度 / 限流窗口 —— 窗口关闭后同一地址又能拿到码。
        # 实测（09-18 批次 29896）被隔离的地址首次 stuck 与本次相隔数小时、
        # 换了出口，是**地址属性**没错，但原先**没有任何机制让它们回来**。
        #
        # 到期语义是「**重新计时**」而不是「永久豁免」：读取侧把过期隔离视为
        # 未隔离（``_quarantine_active``），``record`` 同时把
        # ``otp_pending_count`` 归零 —— 否则下一次 stuck 会从旧计数继续累加、
        # 立刻又越过阈值，TTL 等于白加。
        #
        # 下限 60s 与 ``cooldown_seconds`` 同款：写 0 会让「到期时刻」与
        # 「写入时刻」重合，而 ``_quarantine_active`` 用 ``until <= 0`` 表示
        # 「未设 TTL」⇒ 语义会打架。
        configured_quarantine_ttl = retry_policy.get("otp_pending_quarantine_seconds", 86400)
        self.otp_pending_quarantine_seconds = max(
            60,
            int(
                configured_quarantine_ttl if otp_pending_quarantine_seconds is None else otp_pending_quarantine_seconds
            ),
        )

    @staticmethod
    def _email(email: object) -> str:
        return str(email or "").strip().casefold()

    def _quarantine_active(self, row: Mapping | None, now: float) -> bool:
        """True when an OTP-pending quarantine is still inside its TTL window.

        **单一 owner**：``check`` / ``quarantined_emails`` /
        ``blocked_email_states`` / ``record`` 四个读点全部走这里，所以它们不会
        各自漂移（曾经的形态是四处各自 ``row.get("quarantined")``）。

        ``quarantine_until`` 缺失时回落到
        ``last_attempt_at + otp_pending_quarantine_seconds`` —— 这样**加 TTL
        之前**写下的记录（09-18 及更早隔离的那些地址）也会自然到期，不需要
        手工清理脚本。只有两个字段都读不到才答 ``True``（保守：误放行一个地址
        要烧一个邮箱 OTP，宁可多关一会儿）。
        """
        if not isinstance(row, Mapping) or not row.get("quarantined"):
            return False
        until = float(row.get("quarantine_until") or 0)
        if until <= 0:
            last = float(row.get("last_attempt_at") or 0)
            until = last + self.otp_pending_quarantine_seconds if last > 0 else 0
        return until <= 0 or until > now

    @staticmethod
    def _parse_json_dict(target: Path) -> dict[str, dict[str, object]] | None:
        try:
            value = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def _init_sqlite_conn(self, conn: sqlite3.Connection, inline_seed: Mapping[str, object] | None = None) -> None:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'registration_retry_guard'"
        ).fetchone()
        if not has_table:
            conn.executescript(_SQLITE_SCHEMA)
        meta = conn.execute("SELECT value FROM retry_guard_meta WHERE key = 'legacy_json_imported'").fetchone()
        if meta and str(meta[0]) == "1" and inline_seed is None:
            return
        seed = inline_seed
        if seed is None and self._legacy_json_path is not None and self._legacy_json_path.is_file():
            seed = self._parse_json_dict(self._legacy_json_path) or {}
        with conn:
            if isinstance(seed, Mapping) and seed:
                params = [
                    _row_to_sql_params(self._email(raw_key), raw_row)
                    for raw_key, raw_row in seed.items()
                    if self._email(raw_key) and isinstance(raw_row, Mapping)
                ]
                if params:
                    conn.executemany(_IMPORT_ROW_SQL, params)
            conn.execute("INSERT OR REPLACE INTO retry_guard_meta(key, value) VALUES ('legacy_json_imported', '1')")

    @contextmanager
    def _sqlite_conn(self, *, create: bool):
        inline_seed: dict[str, dict[str, object]] | None = None
        if self.path.is_file() and not _is_sqlite_file(self.path):
            inline_seed = self._parse_json_dict(self.path)
            if inline_seed is None and not create:
                yield None
                return
            _unlink_sqlite_bundle(self.path)
        elif not self.path.is_file():
            has_legacy = self._legacy_json_path is not None and self._legacy_json_path.is_file()
            if not create and not has_legacy:
                yield None
                return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = sqlite3.connect(str(self.path), timeout=10.0)
        except sqlite3.Error:
            if not create:
                yield None
                return
            _unlink_sqlite_bundle(self.path)
            conn = sqlite3.connect(str(self.path), timeout=10.0)
        try:
            self._ensure_sqlite_initialized(conn, inline_seed=inline_seed)
            yield conn
        except sqlite3.DatabaseError:
            conn.close()
            if not create:
                yield None
                return
            _unlink_sqlite_bundle(self.path)
            conn = sqlite3.connect(str(self.path), timeout=10.0)
            try:
                self._ensure_sqlite_initialized(conn, inline_seed=inline_seed)
                yield conn
            finally:
                conn.close()
        else:
            conn.close()

    def _ensure_sqlite_initialized(
        self, conn: sqlite3.Connection, inline_seed: Mapping[str, object] | None = None
    ) -> None:
        # Per-connection settings must always run on a fresh connection; only
        # the schema/meta/legacy-import queries are memoized per DB path.
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        key = str(self.path.resolve())
        with _SQLITE_CACHE_LOCK:
            already = inline_seed is None and key in _SQLITE_INITIALIZED_PATHS
        if already:
            return
        self._init_sqlite_conn(conn, inline_seed=inline_seed)
        with _SQLITE_CACHE_LOCK:
            _SQLITE_INITIALIZED_PATHS.add(key)

    def _prune_stale_sqlite_throttled(self, conn: sqlite3.Connection, now: float) -> None:
        key = str(self.path.resolve())
        with _SQLITE_CACHE_LOCK:
            last = _SQLITE_LAST_PRUNE_AT.get(key, 0.0)
            if now - last < _SQLITE_PRUNE_INTERVAL_SECONDS:
                return
            _SQLITE_LAST_PRUNE_AT[key] = now
        self._prune_stale_sqlite(conn, now)

    def _prune_stale_sqlite(self, conn: sqlite3.Connection, now: float) -> None:
        cutoff = now - _STALE_EXPIRED_TTL_SECONDS
        dead_end_cutoff = now - _STALE_DEAD_END_TTL_SECONDS
        conn.execute(
            "DELETE FROM registration_retry_guard WHERE dead_end = 1 AND last_attempt_at > 0 AND last_attempt_at <= ?",
            (dead_end_cutoff,),
        )
        conn.execute(
            """
            DELETE FROM registration_retry_guard
            WHERE dead_end = 0
              AND cooldown_until <= ?
              AND last_attempt_at > 0
              AND last_attempt_at <= ?
              AND (
                  quarantined = 0
                  OR (quarantine_until > 0 AND quarantine_until <= ?)
                  OR (quarantine_until <= 0 AND last_attempt_at + ? <= ?)
              )
            """,
            (now, cutoff, now, self.otp_pending_quarantine_seconds, now),
        )

    def _read(self) -> dict[str, dict[str, object]]:
        if self._use_sqlite:
            with self._sqlite_conn(create=False) as conn:
                if conn is None:
                    return {}
                rows = conn.execute("SELECT * FROM registration_retry_guard").fetchall()
                return {str(row["email"]): _sqlite_row_to_dict(row) for row in rows}
        parsed = self._parse_json_dict(self.path)
        return parsed if parsed is not None else {}

    def _prune_stale(self, data: dict[str, dict[str, object]], now: float) -> None:
        cutoff = now - _STALE_EXPIRED_TTL_SECONDS
        dead_end_cutoff = now - _STALE_DEAD_END_TTL_SECONDS
        stale = [
            key
            for key, row in data.items()
            if isinstance(row, Mapping)
            and (
                (bool(row.get("dead_end")) and 0 < _as_float(row.get("last_attempt_at")) <= dead_end_cutoff)
                or (
                    not row.get("dead_end")
                    and not self._quarantine_active(row, now)
                    and _as_float(row.get("cooldown_until")) <= now
                    and 0 < _as_float(row.get("last_attempt_at")) <= cutoff
                )
            )
        ]
        for key in stale:
            data.pop(key, None)

    def _write(self, value: Mapping[str, object]) -> None:
        if self._use_sqlite:
            with self._sqlite_conn(create=True) as conn:
                assert conn is not None
                params = [
                    _row_to_sql_params(self._email(raw_key), raw_row)
                    for raw_key, raw_row in value.items()
                    if self._email(raw_key) and isinstance(raw_row, Mapping)
                ]
                with conn:
                    conn.execute("DELETE FROM registration_retry_guard")
                    if params:
                        conn.executemany(_UPSERT_ROW_SQL, params)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(json.dumps(value, ensure_ascii=True, separators=(",", ":")), encoding="utf-8")
        temp.replace(self.path)

    @contextmanager
    def _locked(self):
        with _LOCK, cross_process_write_lock(self.path.with_suffix(".lock"), timeout=10):
            yield

    def _read_single_row(self, key: str) -> Mapping[str, object]:
        if self._use_sqlite:
            with self._sqlite_conn(create=False) as conn:
                if conn is None:
                    return {}
                sql_row = conn.execute("SELECT * FROM registration_retry_guard WHERE email = ?", (key,)).fetchone()
                return _sqlite_row_to_dict(sql_row) if sql_row is not None else {}
        raw = self._read().get(key)
        return raw if isinstance(raw, Mapping) else {}

    def check(self, email: object) -> dict[str, Any]:
        # Heterogeneous on purpose (``deferred``/``dead_end`` are bools,
        # ``consecutive``/``remaining_seconds`` ints, ``reason`` a str); the
        # old ``object`` value type forced every caller to cast before int().
        key = self._email(email)
        if not key:
            return {"deferred": False, "consecutive": 0, "remaining_seconds": 0}
        # SQLite reads run under WAL and need no exclusive cross-process write
        # lock (only the legacy JSON file path still serializes readers).
        if self._use_sqlite:
            row = self._read_single_row(key)
        else:
            with self._locked():
                row = self._read_single_row(key)
        now = time.time()
        until = _as_float(row.get("cooldown_until")) if isinstance(row, Mapping) else 0
        remaining = max(0, int(until - now))
        dead_end = bool(row.get("dead_end")) if isinstance(row, Mapping) else False
        # 过期隔离在这里被释放 —— 调用方不需要任何额外的清理步骤。
        quarantined = self._quarantine_active(row, now)
        return {
            # A dead end also reports ``deferred`` so any caller that only
            # understands the cooldown contract still refuses to attempt it --
            # the two states differ in *why* they are skipped, not in whether
            # the address may be driven again.
            "deferred": remaining > 0 or dead_end or quarantined,
            "dead_end": dead_end,
            "registration_status": PARTIAL_REGISTERED if dead_end else "",
            "dead_end_reason": str(row.get("dead_end_reason") or "") if isinstance(row, Mapping) else "",
            "quarantined": quarantined,
            "quarantine_reason": str(row.get("quarantine_reason") or "") if isinstance(row, Mapping) else "",
            "otp_pending_count": _as_int(row.get("otp_pending_count")) if isinstance(row, Mapping) else 0,
            "consecutive": _as_int(row.get("consecutive")) if isinstance(row, Mapping) else 0,
            "remaining_seconds": remaining,
            "failure_class": str(row.get("failure_class") or "") if isinstance(row, Mapping) else "",
        }

    def _next_recorded_row(
        self,
        previous: Mapping[str, object],
        *,
        now: int,
        failure_class: str,
        error: str,
        success: bool,
    ) -> tuple[str, dict[str, object] | None]:
        """Compute ``("keep" | "delete" | "upsert", next_row)`` without storage coupling."""
        if previous.get("quarantined") and not self._quarantine_active(previous, now):
            # 隔离已过 TTL ⇒ 当作全新开始。**必须整行丢弃 previous**：只把
            # ``quarantined`` 当成 False 的话，``otp_pending_count`` 会从旧值
            # 继续累加，下一次 stuck 立刻又越过阈值重新隔离 —— TTL 白加。
            previous = {}
        if success:
            return "delete", None
        if previous.get("dead_end") or self._quarantine_active(previous, now):
            # A later failed attempt cannot erase a terminal guard verdict.
            return "keep", None
        decision = registration_retry_decision(
            error,
            failure_class=str(failure_class or "").strip().lower(),
        )
        if decision.guard_action == "otp_pending":
            pending_count = _as_int(previous.get("otp_pending_count")) + 1
            quarantined = pending_count >= self.otp_pending_quarantine_threshold
            return "upsert", {
                "consecutive": pending_count,
                "otp_pending_count": pending_count,
                "failure_class": str(failure_class or decision.failure_class)[:40],
                "last_error": sanitize_text(error)[:160],
                "last_attempt_at": now,
                "cooldown_until": int(now + self.cooldown_seconds) if not quarantined else 0,
                "quarantined": quarantined,
                "quarantine_reason": "email_otp_send_stuck" if quarantined else "",
                "quarantine_until": int(now + self.otp_pending_quarantine_seconds) if quarantined else 0,
            }
        if decision.guard_action == "cooldown":
            same_class = str(previous.get("failure_class") or "") == str(failure_class or "")
            consecutive = _as_int(previous.get("consecutive")) + 1 if same_class else 1
            cooldown_until = 0
            if consecutive >= self.threshold:
                multiplier = 1 << min(consecutive - self.threshold, 4)
                duration = min(self.cooldown_seconds * multiplier, max(self.cooldown_seconds, 21600))
                cooldown_until = int(now + duration)
            return "upsert", {
                "consecutive": consecutive,
                "failure_class": str(failure_class or "")[:40],
                "last_error": sanitize_text(error)[:160],
                "last_attempt_at": now,
                "cooldown_until": cooldown_until,
            }
        if decision.guard_action == "dead_end":
            reason = _dead_end_reason(error)
            if reason:
                return "upsert", {
                    "consecutive": _as_int(previous.get("consecutive")),
                    "failure_class": str(failure_class or "")[:40],
                    "last_error": sanitize_text(error)[:160],
                    "last_attempt_at": now,
                    "cooldown_until": 0,
                    "dead_end": True,
                    "registration_status": PARTIAL_REGISTERED,
                    "dead_end_reason": reason,
                }
        return "delete", None

    def record(self, email: object, *, failure_class: str = "", error: str = "", success: bool = False) -> None:
        key = self._email(email)
        if not key:
            return
        with self._locked():
            now = int(time.time())
            if self._use_sqlite:
                with self._sqlite_conn(create=True) as conn:
                    assert conn is not None
                    sql_prev = conn.execute("SELECT * FROM registration_retry_guard WHERE email = ?", (key,)).fetchone()
                    previous: Mapping[str, object] = _sqlite_row_to_dict(sql_prev) if sql_prev is not None else {}
                    action, next_row = self._next_recorded_row(
                        previous, now=now, failure_class=failure_class, error=error, success=success
                    )
                    if action == "keep":
                        return
                    with conn:
                        if action == "delete":
                            conn.execute("DELETE FROM registration_retry_guard WHERE email = ?", (key,))
                        elif next_row is not None:
                            conn.execute(_UPSERT_ROW_SQL, _row_to_sql_params(key, next_row))
                        self._prune_stale_sqlite_throttled(conn, now)
                return

            data = self._read()
            _raw_previous: object = data.get(key)
            prev_map: Mapping[str, object] = _raw_previous if isinstance(_raw_previous, Mapping) else {}
            action, next_row = self._next_recorded_row(
                prev_map, now=now, failure_class=failure_class, error=error, success=success
            )
            if action == "keep":
                return
            if action == "delete":
                data.pop(key, None)
            elif next_row is not None:
                data[key] = next_row
            self._prune_stale(data, now)
            self._write(data)

    def dead_end_emails(self) -> set[str]:
        """Every address carrying a permanent dead-end verdict, in one read."""
        with self._locked():
            if self._use_sqlite:
                with self._sqlite_conn(create=False) as conn:
                    if conn is None:
                        return set()
                    rows = conn.execute("SELECT email FROM registration_retry_guard WHERE dead_end = 1").fetchall()
                    return {str(row[0]).strip().casefold() for row in rows if row[0]}
            data = self._read()
        return {
            str(key).strip().casefold() for key, row in data.items() if isinstance(row, Mapping) and row.get("dead_end")
        }

    def quarantined_emails(self) -> set[str]:
        """Addresses isolated after repeated OTP dispatch pending verdicts."""
        now = time.time()
        with self._locked():
            if self._use_sqlite:
                with self._sqlite_conn(create=False) as conn:
                    if conn is None:
                        return set()
                    rows = conn.execute(
                        "SELECT email, quarantined, quarantine_until, last_attempt_at "
                        "FROM registration_retry_guard WHERE quarantined = 1"
                    ).fetchall()
                    return {
                        str(row["email"]).strip().casefold() for row in rows if self._quarantine_active(dict(row), now)
                    }
            data = self._read()
        return {str(key).strip().casefold() for key, row in data.items() if self._quarantine_active(row, now)}

    def failure_counts(self) -> dict[str, int]:
        """Return non-terminal consecutive failure counts in one read for queue ordering."""
        with self._locked():
            if self._use_sqlite:
                with self._sqlite_conn(create=False) as conn:
                    if conn is None:
                        return {}
                    rows = conn.execute(
                        "SELECT email, consecutive FROM registration_retry_guard WHERE dead_end = 0 AND consecutive > 0"
                    ).fetchall()
                    return {str(row[0]).strip().casefold(): int(row[1]) for row in rows if row[0] and int(row[1]) > 0}
            data = self._read()
        counts: dict[str, int] = {}
        for key, row in data.items():
            if not isinstance(row, Mapping) or row.get("dead_end"):
                continue
            count = _as_int(row.get("consecutive"))
            if count > 0:
                counts[str(key).strip().casefold()] = count
        return counts

    def blocked_email_states(self) -> dict[str, str]:
        """Read all cross-batch blocks once for candidate-pool filtering."""
        now = time.time()
        with self._locked():
            if self._use_sqlite:
                with self._sqlite_conn(create=False) as conn:
                    if conn is None:
                        return {}
                    rows = conn.execute(
                        "SELECT email, dead_end, quarantined, quarantine_until, last_attempt_at, cooldown_until "
                        "FROM registration_retry_guard "
                        "WHERE dead_end = 1 OR quarantined = 1 OR cooldown_until > ?",
                        (now,),
                    ).fetchall()
                result_sql: dict[str, str] = {}
                for row in rows:
                    normalized = str(row["email"]).strip().casefold()
                    if row["dead_end"]:
                        result_sql[normalized] = "dead_end"
                    elif self._quarantine_active(dict(row), now):
                        result_sql[normalized] = "otp_pending_quarantine"
                    elif _as_float(row["cooldown_until"]) > now:
                        result_sql[normalized] = "cooldown"
                return result_sql
            data = self._read()
        result: dict[str, str] = {}
        for key, row in data.items():
            if not isinstance(row, Mapping):
                continue
            normalized = str(key).strip().casefold()
            if row.get("dead_end"):
                result[normalized] = "dead_end"
            elif self._quarantine_active(row, now):
                result[normalized] = "otp_pending_quarantine"
            elif _as_float(row.get("cooldown_until")) > now:
                result[normalized] = "cooldown"
        return result

    def mark_dead_end(self, email: object, *, reason: str = "", error: str = "") -> None:
        """Permanently block an address the server already called registered."""
        key = self._email(email)
        if not key:
            return
        detail = sanitize_text(error or reason or "user_already_exists")
        marker = _dead_end_reason(reason) or _dead_end_reason(error) or "user_already_exists"
        with self._locked():
            now = int(time.time())
            if self._use_sqlite:
                with self._sqlite_conn(create=True) as conn:
                    assert conn is not None
                    prev_sql = conn.execute(
                        "SELECT consecutive, failure_class FROM registration_retry_guard WHERE email = ?", (key,)
                    ).fetchone()
                    next_row = {
                        "consecutive": _as_int(prev_sql["consecutive"]) if prev_sql is not None else 0,
                        "failure_class": str((prev_sql["failure_class"] if prev_sql is not None else "") or "account")[
                            :40
                        ],
                        "last_error": detail[:160],
                        "last_attempt_at": now,
                        "cooldown_until": 0,
                        "dead_end": True,
                        "registration_status": PARTIAL_REGISTERED,
                        "dead_end_reason": marker,
                    }
                    with conn:
                        conn.execute(_UPSERT_ROW_SQL, _row_to_sql_params(key, next_row))
                        self._prune_stale_sqlite_throttled(conn, now)
                return

            data = self._read()
            _raw_previous: object = data.get(key)
            previous: Mapping = _raw_previous if isinstance(_raw_previous, Mapping) else {}
            data[key] = {
                "consecutive": _as_int(previous.get("consecutive")),
                "failure_class": str(previous.get("failure_class") or "account")[:40],
                "last_error": detail[:160],
                "last_attempt_at": now,
                "cooldown_until": 0,
                "dead_end": True,
                "registration_status": PARTIAL_REGISTERED,
                "dead_end_reason": marker,
            }
            self._prune_stale(data, now)
            self._write(data)


__all__ = ["RegistrationRetryGuard"]
