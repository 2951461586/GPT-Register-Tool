"""Process-shared stage-proxy health, pair scoring, and geo-probe cache.

Extracted from ``sms_tool/paypal/proxy.py`` so neutral payment route planning
(``sms_tool/payment/routing.py``) can read and rank stage-proxy health without
reaching into the PayPal-specific adapter package. ``sms_tool/paypal/proxy.py``
re-exports every symbol here (including the shared ``_PAYPAL_PROXY_STATE_CACHE``
dictionary) so existing callers and test fixtures stay 100% compatible.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..kernel.native_loader import load_native_module
from ..kernel.state_file import write_state_file
from .entry import (
    normalize_proxy_url,
    redact_proxy_url as _canon_redact_proxy_url,
    strip_session_id,
)

_NATIVE_STAGE_PROXY_KEY = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.stage_proxy_key", "RUST_ANYTHING_UNIT_STAGE_PROXY_KEY"
)
_NATIVE_PROXY_KEY = getattr(_NATIVE_STAGE_PROXY_KEY, "proxy_key", None) if _NATIVE_STAGE_PROXY_KEY is not None else None

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


@dataclass
class ProxyProbeResult:
    ok: bool
    stage: str
    expected_country: str = ""
    ip: str = ""
    country_code: str = ""
    country: str = ""
    region: str = ""
    error: str = ""
    scheme: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def proxy_key(proxy: str) -> str:
    if _NATIVE_PROXY_KEY is not None and (proxy is None or isinstance(proxy, str)):
        return _NATIVE_PROXY_KEY(proxy)
    value = strip_session_id(proxy)
    if not value:
        return "direct"
    return hashlib.sha256(value.encode("utf-8", errors="ignore")).hexdigest()[:24]


#: Stage/probe rows untouched for longer than this are dropped on the next write.
#: The failure cooldown is minutes, so a week-old row carries no decision — but
#: without a prune ``paypal_proxy_state.json`` only ever grows (101 probe rows /
#: 92 KB on 2026-12-30, never trimmed). Mirrors ``proxy/health.py``'s 7-day TTL.
_STALE_ROW_TTL_SECONDS = 7 * 86_400


def _prune_stale_entries(data: dict[str, Any], *, now: int | None = None) -> int:
    """Drop stage rows and cached probes untouched for ``_STALE_ROW_TTL_SECONDS``."""
    cutoff = (int(time.time()) if now is None else int(now)) - _STALE_ROW_TTL_SECONDS
    removed = 0
    probes = data.get("probes")
    if isinstance(probes, dict):
        stale = [
            key
            for key, row in probes.items()
            if not isinstance(row, Mapping) or int(row.get("checked_at") or 0) <= cutoff
        ]
        for key in stale:
            probes.pop(key, None)
            removed += 1
    stages = data.get("stages")
    if isinstance(stages, dict):
        for group in stages.values():
            if not isinstance(group, dict):
                continue
            stale = [
                key
                for key, row in group.items()
                if not isinstance(row, Mapping)
                or max(
                    int(row.get("last_success") or 0),
                    int(row.get("last_fail") or 0),
                    int(row.get("zero_checked_at") or 0),
                )
                <= cutoff
            ]
            for key in stale:
                group.pop(key, None)
                removed += 1
    return removed


class StageProxyState:
    def __init__(
        self,
        path: str | Path,
        *,
        enabled: bool = True,
        fail_skip_after: int = 2,
        fail_cooldown_seconds: int = 180,
        zero_cache_ttl_seconds: int = 1800,
        probe_cache_ttl_seconds: int = 600,
    ):
        self.path = Path(path)
        self.enabled = bool(enabled)
        self.fail_skip_after = max(1, int(fail_skip_after or 1))
        self.fail_cooldown_seconds = max(0, int(fail_cooldown_seconds or 0))
        self.zero_cache_ttl_seconds = max(0, int(zero_cache_ttl_seconds or 0))
        self.probe_cache_ttl_seconds = max(0, int(probe_cache_ttl_seconds or 0))
        self._lock = threading.RLock()
        self._data: dict[str, Any] | None = None
        self._raw_json: str | None = None

    def _load(self) -> dict[str, Any]:
        with self._lock:
            if self._data is not None:
                return self._data
            data: dict[str, Any] = {}
            raw_text = "{}"
            if self.path.is_file():
                try:
                    candidate_raw = self.path.read_text(encoding="utf-8")
                    loaded = json.loads(candidate_raw)
                    if isinstance(loaded, dict):
                        data = loaded
                        raw_text = candidate_raw
                except (OSError, ValueError, TypeError):
                    data = {}
                    raw_text = "{}"
            data.setdefault("stages", {})
            data.setdefault("pairs", {})
            data.setdefault("probes", {})
            self._data = data
            self._raw_json = raw_text
            return data

    def _save(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            data = self._load()
            _prune_stale_entries(data)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(data, ensure_ascii=True, indent=2, sort_keys=True)
            write_state_file(self.path, data, ensure_ascii=True, indent=2, sort_keys=True)
            self._raw_json = serialized

    def snapshot(self) -> dict[str, int]:
        """Credential-free row counts for the operator census (never the rows)."""
        data = self._load()
        stages = data.get("stages") or {}
        return {
            "stage_rows": sum(len(group) for group in stages.values() if isinstance(group, Mapping)),
            "pair_rows": len(data.get("pairs") or {}),
            "probe_rows": len(data.get("probes") or {}),
        }

    def prune(self) -> int:
        """Apply the 7-day stale-row prune now; returns rows removed."""
        if not self.enabled:
            return 0
        with self._lock:
            before = self.snapshot()
            data = self._load()
            _prune_stale_entries(data)
            self._save()
            after = self.snapshot()
        return sum(before[key] - after[key] for key in before)

    def _record(self, stage: str, proxy: str) -> dict[str, Any]:
        self._raw_json = None
        stages = self._load().setdefault("stages", {})
        group = stages.setdefault(str(stage or "unknown"), {})
        return group.setdefault(proxy_key(proxy), {"success": 0, "fail": 0})

    def record_result(self, stage: str, proxy: str, success: bool, reason: str = "", country: str = "") -> None:
        if not self.enabled or not proxy:
            return
        with self._lock:
            record = self._record(stage, proxy)
            now = int(time.time())
            record["country"] = str(country or "").upper()
            record["label"] = _canon_redact_proxy_url(proxy, empty_placeholder="DIRECT")
            if success:
                record["success"] = int(record.get("success") or 0) + 1
                record["fail"] = 0
                record["last_success"] = now
                record["last_reason"] = "success"
            else:
                record["fail"] = int(record.get("fail") or 0) + 1
                record["last_fail"] = now
                record["last_reason"] = str(reason or "failed")[:200]
            self._save()

    def cooling_remaining(self, proxy: str) -> int:
        """Seconds until this exit leaves the stage fail-cooldown (0 = usable)."""
        if not self.enabled or not proxy or self.fail_cooldown_seconds <= 0:
            return 0
        key = proxy_key(proxy)
        now = int(time.time())
        remaining = 0
        stages = self._load().get("stages") or {}
        if not isinstance(stages, Mapping):
            return 0
        for group in stages.values():
            if not isinstance(group, Mapping):
                continue
            record = group.get(key)
            if not isinstance(record, Mapping):
                continue
            last_fail = int(record.get("last_fail") or 0)
            if last_fail and int(record.get("fail") or 0) >= self.fail_skip_after:
                remaining = max(remaining, self.fail_cooldown_seconds - (now - last_fail))
        return max(0, remaining)

    def record_zero_result(self, proxy: str, country: str, amount: int | None) -> None:
        if not self.enabled or not proxy or amount is None:
            return
        with self._lock:
            record = self._record("checkout", proxy)
            record["zero_ok"] = int(amount) == 0
            record["zero_amount"] = int(amount)
            record["zero_country"] = str(country or "").upper()
            record["zero_checked_at"] = int(time.time())
            self._save()

    def zero_status(self, proxy: str, country: str) -> tuple[str, int | None]:
        if not self.enabled or not proxy:
            return "", None
        record = self._load().get("stages", {}).get("checkout", {}).get(proxy_key(proxy), {})
        checked_at = int(record.get("zero_checked_at") or 0)
        if not checked_at:
            return "", None
        if self.zero_cache_ttl_seconds and int(time.time()) - checked_at > self.zero_cache_ttl_seconds:
            return "", None
        if str(record.get("zero_country") or "").upper() != str(country or "").upper():
            return "", None
        return ("ok" if record.get("zero_ok") is True else "bad"), record.get("zero_amount")

    def record_probe(self, proxy: str, result: ProxyProbeResult) -> None:
        """Persist a geo-probe outcome so later selections can skip the network."""
        if not self.enabled or not proxy or not isinstance(result, ProxyProbeResult):
            return
        with self._lock:
            probes = self._load().setdefault("probes", {})
            probes[proxy_key(proxy)] = {
                "ok": bool(result.ok),
                "ip": str(result.ip or ""),
                "country_code": str(result.country_code or "").upper(),
                "country": str(result.country or ""),
                "region": str(result.region or ""),
                "expected_country": str(result.expected_country or "").upper(),
                "error": str(result.error or "")[:200],
                "checked_at": int(time.time()),
            }
            self._save()

    def cached_probe(self, proxy: str, expected_country: str = "", stage: str = "proxy") -> ProxyProbeResult | None:
        """Return a still-fresh cached geo probe for ``proxy``, or ``None``."""
        if not self.enabled or not proxy or self.probe_cache_ttl_seconds <= 0:
            return None
        record = self._load().get("probes", {}).get(proxy_key(proxy))
        if not isinstance(record, dict):
            return None
        checked_at = int(record.get("checked_at") or 0)
        if not checked_at or int(time.time()) - checked_at > self.probe_cache_ttl_seconds:
            return None
        expected = str(expected_country or "").strip().upper()
        cached_country = str(record.get("country_code") or "").upper()
        if record.get("ok") and expected and cached_country and cached_country != expected:
            return None
        if not record.get("ok") and expected and cached_country and cached_country == expected:
            return None
        return ProxyProbeResult(
            ok=bool(record.get("ok")),
            stage=stage,
            expected_country=expected or str(record.get("expected_country") or ""),
            ip=str(record.get("ip") or ""),
            country_code=cached_country,
            country=str(record.get("country") or ""),
            region=str(record.get("region") or ""),
            error=str(record.get("error") or ("cached" if record.get("ok") else "cached_probe_failed")),
        )

    def record_pair_result(
        self,
        checkout_proxy: str,
        provider_proxy: str,
        approve_proxy: str,
        success: bool,
        reason: str = "",
    ) -> None:
        if not self.enabled or not checkout_proxy or not provider_proxy:
            return
        key = f"{proxy_key(checkout_proxy)}:{proxy_key(provider_proxy)}"
        with self._lock:
            record = (
                self._load()
                .setdefault("pairs", {})
                .setdefault(
                    key,
                    {
                        "checkout": proxy_key(checkout_proxy),
                        "provider": proxy_key(provider_proxy),
                    },
                )
            )
            now = int(time.time())
            if success:
                record["success"] = int(record.get("success") or 0) + 1
                record["fail"] = 0
                record["last_success"] = now
                record["approve"] = proxy_key(approve_proxy)
                record["last_reason"] = "success"
            else:
                record["fail"] = int(record.get("fail") or 0) + 1
                record["last_fail"] = now
                record["last_reason"] = str(reason or "failed")[:200]
            self._save()

    def pair_score(self, checkout_proxy: str, provider_proxy: str) -> tuple[int, int, int]:
        key = f"{proxy_key(checkout_proxy)}:{proxy_key(provider_proxy)}"
        record = self._load().get("pairs", {}).get(key, {})
        return (
            int(record.get("success") or 0),
            int(record.get("last_success") or 0),
            -int(record.get("fail") or 0),
        )

    def rank(self, stage: str, proxies: Iterable[str], *, country: str = "", checkout_proxy: str = "") -> list[str]:
        raw_items = [str(item or "") for item in proxies]
        if not self.enabled:
            return list(dict.fromkeys(normalize_proxy_url(item) for item in raw_items if item.strip()))
        if not any(item.strip() for item in raw_items):
            return []
        now = int(time.time())
        if type(self)._load is StageProxyState._load and "_load" not in self.__dict__:
            with self._lock:
                self._load()
                raw_json = (
                    self._raw_json
                    if self._raw_json is not None
                    else json.dumps(self._data or {}, ensure_ascii=True, separators=(",", ":"))
                )
            return rank_stage_proxies_json(
                raw_json,
                str(stage or ""),
                raw_items,
                str(country or ""),
                str(checkout_proxy or ""),
                now,
                self.fail_skip_after,
                self.fail_cooldown_seconds,
                self.zero_cache_ttl_seconds,
            )
        return _rank_stage_proxies_from_data(
            self._load(),
            str(stage or ""),
            raw_items,
            country=str(country or ""),
            checkout_proxy=str(checkout_proxy or ""),
            now=now,
            fail_skip_after=self.fail_skip_after,
            fail_cooldown_seconds=self.fail_cooldown_seconds,
            zero_cache_ttl_seconds=self.zero_cache_ttl_seconds,
        )


def _zero_status_from_record(record: Mapping[str, Any], country: str, now: int, ttl_seconds: int) -> str:
    checked_at = int(record.get("zero_checked_at") or 0)
    if not checked_at:
        return ""
    if ttl_seconds > 0 and now - checked_at > ttl_seconds:
        return ""
    if str(record.get("zero_country") or "").upper() != str(country or "").upper():
        return ""
    return "ok" if record.get("zero_ok") is True else "bad"


def _rank_stage_proxies_from_data(
    data: Mapping[str, Any],
    stage: str,
    proxies: Iterable[str],
    *,
    country: str = "",
    checkout_proxy: str = "",
    now: int = 0,
    fail_skip_after: int = 2,
    fail_cooldown_seconds: int = 180,
    zero_cache_ttl_seconds: int = 1800,
) -> list[str]:
    unique = list(dict.fromkeys(normalize_proxy_url(item) for item in proxies if str(item or "").strip()))
    if not unique:
        return []
    raw_stages = data.get("stages")
    stages = raw_stages if isinstance(raw_stages, Mapping) else {}
    raw_records = stages.get(stage)
    records = raw_records if isinstance(raw_records, Mapping) else {}
    raw_checkout = stages.get("checkout")
    checkout_records = raw_checkout if isinstance(raw_checkout, Mapping) else {}
    raw_pairs = data.get("pairs")
    pairs = raw_pairs if isinstance(raw_pairs, Mapping) else {}
    skip_after = max(1, int(fail_skip_after or 1))
    cooldown_sec = max(0, int(fail_cooldown_seconds or 0))
    zero_ttl = max(0, int(zero_cache_ttl_seconds or 0))
    checkout_key = proxy_key(checkout_proxy) if stage == "provider" and checkout_proxy else ""

    kept: list[str] = []
    keys: dict[str, str] = {}
    zero_by_proxy: dict[str, str] = {}
    for proxy in unique:
        pkey = proxy_key(proxy)
        keys[proxy] = pkey
        raw_rec = records.get(pkey)
        record = raw_rec if isinstance(raw_rec, Mapping) else {}
        fail = int(record.get("fail") or 0)
        last_fail = int(record.get("last_fail") or 0)
        in_cooldown = cooldown_sec <= 0 or now - last_fail <= cooldown_sec
        if fail >= skip_after and last_fail and in_cooldown:
            continue
        if stage == "checkout":
            raw_chk = checkout_records.get(pkey)
            chk_rec = raw_chk if isinstance(raw_chk, Mapping) else {}
            z_status = _zero_status_from_record(chk_rec, country, now, zero_ttl)
            zero_by_proxy[proxy] = z_status
            if z_status == "bad":
                continue
        kept.append(proxy)

    def score(proxy: str) -> tuple[int, int, int, int, int, int]:
        pkey = keys[proxy]
        raw_rec = records.get(pkey)
        record = raw_rec if isinstance(raw_rec, Mapping) else {}
        z_status = zero_by_proxy.get(proxy, "") if stage == "checkout" else ""
        if checkout_key:
            raw_pair = pairs.get(f"{checkout_key}:{pkey}")
            pair_rec = raw_pair if isinstance(raw_pair, Mapping) else {}
            pair_s = int(pair_rec.get("success") or 0)
            pair_last = int(pair_rec.get("last_success") or 0)
        else:
            pair_s = 0
            pair_last = 0
        return (
            pair_s,
            pair_last,
            1 if z_status == "ok" else 0,
            int(record.get("success") or 0),
            int(record.get("last_success") or 0),
            -int(record.get("fail") or 0),
        )

    return sorted(kept, key=score, reverse=True)


def rank_stage_proxies_json(
    state_json: str,
    stage: str,
    proxies: list[str],
    country: str = "",
    checkout_proxy: str = "",
    now: int = 0,
    fail_skip_after: int = 2,
    fail_cooldown_seconds: int = 180,
    zero_cache_ttl_seconds: int = 1800,
) -> list[str]:
    """Batch-rank stage proxies directly from serialized ``paypal_proxy_state.json``."""
    try:
        parsed = json.loads(state_json)
        data: Mapping[str, Any] = parsed if isinstance(parsed, Mapping) else {}
    except (ValueError, TypeError):
        data = {}
    return _rank_stage_proxies_from_data(
        data,
        stage,
        proxies,
        country=country,
        checkout_proxy=checkout_proxy,
        now=int(now or 0),
        fail_skip_after=int(fail_skip_after or 1),
        fail_cooldown_seconds=int(fail_cooldown_seconds or 0),
        zero_cache_ttl_seconds=int(zero_cache_ttl_seconds or 0),
    )


PayPalProxyState = StageProxyState

_PAYPAL_PROXY_STATE_CACHE: dict[tuple[Any, ...], StageProxyState] = {}
_CACHE_LOCK = threading.Lock()


def _proxy_health_cfg(paypal_cfg: dict) -> dict:
    _raw_value: object = paypal_cfg.get("proxy_health")
    value: dict = _raw_value if isinstance(_raw_value, dict) else {}
    return value or {}


def stage_proxy_state(paypal_cfg: dict, *, project_root: Path | None = None) -> StageProxyState:
    health = _proxy_health_cfg(paypal_cfg)
    state_file = str(health.get("state_file") or "runtime/paypal_proxy_state.json").strip()
    state_path = Path(state_file).expanduser()
    if not state_path.is_absolute():
        state_path = Path(project_root or PROJECT_ROOT) / state_path
    key = (
        str(state_path),
        bool(health.get("enabled", True)),
        int(health.get("fail_skip_after", 2) or 2),
        int(health.get("fail_cooldown_seconds", 180) or 0),
        int(health.get("zero_cache_ttl_seconds", 1800) or 0),
        int(health.get("probe_cache_ttl_seconds", 600) or 0),
    )
    with _CACHE_LOCK:
        state = _PAYPAL_PROXY_STATE_CACHE.get(key)
        if state is None:
            state = StageProxyState(
                state_path,
                enabled=key[1],
                fail_skip_after=key[2],
                fail_cooldown_seconds=key[3],
                zero_cache_ttl_seconds=key[4],
                probe_cache_ttl_seconds=key[5],
            )
            _PAYPAL_PROXY_STATE_CACHE[key] = state
    return state


def proxy_state_from_config(cfg: Any, *, project_root: Path | None = None) -> StageProxyState:
    """Return the process-shared proxy-health state for a full config mapping."""
    paypal_cfg = cfg.get("paypal") if isinstance(cfg, dict) else None
    if not isinstance(paypal_cfg, dict):
        try:
            paypal_cfg = dict(cfg.get("paypal") or {}) if hasattr(cfg, "get") else {}
        except (TypeError, ValueError, AttributeError):
            paypal_cfg = {}
    return stage_proxy_state(paypal_cfg if isinstance(paypal_cfg, dict) else {}, project_root=project_root)
