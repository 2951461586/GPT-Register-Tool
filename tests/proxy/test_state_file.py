"""Shared persistence for runtime state files (one owner: ``kernel.state_file``).

``paypal_proxy_state.json``, ``registration_proxy_health.json`` and
``phone_proxy_probe_cache.json`` each carried their own atomic-write; the phone
cache additionally had no cross-process lock, so two workers writing it could
lose an update. The idiom lives in ``sms_tool/kernel/state_file.py`` since
2026-12-31; this file stays under ``tests/proxy/`` because the proxy state
files are its heaviest users.
"""

import json
import time

from sms_tool.kernel.state_file import (
    atomic_write_text,
    read_state_file,
    update_state_file,
    write_state_file,
)


def test_round_trip_and_corrupt_file_reads_as_empty(tmp_path):
    path = tmp_path / "state.json"
    write_state_file(path, {"a": {"success": 1}}, indent=2, sort_keys=True)
    assert read_state_file(path) == {"a": {"success": 1}}

    path.write_text("{not json", encoding="utf-8")
    assert read_state_file(path) == {}

    assert read_state_file(tmp_path / "absent.json") == {}


def test_write_takes_the_cross_process_lock_by_default(tmp_path):
    path = tmp_path / "state.json"
    write_state_file(path, {"a": 1}, compact=True)
    assert path.exists()
    assert (tmp_path / "state.json.lock").exists()
    # compact=True keeps the health tracker's single-line serialisation.
    assert path.read_text(encoding="utf-8") == '{"a":1}'


def test_locked_false_leaves_the_lock_to_the_caller(tmp_path):
    """``ProxyHealthTracker.record`` holds the lock across its read-modify-write."""
    path = tmp_path / "state.json"
    write_state_file(path, {"a": 1}, locked=False)
    assert path.exists()
    assert not (tmp_path / "state.json.lock").exists()


def test_no_temp_file_is_left_behind(tmp_path):
    path = tmp_path / "state.json"
    write_state_file(path, {"a": 1}, indent=2)
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_phone_probe_cache_uses_the_shared_writer(tmp_path, monkeypatch):
    """The phone cache had atomic replace but no cross-process lock."""
    from sms_tool.phone import phone_proxy

    cache = {"a" * 64: {"ts": time.time(), "result": {"ok": True}}}
    monkeypatch.setattr(phone_proxy, "_cache_path", lambda: tmp_path / "phone_proxy_probe_cache.json")
    monkeypatch.setattr(phone_proxy, "_cache_ttl_seconds", lambda: 600)
    # Replace the module global instead of mutating it: the cache is process-wide
    # and leaking entries into the next test broke the legacy-key purge test.
    monkeypatch.setattr(phone_proxy, "_TRANSIENT_CACHE", cache)
    phone_proxy._save_probe_cache()

    path = tmp_path / "phone_proxy_probe_cache.json"
    assert json.loads(path.read_text(encoding="utf-8"))["a" * 64]["result"]["ok"] is True
    assert (tmp_path / "phone_proxy_probe_cache.json.lock").exists()


def test_update_state_file_reads_and_writes_under_one_lock(tmp_path):
    path = tmp_path / "ledger.json"
    write_state_file(path, {"count": 1})

    def bump(data):
        data["count"] += 1

    assert update_state_file(path, bump) == {"count": 2}
    assert read_state_file(path) == {"count": 2}
    assert (tmp_path / "ledger.json.lock").exists()


def test_update_state_file_replaces_when_the_mutator_returns_a_dict(tmp_path):
    path = tmp_path / "ledger.json"
    assert update_state_file(path, lambda data: {"replaced": True}) == {"replaced": True}
    assert read_state_file(path) == {"replaced": True}


def test_update_state_file_serialises_concurrent_threads(tmp_path):
    """The OS lock is per handle, so the in-process lock is what keeps threads honest."""
    import threading

    path = tmp_path / "ledger.json"
    write_state_file(path, {"count": 0})

    def worker():
        for _ in range(25):
            update_state_file(path, lambda data: data.__setitem__("count", data["count"] + 1))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert read_state_file(path) == {"count": 100}


def test_atomic_write_text_leaves_no_temp_file_and_skips_the_lock(tmp_path):
    path = tmp_path / "owner.txt"
    atomic_write_text(path, "owner\n1.0", locked=False)
    assert path.read_text(encoding="utf-8") == "owner\n1.0"
    assert not (tmp_path / "owner.txt.lock").exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
