import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

from roon_companion.lyrics_db import CompanionDB
from roon_companion.taste_analyzer import TasteAnalyzerEngine


def test_simultaneous_first_listeners_share_one_report(tmp_path):
    db = CompanionDB(str(tmp_path / "library.db"))
    entered, release = Event(), Event()
    ready = Barrier(3)
    calls = []

    def build_profiles(force=False):
        calls.append(force)
        entered.set()
        assert release.wait(4)

    radio = SimpleNamespace(profiles={}, build_profiles=build_profiles)
    engine = TasteAnalyzerEngine(db, SimpleNamespace(albums_cache=[]), radio, str(tmp_path))

    def first_visit():
        ready.wait(timeout=4)
        return engine.analyze()

    with ThreadPoolExecutor(max_workers=2) as pool:
        visits = [pool.submit(first_visit) for _ in range(2)]
        ready.wait(timeout=4)
        assert entered.wait(4)
        release.set()
        reports = [visit.result(timeout=10) for visit in visits]

    assert calls == [False]
    assert reports[0] == reports[1] == json.loads((tmp_path / "taste_report.json").read_text())["report"]
