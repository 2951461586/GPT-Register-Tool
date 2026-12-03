"""Gate: no credential may reach a commit -- staged diff or the whole history.

Why a wrapper instead of calling gitleaks directly
--------------------------------------------------
``tests/governance/test_gate_list_consistency.py`` reads ``.githooks/pre-commit``
and only recognises gates invoked as ``"$PYTHON_BIN" scripts/<gate>.py``; a bare
``gitleaks ...`` line would be invisible to it, and the doc/hook comparison it
enforces would then disagree. ``scripts/format_guard.py`` wraps ``ruff`` for the
same reason. The hook itself stays stdlib-only and must run before dependencies
are installed, which is also why this file imports nothing outside the standard
library.

What each mode is for
---------------------
``--staged`` (default)
    What the pre-commit hook runs: ``gitleaks git --staged``. Fast, and it sees
    exactly what the commit is about to add.
``--history``
    What CI runs: ``gitleaks git --log-opts=--all``. This is the capability the
    repository did not have. ``scripts/precommit_guard.py`` walks the index and
    ``scripts/scan_sensitive_history.py`` reads ``git show <head>:<path>`` for
    six known paths, so neither can answer "did a credential ever enter a
    commit?" -- and a commit outlives the deletion that follows it.

The scan is driven by ``.gitleaks.toml``, which narrows gitleaks' stock ruleset
to this repository's false-positive classes (public captcha site keys, OAuth
client ids, publishable keys, fixture corpora) and adds the two rules upstream
does not ship: ``cfat_`` vendor tokens and credential-bearing proxy URLs.

Values are never printed: ``--redact`` is always passed, so gitleaks reports
``File:Line`` and a rule id only.

Usage:
    python scripts/leak_scan.py                 # staged diff (pre-commit)
    python scripts/leak_scan.py --history       # whole history (CI)
    python scripts/leak_scan.py --install       # fetch the pinned binary
    python scripts/leak_scan.py --print-version # the pin, for CI
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".gitleaks.toml"

#: Installed under ``runtime/`` because that directory is already git-ignored and
#: already reserved for run-time artefacts, so discovery cannot leak into a
#: commit and no new ignore rule is needed.
TOOLS_DIR = ROOT / "runtime" / "_tools" / "gitleaks"

#: The one pin. Deliberately not accompanied by per-platform digests: ``--install``
#: verifies the download against the release's own published ``checksums.txt``,
#: so there is no second copy of a fact to drift (see AGENTS.md).
GITLEAKS_VERSION = "8.30.1"
RELEASE_URL = f"https://github.com/gitleaks/gitleaks/releases/download/v{GITLEAKS_VERSION}"

#: ``gitleaks`` writes non-Latin-1 bytes to stdout on some findings; a cp1252
#: Windows console would raise UnicodeEncodeError and turn a clean "BLOCKED" into
#: a traceback, which reads as a crash rather than as a verdict.
try:
    _reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(_reconfigure):
        _reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError, ValueError):
    pass


def _asset_name() -> str:
    """Return the release asset for this platform, e.g. ``gitleaks_8.30.1_linux_x64.tar.gz``."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "x64"
    if system == "windows":
        return f"gitleaks_{GITLEAKS_VERSION}_windows_{arch}.zip"
    if system == "darwin":
        return f"gitleaks_{GITLEAKS_VERSION}_darwin_{arch}.tar.gz"
    return f"gitleaks_{GITLEAKS_VERSION}_linux_{arch}.tar.gz"


def _fetch(url: str, *, attempts: int = 3) -> bytes:
    """Download *url*, retrying transient TLS/connection resets.

    Observed on 2026-12-03: a single ``UNEXPECTED_EOF_WHILE_READING`` from a
    GitHub release host, succeeding unchanged on the next call. One retry turns
    a flaky network into a slow install instead of an un-installable gate.
    """
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 -- fixed https URL
                return response.read()
        except (urllib.error.URLError, OSError) as error:  # SSL errors are OSError subclasses
            last = error
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
    raise OSError(f"{url}: {last}")


def _expected_digest(asset: str, checksums: str) -> str:
    """Pull *asset*'s SHA-256 out of the release's ``checksums.txt``."""
    for line in checksums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:
            return parts[0].lower()
    raise SystemExit(f"leak-scan: no checksum published for {asset}; refusing to install it")


def install() -> int:
    """Download, verify and unpack the pinned gitleaks into :data:`TOOLS_DIR`."""
    asset = _asset_name()
    print(f"leak-scan: installing gitleaks {GITLEAKS_VERSION} ({asset})")
    try:
        payload = _fetch(f"{RELEASE_URL}/{asset}")
        checksums = _fetch(f"{RELEASE_URL}/gitleaks_{GITLEAKS_VERSION}_checksums.txt").decode()
    except OSError as error:
        print(f"leak-scan: download failed: {error}", file=sys.stderr)
        return 1

    expected = _expected_digest(asset, checksums)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        # A mismatch is the one case where refusing loudly is the whole point.
        print(
            f"leak-scan: checksum mismatch for {asset}\n  expected {expected}\n  got      {actual}",
            file=sys.stderr,
        )
        return 1

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as staging:
        archive = Path(staging) / asset
        archive.write_bytes(payload)
        if asset.endswith(".zip"):
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(staging)
        else:
            with tarfile.open(archive) as bundle:
                bundle.extractall(staging)  # noqa: S202 -- archive is the checksum-verified release
        binary = None
        # ``rglob`` also matches the archive itself and any directory; take the
        # first extracted file that is not the archive.
        for candidate in Path(staging).rglob("gitleaks*"):
            if candidate.is_file() and candidate.suffix not in {".zip", ".gz"}:
                binary = candidate
                break
        if binary is None:
            print("leak-scan: release archive contained no gitleaks binary", file=sys.stderr)
            return 1
        target = TOOLS_DIR / ("gitleaks.exe" if os.name == "nt" else "gitleaks")
        shutil.copy2(binary, target)
    if os.name != "nt":
        target.chmod(0o755)
    print(f"leak-scan: installed {target}")
    return 0


def find_gitleaks() -> str | None:
    """Locate gitleaks: env override, then :data:`TOOLS_DIR`, then ``PATH``."""
    override = os.environ.get("LEAK_SCAN_GITLEAKS")
    if override and Path(override).is_file():
        return override
    for name in ("gitleaks.exe", "gitleaks"):
        candidate = TOOLS_DIR / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which("gitleaks")


def scan(history: bool) -> int:
    """Run the scan. Return a process exit code; 0 means clean."""
    binary = find_gitleaks()
    if binary is None:
        # Fail rather than pass: a gate that silently skips is the failure mode
        # the 2026-08-31 assessment called out. Matches format_guard on ruff.
        print(
            "leak-scan: gitleaks is not installed, so the scan cannot run.\n"
            "  Install the pinned build with: python scripts/leak_scan.py --install",
            file=sys.stderr,
        )
        return 1
    if not CONFIG.is_file():
        print(f"leak-scan: missing config {CONFIG}; the scan would use bare defaults", file=sys.stderr)
        return 1

    command = [binary, "git", "-c", str(CONFIG), "--redact", "--no-banner", "--log-level", "warn"]
    command.append("--log-opts=--all" if history else "--staged")
    command.append(str(ROOT))
    completed = subprocess.run(
        command, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    if output.strip():
        print(output.rstrip())
    if completed.returncode == 0:
        print(f"leak-scan: clean ({'history' if history else 'staged diff'})")
        return 0
    print(
        "leak-scan: BLOCKED -- a credential is present.\n"
        "  Treat it as leaked: ROTATE it first, then remove it from the tree.\n"
        "  Runbook: docs/current/security-incident-response.md\n"
        "  A false positive belongs in .gitleaks.toml with a one-line reason.",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str]) -> int:
    if "--print-version" in argv:
        print(GITLEAKS_VERSION)
        return 0
    if "--install" in argv:
        return install()
    return scan(history="--history" in argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
