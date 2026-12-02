import random
import secrets
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from .config import CFG
from .kernel.humanize import humanize_config

_tls = threading.local()


# ==========================================
# Durable writes
# ==========================================
def atomic_write_text(path, text: str) -> None:
    """Write ``text`` to ``path`` via temp-file + replace.

    Account/session JSON is the record of truth for the desktop grid; a crash
    mid-write with plain ``write_text`` truncates the record. Callers that
    already persist atomically (snapshots, the store layer) keep their own
    paths -- this is for the stragglers.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(target)


# ==========================================
# Timing
# ==========================================
def tl():
    if not hasattr(_tls, "timings"):
        _tls.timings = []
    return _tls.timings


def tick(name):
    tl().append((name, time.time()))
    print(f"[{name}]", flush=True)


def tock():
    t = tl()
    t[-1] = (t[-1][0], time.time() - t[-1][1])


def print_timings():
    t = tl()
    total = sum(e for _, e in t)
    print("\n" + "=" * 50)
    print(f"{'Step':<40} {'Time (s)':>10}")
    print("-" * 50)
    for name, elapsed in t:
        print(f"{name:<40} {elapsed:>10.2f}")
    print("-" * 50)
    print(f"{'TOTAL':<40} {total:>10.2f}")
    print("=" * 50)


def timing_summary():
    t = tl()
    return {
        "steps": [{"name": name, "seconds": round(elapsed, 2)} for name, elapsed in t],
        "total_seconds": round(sum(elapsed for _, elapsed in t), 2),
    }


def safe_tock():
    timings = tl()
    if timings and timings[-1][1] > 1_000_000:
        tock()


# ==========================================
# Random Generators
# ==========================================
def random_name():
    first = ["James", "John", "Robert", "Michael", "David", "William", "Mary", "Linda", "Barbara", "Jennifer"]
    last = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis", "Wilson", "Anderson"]
    return random.choice(first), random.choice(last)


def random_birthdate():
    y, m, d = random.randint(1985, 2004), random.randint(1, 12), random.randint(1, 28)
    return f"{y}-{m:02d}-{d:02d}"


def generate_password():
    reg = CFG.get("registration", {})
    length = reg.get("password_random_length", 12)
    suffix = reg.get("password_suffix", "!A1")
    charset = reg.get("password_charset", "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    base_len = max(1, length - len(suffix))
    # Use cryptographic RNG to eliminate PRNG-based predictability markers
    return "".join(secrets.choice(charset) for _ in range(base_len)) + suffix


_tl = tl
_tick = tick
_tock = tock
_print_timings = print_timings
_timing_summary = timing_summary
_safe_tock = safe_tock
_random_name = random_name
_random_birthdate = random_birthdate
_generate_password = generate_password


# Default per-stage humanized dwell ranges in milliseconds (min, max). Modeled on
# real browser pacing (page settle, reading, OTP hand-off) so the protocol flow
# does not complete a multi-stage OAuth in a fixed sub-second cadence. Overridable
# via ``registration.humanize_delays``.
_THINK_STAGE_RANGES_MS = {
    "post_sentinel": (600, 1800),
    "post_create_account": (900, 2600),
    "pre_at_probe": (700, 2200),
    "access_token_stability_wait": (0, 0),
    "default": (500, 1600),
}


def think_stage(stage_label: str = "", cfg: Mapping | None = None, *, sleep_fn=None):
    """Insert a randomized human-like dwell between registration stages.

    A fixed dwell is itself a detectable cadence, so the delay is jittered:

    - ``registration.humanize_delays`` (``{stage: [min_ms, max_ms]}``) — when set,
      the stage (or ``default``) range is sampled uniformly.
    - ``registration.think_time_ms`` (legacy fixed value) — still honored, but now
      sampled in a ±35% band around it instead of a constant.
    - Otherwise the built-in per-stage ranges apply only when
      ``registration.humanize.enabled`` is true; disabled by default for parity.

    ``registration.humanize.factor`` scales all dwell times (e.g. 0.5 for faster
    batches). This defeats OpenAI's bot-timing detection that flags accounts
    completing multi-stage OAuth flows in near-constant time.

    🔴 ``registration.humanize`` is the object ``{"enabled": bool, "factor":
    float}`` documented in ``config.example.json`` and read by
    ``sms_tool.registration.humanize``.  It used to be read here as a bare truthiness test,
    and a non-empty object is **always truthy** -- so the documented
    ``"enabled": false`` could not turn the built-in ranges off, and
    ``humanize.factor`` was ignored in favour of an undocumented flat
    ``humanize_factor`` (2026-10-11 scan P1-A).  Both readers now share
    ``humanize_config`` so one shape has one meaning.
    """
    cfg = cfg or CFG
    registration_cfg = cfg.get("registration", {}) if isinstance(cfg, Mapping) else {}
    if not stage_label:
        return
    humanize = humanize_config(cfg)
    factor = humanize["factor"]

    _raw_configured: object = registration_cfg.get("humanize_delays")
    configured = _raw_configured if isinstance(_raw_configured, Mapping) else {}
    rng = configured.get(stage_label) or configured.get("default")

    seconds = 0.0
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        try:
            lo, hi = float(rng[0]), float(rng[1])
            seconds = random.uniform(min(lo, hi), max(lo, hi)) / 1000.0
        except (TypeError, ValueError):
            seconds = 0.0
    else:
        try:
            ms = int(registration_cfg.get("think_time_ms", 0))
        except (TypeError, ValueError):
            ms = 0
        if ms > 0:
            seconds = random.uniform(ms * 0.65, ms * 1.35) / 1000.0
        elif humanize["enabled"]:
            lo, hi = _THINK_STAGE_RANGES_MS.get(stage_label, _THINK_STAGE_RANGES_MS["default"])
            if hi > 0:
                seconds = random.uniform(lo, hi) / 1000.0

    seconds = max(0.0, seconds * (factor if factor > 0 else 1.0))
    if seconds > 0:
        (sleep_fn or time.sleep)(min(seconds, 30.0))
