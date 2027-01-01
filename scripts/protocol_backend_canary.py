#!/usr/bin/env python3
"""Account-less A/B of the two protocol HTTP stacks on the OpenAI auth edge.

``transport/http_backend.py`` has shipped a second transport stack (``wreq``)
behind ``PROTOCOL_HTTP_CLIENT`` / ``protocol_http_backend_canary_percent`` since
2026-11-19. It was never exercised on live traffic: the canary percentage stayed
0 and the adapter could not even build a session (``default_headers`` is a
request option in wreq, not a client one -- fixed 2027-01-02). This script is
the measurement half: it asks the auth edge the two questions an operator
needs before raising the canary percentage.

1. Does each stack reach ``auth.openai.com`` / ``chatgpt.com`` through the same
   configured exit, and with the same HTTP status? (A 403 from both means the
   edge rejects the exit, not the stack.)
2. Does the per-account TLS extension order actually reach the wire on each
   stack? Measured against ``tls.peet.ws`` (JA3), when that host is reachable.

No account, no mailbox and no OTP is touched.

    python scripts/protocol_backend_canary.py                     # configured exit
    python scripts/protocol_backend_canary.py --proxy "$PROXY_URL"
    python scripts/protocol_backend_canary.py --json

Exit codes: ``0`` both stacks answered the edge, ``1`` a stack failed at the
transport level, ``2`` usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EDGE_TARGETS = (
    "https://auth.openai.com/robots.txt",
    "https://chatgpt.com/api/auth/csrf",
)
JA3_TARGET = "https://tls.peet.ws/api/all"
PROFILES = ("firefox144", "chrome146")


def _configured_proxy() -> str:
    from sms_tool.config import load_merged_config
    from sms_tool.proxy import registry as proxy_registry

    try:
        pool = list(proxy_registry.resolve_registration(load_merged_config()) or [])
    except (OSError, ValueError, TypeError):
        pool = []
    return str(pool[0]) if pool else ""


def _mask(proxy: str) -> str:
    from sms_tool.proxy.entry import redact_proxy_url

    return redact_proxy_url(proxy, empty_placeholder="DIRECT")


def _session(backend: str, proxy: str, profile: str, seed: str):
    """Build one session for ``backend`` with the per-account TLS order applied."""
    from sms_tool.transport import auth_headers, http_backend, tls_fingerprint

    auth_headers.set_auth_fingerprint(profile)
    auth_headers.set_fingerprint_device(seed)
    saved = {k: os.environ.get(k) for k in (http_backend.BACKEND_ENV, http_backend.CANARY_ENV)}
    os.environ[http_backend.BACKEND_ENV] = backend
    os.environ[http_backend.CANARY_ENV] = "0"
    try:
        session = http_backend.new_session(proxy=proxy)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    fingerprint = tls_fingerprint.apply_to_session(session)
    return session, fingerprint


def _probe(session, url: str, timeout: float) -> dict:
    started = time.perf_counter()
    try:
        response = session.get(url, timeout=(timeout, timeout))
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return {"status": int(getattr(response, "status_code", 0)), "ms": elapsed, "error": ""}
    except Exception as exc:  # noqa: BLE001 - a probe reports, it does not raise
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        return {"status": 0, "ms": elapsed, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}


def _ja3(session, timeout: float) -> str:
    started = time.perf_counter()
    try:
        response = session.get(JA3_TARGET, timeout=(timeout, timeout))
        if int(getattr(response, "status_code", 0)) != 200:
            return ""
        return str((response.json() or {}).get("tls", {}).get("ja3_hash") or "")
    except Exception:  # noqa: BLE001 - the JA3 host is optional evidence
        return ""


def run(proxy: str, *, seeds: tuple[str, ...], timeout: float) -> dict:
    rows: list[dict] = []
    for backend in ("curl_cffi", "wreq"):
        for profile in PROFILES:
            for seed in seeds:
                try:
                    session, fingerprint = _session(backend, proxy, profile, seed)
                except Exception as exc:  # noqa: BLE001 - a broken backend is the finding
                    rows.append(
                        {
                            "backend": backend,
                            "profile": profile,
                            "seed": seed,
                            "fingerprint": "",
                            "reason": "",
                            "targets": [],
                            "ja3": "",
                            "build_error": f"{type(exc).__name__}: {str(exc)[:160]}",
                        }
                    )
                    continue
                targets = [{"url": url, **_probe(session, url, timeout)} for url in EDGE_TARGETS]
                rows.append(
                    {
                        "backend": backend,
                        "profile": profile,
                        "seed": seed,
                        "fingerprint": fingerprint.extension_order,
                        "reason": fingerprint.reason,
                        "targets": targets,
                        "ja3": _ja3(session, timeout),
                        "build_error": "",
                    }
                )
                try:
                    session.close()
                except Exception:  # noqa: BLE001 - closing is best effort
                    pass
    return {"proxy": _mask(proxy), "seeds": list(seeds), "rows": rows}


def format_report(report: dict) -> str:
    lines = [f"proxy: {report['proxy']}", ""]
    header = f"{'backend':10s} {'profile':11s} {'seed':8s} {'ja3':18s} targets"
    lines.append(header)
    for row in report["rows"]:
        targets = " ".join(
            f"{item['url'].split('//')[1].split('/')[0]}={item['status'] or item['error'][:24]}"
            for item in row["targets"]
        )
        if row["build_error"]:
            lines.append(
                f"{row['backend']:10s} {row['profile']:11s} {row['seed']:8s} BUILD-FAILED {row['build_error']}"
            )
            continue
        lines.append(f"{row['backend']:10s} {row['profile']:11s} {row['seed']:8s} {(row['ja3'] or '-'):18s} {targets}")
    return "\n".join(lines)


def _failed(report: dict) -> bool:
    for row in report["rows"]:
        if row["build_error"]:
            return True
        if any(item["status"] == 0 for item in row["targets"]):
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Account-less curl_cffi vs wreq A/B on the OpenAI auth edge.")
    parser.add_argument("--proxy", default="", help="proxy URL (default: first configured registration entry)")
    parser.add_argument("--seeds", default="seed-a,seed-b", help="comma-separated device seeds")
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    proxy = args.proxy or _configured_proxy()
    seeds = tuple(item.strip() for item in args.seeds.split(",") if item.strip()) or ("seed-a",)
    report = run(proxy, seeds=seeds, timeout=args.timeout)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 1 if _failed(report) else 0


if __name__ == "__main__":
    raise SystemExit(main())
