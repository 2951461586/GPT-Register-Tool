"""Mailbox provider strategy registry.

Replaces the if-elif chains in ``fetch_mailbox_messages`` and
``poll_email_otp`` with a dispatch table (provider -> handler).

The composition point binds each provider's matcher, fetcher, poller and
credential capability into one adapter. Provider modules own wire behaviour;
this module owns only the immutable routing Interface.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol, TypeVar

# ── Type aliases ────────────────────────────────────────────────────────────────

MailboxT = TypeVar("MailboxT")
# ``...`` rather than ``[MailboxT]``: every registered fetcher/poller takes the
# mailbox plus provider-specific keyword arguments (``limit``, ``proxy``,
# ``subject_keyword``, ``email_cfg``, ...). A single-parameter alias described a
# contract no implementation actually has, so every registration site was a type
# error. The mailbox type stays a documented convention (``MailboxT``), not a
# positional constraint the checker cannot enforce across **kwargs anyway.
MessageFetcher = Callable[..., list[Any]]
OtpPoller = Callable[..., Optional[str]]


class MailboxProviderAdapter(Protocol):
    name: str

    def matches(self, mailbox: Any, config: Mapping[str, Any]) -> bool: ...

    def fetch_messages(self, mailbox: Any, **kwargs: Any) -> list[Any]: ...

    def poll_otp(self, mailbox: Any, **kwargs: Any) -> Optional[str]: ...

    @property
    def capabilities(self) -> frozenset[str]: ...

    def has_credentials(self, mailbox: Any, config: Mapping[str, Any]) -> bool: ...


class MailboxProviderResolutionError(RuntimeError):
    pass


@dataclass(frozen=True)
class FunctionMailboxProviderAdapter:
    name: str
    matcher: Callable[[Any, Mapping[str, Any]], bool]
    message_fetcher: MessageFetcher | None = None
    otp_poller: OtpPoller | None = None
    credential_checker: Callable[[Any, Mapping[str, Any]], bool] | None = None
    # True for a catch-all adapter (Graph). A fallback only wins when no
    # specific adapter matched, so it never has to enumerate the providers it
    # should not steal from - see _graph_matcher.
    fallback: bool = False

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset(
            item
            for item, value in (
                ("fetch", self.message_fetcher),
                ("poll", self.otp_poller),
                ("credentials", self.credential_checker),
            )
            if value is not None
        )

    def matches(self, mailbox: Any, config: Mapping[str, Any]) -> bool:
        return bool(self.matcher(mailbox, config))

    def fetch_messages(self, mailbox: Any, **kwargs: Any) -> list[Any]:
        if self.message_fetcher is None:
            raise NotImplementedError(f"{self.name} does not support message fetch")
        return self.message_fetcher(mailbox, **kwargs)

    def poll_otp(self, mailbox: Any, **kwargs: Any) -> Optional[str]:
        if self.otp_poller is None:
            raise NotImplementedError(f"{self.name} does not support OTP polling")
        return self.otp_poller(mailbox, **kwargs)

    def has_credentials(self, mailbox: Any, config: Mapping[str, Any]) -> bool:
        return bool(self.credential_checker and self.credential_checker(mailbox, config))


class MailboxProviderRegistry:
    def __init__(self) -> None:
        # Concrete adapters, not the ``MailboxProviderAdapter`` Protocol: only
        # ``FunctionMailboxProviderAdapter`` is ever registered, and the
        # registry reads its ``message_fetcher`` / ``otp_poller`` /
        # ``credential_checker`` / ``fallback`` fields directly. Typing the
        # list as the Protocol hid those fields from the checker.
        self._adapters: list[FunctionMailboxProviderAdapter] = []
        self._frozen = False

    def register(self, adapter: FunctionMailboxProviderAdapter) -> None:
        if self._frozen:
            raise RuntimeError("mailbox provider registry is immutable")
        self._adapters = [item for item in self._adapters if item.name != adapter.name]
        self._adapters.append(adapter)

    def freeze(self) -> "MailboxProviderRegistry":
        self._frozen = True
        return self

    def clone(self) -> "MailboxProviderRegistry":
        registry = MailboxProviderRegistry()
        registry._adapters = list(self._adapters)
        return registry

    def register_fetcher(
        self, name: str, matcher: Callable[..., bool], fetcher: MessageFetcher, *, fallback: bool = False
    ) -> None:
        existing = self._find(name)
        self.register(
            FunctionMailboxProviderAdapter(
                name,
                matcher,
                fetcher,
                existing.otp_poller if existing else None,
                existing.credential_checker if existing else None,
                fallback,
            )
        )

    def register_poller(
        self, name: str, matcher: Callable[..., bool], poller: OtpPoller, *, fallback: bool = False
    ) -> None:
        existing = self._find(name)
        self.register(
            FunctionMailboxProviderAdapter(
                name,
                matcher,
                existing.message_fetcher if existing else None,
                poller,
                existing.credential_checker if existing else None,
                fallback,
            )
        )

    def register_credentials(
        self,
        name: str,
        matcher: Callable[..., bool],
        checker: Callable[[Any, Mapping[str, Any]], bool],
        *,
        fallback: bool = False,
    ) -> None:
        existing = self._find(name)
        self.register(
            FunctionMailboxProviderAdapter(
                name,
                matcher,
                existing.message_fetcher if existing else None,
                existing.otp_poller if existing else None,
                checker,
                fallback,
            )
        )

    def resolve_fetcher(self, mailbox: Any, config: Mapping[str, Any]) -> FunctionMailboxProviderAdapter | None:
        return self._resolve(mailbox, config, require="fetch")

    def resolve_poller(self, mailbox: Any, config: Mapping[str, Any]) -> FunctionMailboxProviderAdapter | None:
        return self._resolve(mailbox, config, require="poll")

    def has_credentials(self, mailbox: Any, config: Mapping[str, Any]) -> bool:
        adapter = self._resolve(mailbox, config, require="credentials")
        return bool(adapter and adapter.has_credentials(mailbox, config))

    def names(self) -> tuple[str, ...]:
        return tuple(adapter.name for adapter in self._adapters)

    def _find(self, name: str) -> FunctionMailboxProviderAdapter | None:
        return next((item for item in self._adapters if item.name == name), None)

    def _resolve(
        self, mailbox: Any, config: Mapping[str, Any], *, require: str
    ) -> FunctionMailboxProviderAdapter | None:
        """First specific adapter that matches; otherwise the first fallback.

        Two passes rather than one: a catch-all must not win just because it
        happens to be registered first, and it must not need to know which
        providers exist in order to lose to them.
        """
        matched_fallback: FunctionMailboxProviderAdapter | None = None
        for adapter in self._adapters:
            supported = {
                "fetch": adapter.message_fetcher,
                "poll": adapter.otp_poller,
                "credentials": adapter.credential_checker,
            }.get(require) is not None
            if not supported:
                continue
            try:
                matched = adapter.matches(mailbox, config)
            except Exception as exc:
                raise MailboxProviderResolutionError(
                    f"mailbox provider matcher failed: {adapter.name}: {type(exc).__name__}"
                ) from exc
            if not matched:
                continue
            if not adapter.fallback:
                return adapter
            if matched_fallback is None:
                matched_fallback = adapter
        return matched_fallback


# ── Strategy lists ─────────────────────────────────────────────────────────────

# Each entry is a tuple: (name, matcher, fetcher)
# matcher: (mailbox, cfg) -> bool  — does this strategy handle the mailbox?
# fetcher: (mailbox, **kwargs) -> list[str]
DEFAULT_MAILBOX_PROVIDERS = MailboxProviderRegistry()

# Each entry is a tuple: (name, matcher, poller)
# poller: (mailbox, **kwargs) -> Optional[str]


# ── Registration helpers ──────────────────────────────────────────────────────


def register_message_fetcher(
    name: str,
    matcher: Callable[..., bool],
    fetcher: MessageFetcher,
    *,
    fallback: bool = False,
) -> None:
    """Register a provider-specific message fetcher.

    ``fallback=True`` marks a catch-all that only wins when nothing more
    specific matched. Adding a provider should never require editing an
    existing adapter.
    """
    DEFAULT_MAILBOX_PROVIDERS.register_fetcher(name, matcher, fetcher, fallback=fallback)


def register_otp_poller(
    name: str,
    matcher: Callable[..., bool],
    poller: OtpPoller,
    *,
    fallback: bool = False,
) -> None:
    """Register a provider-specific OTP poller."""
    DEFAULT_MAILBOX_PROVIDERS.register_poller(name, matcher, poller, fallback=fallback)


# ── Dispatch ──────────────────────────────────────────────────────────────────


def resolve_message_fetcher(
    mailbox: Any,
    cfg: Mapping[str, Any],
    registry: MailboxProviderRegistry | None = None,
) -> Optional[MessageFetcher]:
    """Return the first registered fetcher that matches *mailbox*, or None."""
    adapter = (registry or DEFAULT_MAILBOX_PROVIDERS).resolve_fetcher(mailbox, cfg)
    return adapter.fetch_messages if adapter else None


def resolve_otp_poller(
    mailbox: Any,
    cfg: Mapping[str, Any],
    registry: MailboxProviderRegistry | None = None,
) -> Optional[OtpPoller]:
    """Return the first registered OTP poller that matches *mailbox*, or None."""
    adapter = (registry or DEFAULT_MAILBOX_PROVIDERS).resolve_poller(mailbox, cfg)
    return adapter.poll_otp if adapter else None


# ── Built-in default: Microsoft Graph API ──────────────────────────────────────


def _graph_matcher(mailbox: Any, cfg: dict) -> bool:
    """Catch-all — matches every mailbox.

    It used to carry an explicit exclusion set of every other provider name, so
    adding a provider meant remembering to edit this list. Forgetting was
    silent: Graph simply claimed the mailbox and the new provider never ran.
    Ordering is now expressed by registering Graph with ``fallback=True``, which
    :meth:`MailboxProviderRegistry._resolve` honours without a name list.
    """
    return True


def _graph_fetch_messages(
    mailbox: Any,
    *,
    limit: int = 25,
    proxy: str | None = None,
    include_body: bool = False,
    email_cfg: dict | None = None,
    fetch_mailbox_messages_local: Callable | None = None,
    **kwargs: Any,
) -> list:
    """Default Microsoft Graph API fetcher (delegates to existing local impl)."""
    if fetch_mailbox_messages_local is None:
        from .router import fetch_mailbox_messages_local
    return fetch_mailbox_messages_local(mailbox, limit=limit, proxy=proxy)


def _graph_poll_otp(
    mailbox: Any,
    *,
    subject_keyword: str = "",
    timeout: int = 300,
    issued_after_unix: int = 0,
    proxy: str | None = None,
    excluded_otps: Any = None,
    **kwargs: Any,
) -> Optional[str]:
    """Graph API fallback OTP poller using settle-stability detection."""
    # Import here to avoid a hard dependency at strategy-module load time.
    from .router import (
        latest_email_otp_candidate,
        candidate_is_newer,
        otp_poll_interval,
        email_otp_settle_seconds,
    )
    from .poll import _poll_otp_with_settle
    from .router import MailboxTokenExpiredError
    from ..providers.mailbox_graph import MailboxAuthInvalidError

    keyword = (subject_keyword or "").lower()

    def _fetch_candidate():
        return latest_email_otp_candidate(
            mailbox,
            keyword=keyword,
            issued_after_unix=issued_after_unix,
            proxy=proxy,
        )

    return _poll_otp_with_settle(
        _fetch_candidate,
        timeout=timeout,
        interval=otp_poll_interval(),
        settle_seconds=email_otp_settle_seconds(),
        excluded_otps=excluded_otps,
        log_prefix="graph poll",
        is_newer=candidate_is_newer,
        reraise=(MailboxTokenExpiredError, MailboxAuthInvalidError),
        progressive=True,
    )


def _icloud_poll_otp(
    mailbox: Any,
    *,
    subject_keyword: str = "",
    timeout: int = 300,
    issued_after_unix: int = 0,
    proxy: str | None = None,
    excluded_otps: Any = None,
    **kwargs: Any,
) -> Optional[str]:
    """Poll iCloud through its own fetcher, never through Graph fallback."""
    from .router import (
        latest_email_otp_candidate,
        candidate_is_newer,
        otp_poll_interval,
        email_otp_settle_seconds,
    )
    from .poll import _poll_otp_with_settle
    from .router import MailboxTokenExpiredError
    from ..providers.mailbox_graph import MailboxAuthInvalidError

    keyword = (subject_keyword or "").lower()

    def _fetch_candidate():
        return latest_email_otp_candidate(
            mailbox,
            keyword=keyword,
            issued_after_unix=issued_after_unix,
            proxy=proxy,
        )

    return _poll_otp_with_settle(
        _fetch_candidate,
        timeout=timeout,
        interval=otp_poll_interval(),
        settle_seconds=email_otp_settle_seconds(),
        excluded_otps=excluded_otps,
        log_prefix="icloud poll",
        is_newer=candidate_is_newer,
        reraise=(MailboxTokenExpiredError, MailboxAuthInvalidError),
        progressive=True,
    )


# Register Graph API as the catch-all. `fallback=True` - not registration order
# and not an exclusion list - is what makes it lose to every named provider.
register_message_fetcher("graph_api", _graph_matcher, _graph_fetch_messages, fallback=True)
register_otp_poller("graph_api", _graph_matcher, _graph_poll_otp, fallback=True)
DEFAULT_MAILBOX_PROVIDERS.register_credentials(
    "graph_api",
    _graph_matcher,
    lambda mailbox, _config: bool(getattr(mailbox, "refresh_token", "")),
    fallback=True,
)
