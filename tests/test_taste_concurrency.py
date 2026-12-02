import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from roon_companion.lyrics_db import CompanionDB
from roon_companion.taste_analyzer import TasteAnalyzerEngine


def test_simultaneous_first_listeners_share_one_report(tmp_path, monkeypatch):
    db = CompanionDB(str(tmp_path / "library.db"))
    entered, release = Event(), Event()
    waiting = Event()
    calls = []
    discovery_calls = []

    def build_profiles(force=False):
        calls.append(force)
        entered.set()
        assert release.wait(4)

    radio = SimpleNamespace(profiles={}, build_profiles=build_profiles)
    engine = TasteAnalyzerEngine(db, SimpleNamespace(albums_cache=[]), radio, str(tmp_path))

    def wait_for_report(*args, **kwargs):
        waiting.set()
        return original_wait(*args, **kwargs)

    def discover(*args, **kwargs):
        discovery_calls.append((args, kwargs))
        return []

    original_wait = engine._lock.wait
    monkeypatch.setattr(engine._lock, "wait", wait_for_report)
    monkeypatch.setattr(engine, "_discover_out_of_library_albums", discover)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(engine.analyze)
        try:
            assert entered.wait(4)
            second = pool.submit(engine.analyze)
            assert waiting.wait(4)
        finally:
            release.set()
        reports = [visit.result(timeout=10) for visit in (first, second)]

    assert calls == [False]
    assert discovery_calls == []
    assert reports[0] == reports[1] == json.loads((tmp_path / "taste_report.json").read_text())["report"]


def test_failed_report_write_leaves_no_cached_report(tmp_path, monkeypatch):
    db = CompanionDB(str(tmp_path / "library.db"))
    radio = SimpleNamespace(profiles={}, build_profiles=lambda **_: None)
    engine = TasteAnalyzerEngine(db, SimpleNamespace(albums_cache=[]), radio, str(tmp_path))

    def fail_save(_state):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_save_state", fail_save)
        with pytest.raises(OSError, match="disk full"):
            engine.analyze()

    retried = engine.analyze()
    assert json.loads((tmp_path / "taste_report.json").read_text())["report"] == retried
