"""Shared persistence for the runtime proxy state files.

Four runtime files hold proxy health / geo state, and three of them each carried
its own atomic-write plus locking:

* ``paypal_proxy_state.json`` — :mod:`sms_tool.proxy.stage_health`
* ``registration_proxy_health.json`` and ``remail_proxy_health.json`` —
  :mod:`sms_tool.proxy.health`
* ``phone_proxy_probe_cache.json`` — :mod:`sms_tool.phone.phone_proxy`

The files stay separate on purpose: the registration/remail trackers key on
disjoint proxy sets (the remail lane runs a local tunnel), and the phone cache
keys on the full sticky-session identity while ``StageProxyState`` keys on the
gateway.  What they had in common was the plumbing, which lives here now —
including the cross-process write lock the phone cache was missing, so two
workers writing the same file can no longer lose each other's update.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def read_state_file(path: Path) -> dict[str, Any]:
    """Return the parsed JSON object, or ``{}`` when it is absent or corrupt."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state_file(
    path: Path,
    data: Mapping[str, Any],
    *,
    ensure_ascii: bool = True,
    indent: int | None = None,
    sort_keys: bool = False,
    compact: bool = False,
    locked: bool = True,
) -> None:
    """Replace ``path`` with ``data`` atomically.

    The temp file is unique per process and call, so a concurrent writer can
    never observe or leave a half-written state file. ``locked`` takes the
    cross-process write lock; pass ``False`` only when the caller already holds
    it for the whole read-modify-write (``ProxyHealthTracker.record``).
    """
    payload = json.dumps(
        data,
        ensure_ascii=ensure_ascii,
        indent=indent,
        sort_keys=sort_keys,
        separators=(",", ":") if compact else None,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(payload, encoding="utf-8")
        if locked:
            # Function-local: a module-scope ``proxy -> kernel`` import would raise
            # the frozen pair count in ``scripts/import_layer_ratchet.py``.
            from ..kernel.cross_process_gate import cross_process_write_lock

            with cross_process_write_lock(path.with_name(f"{path.name}.lock")):
                os.replace(temp, path)
        else:
            os.replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
