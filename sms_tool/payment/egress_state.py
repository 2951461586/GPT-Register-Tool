"""One operator view of the payment lane's egress state files.

The payment lane keeps four state files, each with its own prune policy:

* ``paypal_proxy_state.json`` -- :class:`proxy.stage_health.StageProxyState`
  (per-stage success/fail rows, geo probes, checkout pairs; pruned on save
  after 7 stale days),
* ``upi_exit_health.json`` -- :mod:`.upi_exit_health` (per-exit risk blocks;
  windows expire),
* ``runtime/upi_lease/`` -- :mod:`.upi_exit_lease` (per-exit leases; mtime TTL),
* ``upi_identity.json`` -- :mod:`.upi_identity_store` (per-account identity;
  keyed by account, never by endpoint, so it is reported but never pruned here).

None of them was visible to ``scripts/proxy_census.py`` or to
``scripts/proxy_health_prune.py``: after a pool swap the payment side kept rows
for endpoints no operator could see. This module is the read/prune seam; the
files themselves stay separate on purpose (see ``kernel/state_file.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import upi_exit_health, upi_exit_lease, upi_identity_store
from ..proxy.stage_health import proxy_state_from_config


def _cfg(config: Any) -> Mapping[str, Any]:
    return config if isinstance(config, Mapping) else {}


def summary(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Credential-free row counts for every payment egress state store."""
    cfg = _cfg(config)
    ledger = upi_identity_store.read_ledger(cfg=cfg)
    accounts = ledger.get("accounts")
    return {
        "paypal_stage": proxy_state_from_config(cfg).snapshot(),
        "upi_exit_health": upi_exit_health.summary(cfg=cfg),
        "upi_lease": upi_exit_lease.summary(cfg),
        "upi_identity": {"accounts": len(accounts) if isinstance(accounts, Mapping) else 0},
    }


def prune(config: Mapping[str, Any] | None = None) -> dict[str, int]:
    """Run each store's own prune policy; returns rows removed per store.

    ``upi_identity`` has no entry: identity rows belong to accounts, not
    endpoints, so an endpoint prune must never touch them.
    """
    cfg = _cfg(config)
    removed = {"upi_exit_health": upi_exit_health.prune(cfg=cfg)}
    removed["paypal_stage"] = proxy_state_from_config(cfg).prune()
    return removed


__all__ = ["prune", "summary"]
