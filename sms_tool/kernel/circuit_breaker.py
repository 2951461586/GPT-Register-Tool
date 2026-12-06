"""Batch-level circuit breaker for environment failures (P2-2).

The per-account machinery already knows when a *single* registration should not
be retried (:class:`~sms_tool.registration.retry_guard.RegistrationRetryGuard`)
and when a *single* proxy is unhealthy
(:class:`~sms_tool.proxy.health.ProxyHealthTracker`). Neither one can see the
pattern that actually destroys a batch: when the environment dies -- the proxy
pool goes down, or the signup page changes shape -- every account fails the same
way, and the batch walks through the entire mailbox list before anyone notices.

This is the missing whole-batch stop: N consecutive environment failures trip
the breaker and the remaining accounts are parked instead of consumed.

What counts as an environment failure is not a new judgement call --
``RETRYABLE_CLASSES`` already answers it. Those are the classes the retry policy
considers "the environment failed, a retry might help"; if retrying does not
help for ``threshold`` accounts in a row, the environment is broken.
``account`` / ``mailbox`` / ``rate_limit`` are per-account verdicts and must
never trip a batch-level breaker.
"""

from __future__ import annotations

from collections import deque
from typing import Any

import threading

from .failure_registry import OTP_MAILBOX_SIDE_MARKER, RETRYABLE_CLASSES

# Consecutive environment failures tolerated before the batch parks itself.
# Matches the reference implementation's "3 consecutive network/env errors".
DEFAULT_THRESHOLD = 3
# Consecutive mailbox_side_no_code failures tolerated before pausing a batch
# to avoid burning paid mailboxes during an inbox/delivery outage (0 disables).
DEFAULT_MAILBOX_NO_CODE_THRESHOLD = 5
# Sliding window for degraded mailbox_side_no_code delivery where sporadic
# successes reset the consecutive streak (measured 2026-12-06: 2/18 = 11% ran
# 11 minutes because two single wins reset a 5-consecutive counter from 4 -> 0).
DEFAULT_MAILBOX_NO_CODE_WINDOW_SIZE = 8
DEFAULT_MAILBOX_NO_CODE_WINDOW_THRESHOLD = 7

# network / auth_state -- see the module docstring for why this is exactly
# RETRYABLE_CLASSES and not a hand-maintained duplicate list.
ENVIRONMENT_FAILURE_CLASSES = frozenset(RETRYABLE_CLASSES)


class BatchCircuitBreaker:
    """Trip after ``threshold`` consecutive environment failures in one batch.

    In-memory and per-batch on purpose: a breaker that persisted across batches
    would park a batch because of something that happened yesterday. Workers
    share one instance, so ``record`` is lock-guarded.
    """

    def __init__(
        self,
        threshold: Any = DEFAULT_THRESHOLD,
        *,
        enabled: bool = True,
        mailbox_no_code_threshold: Any = DEFAULT_MAILBOX_NO_CODE_THRESHOLD,
        mailbox_no_code_window_size: Any = DEFAULT_MAILBOX_NO_CODE_WINDOW_SIZE,
        mailbox_no_code_window_threshold: Any = DEFAULT_MAILBOX_NO_CODE_WINDOW_THRESHOLD,
    ) -> None:
        try:
            parsed = int(threshold)
        except (TypeError, ValueError):
            # A junk value must not disable the breaker; fall back to the default.
            parsed = DEFAULT_THRESHOLD
        try:
            parsed_mailbox = int(mailbox_no_code_threshold)
        except (TypeError, ValueError):
            parsed_mailbox = DEFAULT_MAILBOX_NO_CODE_THRESHOLD
        try:
            parsed_window_size = int(mailbox_no_code_window_size)
        except (TypeError, ValueError):
            parsed_window_size = DEFAULT_MAILBOX_NO_CODE_WINDOW_SIZE
        try:
            parsed_window_threshold = int(mailbox_no_code_window_threshold)
        except (TypeError, ValueError):
            parsed_window_threshold = DEFAULT_MAILBOX_NO_CODE_WINDOW_THRESHOLD
        self.threshold = max(1, parsed)
        self.mailbox_no_code_threshold = max(0, parsed_mailbox)
        if self.mailbox_no_code_threshold <= 0 or parsed_window_size <= 0 or parsed_window_threshold <= 0:
            self.mailbox_no_code_window_size = 0
            self.mailbox_no_code_window_threshold = 0
        else:
            self.mailbox_no_code_window_size = parsed_window_size
            self.mailbox_no_code_window_threshold = min(parsed_window_threshold, parsed_window_size)
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self._consecutive = 0
        self._consecutive_mailbox_no_code = 0
        self._recent_mailbox_no_code: deque[bool] = deque(maxlen=self.mailbox_no_code_window_size or 1)
        self._tripped = False
        self._tripped_class = ""
        self._tripped_count = 0

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._tripped

    @property
    def consecutive(self) -> int:
        with self._lock:
            if self._tripped and self._tripped_count > 0:
                return self._tripped_count
            return self._consecutive

    @property
    def tripped_class(self) -> str:
        """Failure class that tripped the breaker ("" while it is closed)."""
        with self._lock:
            return self._tripped_class if self._tripped else ""

    def record_success(self) -> bool:
        """One account finished cleanly; the environment is fine. Never trips."""
        with self._lock:
            self._consecutive = 0
            self._consecutive_mailbox_no_code = 0
            if self.mailbox_no_code_window_size > 0:
                self._recent_mailbox_no_code.append(False)
            return self._tripped

    def record(self, failure_class: object, *, error: object = "") -> bool:
        """Record one terminal account outcome.

        Returns ``True`` when the breaker is open *after* this outcome, so the
        caller can report the transition exactly once. An already-open breaker
        stays open and keeps reporting ``True`` -- it never heals mid-batch.
        """
        cls = str(failure_class or "").strip().lower()
        err_text = str(error or "").strip().lower()
        with self._lock:
            if self._tripped:
                return True
            if not self.enabled:
                return False
            is_mailbox_no_code = self.mailbox_no_code_threshold > 0 and OTP_MAILBOX_SIDE_MARKER in err_text
            if self.mailbox_no_code_window_size > 0:
                self._recent_mailbox_no_code.append(is_mailbox_no_code)
            if is_mailbox_no_code:
                self._consecutive_mailbox_no_code += 1
                if self._consecutive_mailbox_no_code >= self.mailbox_no_code_threshold:
                    self._tripped = True
                    self._tripped_class = "mailbox_no_code"
                    self._tripped_count = self._consecutive_mailbox_no_code
                elif self.mailbox_no_code_window_threshold > 0:
                    window_hits = sum(self._recent_mailbox_no_code)
                    if window_hits >= self.mailbox_no_code_window_threshold:
                        self._tripped = True
                        self._tripped_class = "mailbox_no_code_window"
                        self._tripped_count = window_hits
            else:
                self._consecutive_mailbox_no_code = 0
            if cls in ENVIRONMENT_FAILURE_CLASSES:
                self._consecutive += 1
                if self._consecutive >= self.threshold:
                    self._tripped = True
                    self._tripped_class = cls
                    self._tripped_count = self._consecutive
            else:
                # A per-account verdict (account/mailbox/rate_limit/unknown)
                # proves the environment is still able to reach the target.
                self._consecutive = 0
            return self._tripped


__all__ = [
    "ENVIRONMENT_FAILURE_CLASSES",
    "DEFAULT_MAILBOX_NO_CODE_THRESHOLD",
    "DEFAULT_MAILBOX_NO_CODE_WINDOW_SIZE",
    "DEFAULT_MAILBOX_NO_CODE_WINDOW_THRESHOLD",
    "DEFAULT_THRESHOLD",
    "BatchCircuitBreaker",
]
