"""Shared CLI contract for the registration command modules.

``RegistrationCommandContext`` is the replaceable hook bundle the legacy CLI
passes around; it lives in its own leaf so the split stage modules
(``registration_{promotion,persist,at200}.py``) can import it without a cycle
back into ``commands/registration.py`` (2026-12-20 deep scan D3).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Free-text markers the WPF host matches against this process's stdout.
# They are a contract in the weakest possible form -- a bare substring, no
# version, no schema -- and the host silently stops reacting if one changes.
# Keep each value byte-identical to `BackendTextMarkers` in
# SmsWorkbench.Contracts; tests/workbench/test_backend_text_markers.py asserts that.
SAVED_SESSION_MARKER = "Saved session:"


@dataclass(frozen=True)
class RegistrationCommandContext:
    """Legacy CLI hooks required by registration command orchestration."""

    proxy_pool_values: Callable[[Any], list[str]]
    load_mailbox_pool: Callable[[Any], list[Any]]
    run_batch: Callable[..., Any]
    run_email: Callable[..., Any]
    build_session_file: Callable[[Any], dict[str, Any]]
    save_results: Callable[..., Any]
    check_registered_promotions: Callable[..., Any]
    import_registered_accounts: Callable[..., Any]
    registration_phone_pool: Callable[[Any], Any]
    upsert_account: Callable[..., Any]
    database_path: Callable[..., Path]
    runtime_file: Callable[[str], Path]
    runtime_config: Mapping[str, Any]
