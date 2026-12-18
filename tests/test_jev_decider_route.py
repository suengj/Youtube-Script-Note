"""Offline regressions for the P03 classification route."""

import hashlib
import http.client
import io
import json
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from types import SimpleNamespace

import pytest

from scripts.jev_classify import classify, drive, jev
from scripts.jev_classify.__main__ import main as classify_cli
from scripts.jev_classify.index import empty_index, serialize


VID = "p8rphwT9g-A"
DECIDER = "perplexity/pplx-decider-v1.3:free"
FALLBACK = "jev-1.16.0"


def note(vid=VID):
    return f"---\nvid: {vid}\n---\nA source note.\n".encode()


def response(model):
    answer = {"type": "score", "score": 2, "confidence": 0.9,
              "probabilities": {str(level): int(level == 2) for level in range(5)},
              "legend": {str(level): f"level {level}" for level in range(5)}}
    return io.BytesIO(json.dumps({"model": model, "answers": dict.fromkeys(jev.SCORE_TOPICS, answer)}).encode())


@pytest.fixture
def route_env(tmp_path, monkeypatch):
    key_file = tmp_path / "jev-key"
    key_file.write_text("jev-test-key")
    quota = tmp_path / "quota.json"
    monkeypatch.setenv("JEV_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("JEV_BASE_URL", jev.DEFAULT_BASE_URL)
    monkeypatch.setenv("OPENROUTER_API_KEY", "decider-test-key")
    monkeypatch.setenv("DECIDER_QUOTA_PATH", str(quota))
    monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "1")
    monkeypatch.delenv("P03_CLASSIFY_ROUTE", raising=False)
    monkeypatch.setattr(classify, "_PROVIDER", None)
    monkeypatch.setattr(jev.urllib.request, "urlopen", lambda *a, **k: pytest.fail("unstubbed provider call"))
    return quota


def test_default_route_keeps_legacy_key_and_routes_only_new_bytes(route_env, tmp_path, monkeypatch):
    sent = []

    def opener(request, timeout):
        body = json.loads(request.data)
        sent.append((request.full_url, body))
        return response(body["model"])

    monkeypatch.setattr(jev.urllib.request, "urlopen", opener)
    source = tmp_path / "note.md"
    source.write_bytes(note())
    index = tmp_path / "index.json"
    assert classify.classify_if_needed(source, index, provider=jev.JevProvider()).action == "classified"
    legacy = index.read_bytes()
    assert classify.classify_if_needed(source, index).action == "cached"
    assert index.read_bytes() == legacy

    source.write_bytes(note() + b"changed")
    assert classify.classify_if_needed(source, index).action == "classified"
    assert [body["model"] for _, body in sent] == [jev.JEV_MODEL, DECIDER]
    url, body = sent[-1]
    assert url == "https://openrouter.ai/api/v1/decisions"
    assert body["provider"] == {"allow_fallbacks": False} and "models" not in body
    entry = json.loads(index.read_bytes())["entries"][VID]
    assert (entry["classifier"], entry["model"]) == ("openrouter", DECIDER)
    assert classify.classify_if_needed(source, index).action == "cached"
    assert len(sent) == 2


class FakeDrive:
    def __init__(self):
        self.data = {drive.INDEX_FILE_ID: serialize(empty_index())}
        self.revision = 1

    def files(self):
        return self

    def get(self, fileId, **kwargs):
        name = drive.INDEX_FILENAME if fileId == drive.INDEX_FILE_ID else f"{fileId}.md"
        return SimpleNamespace(execute=lambda: {
            "id": fileId, "name": name, "headRevisionId": str(self.revision),
            "md5Checksum": hashlib.md5(self.data[fileId]).hexdigest(),
        })

    def get_media(self, fileId):
        return SimpleNamespace(execute=lambda: self.data[fileId])

    def entries(self):
        return json.loads(self.data[drive.INDEX_FILE_ID])["entries"]


@pytest.fixture
def fake_drive(monkeypatch):
    service = FakeDrive()

    def upload(target, file_id, name, parent_id, raw, **kwargs):
        assert target is service and file_id == drive.INDEX_FILE_ID
        service.data[file_id] = raw
        service.revision += 1

    monkeypatch.setattr(drive, "_upload", upload)
    monkeypatch.setattr(drive, "_backup", lambda *args: None)
    return service


def test_drive_runs_share_quota_and_both_models_are_cached(route_env, fake_drive, tmp_path, monkeypatch, capsys):
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        return response(model)

    monkeypatch.setattr(jev.urllib.request, "urlopen", opener)
    monkeypatch.setenv("P03_JEV_CLASSIFY_ENABLED", "1")
    second = "ABCDEFGHIJK"
    fake_drive.data.update(first=note(), second=note(second))
    for file_id in ("first", "second"):
        report = drive.classify_batch([(file_id, f"{file_id}.md", fake_drive.data[file_id])], drive=fake_drive)
        assert report["ok"] == 1 and report["entries_written"] == 1
        monkeypatch.setattr(classify, "_PROVIDER", None)

    assert calls == [DECIDER, FALLBACK]
    assert json.loads(route_env.read_bytes())["used"] == 1
    entries = fake_drive.entries()
    assert entries[second]["details"]["fallback_reason"] == "decider daily free limit reached"
    assert entries[second]["model"] == FALLBACK

    import drive_api_sink

    def manifest():
        return {"items": [{"drive_file_id": file_id} for file_id in ("first", "second")]}

    monkeypatch.setattr(drive_api_sink, "DriveApiSink", lambda service: SimpleNamespace(read_manifest=manifest))
    assert drive.backfill_drive(dry_run=True, max_calls=2, drive=fake_drive) == {
        "would_call": 0, "already_valid": 2, "unresolved": 0,
    }
    assert capsys.readouterr().out

    index = tmp_path / "index.json"
    index.write_bytes(fake_drive.data[drive.INDEX_FILE_ID])
    source = tmp_path / "first.md"
    source.write_bytes(note())
    assert classify_cli(["--sync-root", str(tmp_path), "--index", str(index), "classify",
                         "--path", str(source), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["would_call"] == 0
    monkeypatch.setenv("P03_CLASSIFY_ROUTE", "jev-1.13")
    monkeypatch.delenv("JEV_API_KEY_FILE")
    assert classify.classify_if_needed(source, index).action == "cached"
    assert calls == [DECIDER, FALLBACK]


def test_pacing_survives_restart_and_admission_charges_new_utc_day(route_env, monkeypatch):
    midnight = datetime(2026, 12, 18, tzinfo=timezone.utc).timestamp()
    wall = midnight - 1
    admitted = []
    monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "2")

    def sleep(delay):
        nonlocal wall
        wall += delay

    def opener(request, timeout):
        admitted.append(wall)
        return response("perplexity/pplx-decider-v1.3-20261217")

    for _ in range(2):
        jev.DeciderFirstProvider(opener=opener, clock=lambda: wall, sleep=sleep).classify_detail("text")

    assert admitted == [midnight - 1, midnight + 2]
    assert json.loads(route_env.read_bytes()) == {
        "day": "2026-12-18", "used": 1, "p03_used": 1, "exhausted": False, "next_at": midnight + 5,
    }


def test_shared_total_and_corrupt_quota_fail_closed(route_env):
    calls = []
    midnight = datetime(2026, 12, 18, tzinfo=timezone.utc).timestamp()
    state = {"day": "2026-12-18", "used": 1000, "p03_used": 0, "exhausted": False, "next_at": 0}
    route_env.write_text(json.dumps(state))

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        return response(model)

    provider = jev.DeciderFirstProvider(opener=opener, clock=lambda: midnight)
    assert provider.classify_detail("text")[2]["model"] == FALLBACK
    assert json.loads(route_env.read_bytes()) == state
    route_env.write_text('{"day":"2026-12-18","used":0}')
    with pytest.raises(jev.JevConfigError, match="quota state"):
        provider.classify_detail("text")
    assert calls == [FALLBACK]


def test_concurrent_providers_share_one_admission(route_env):
    start = Barrier(2, timeout=5)

    def opener(request, timeout):
        return response(json.loads(request.data)["model"])

    def classify_on_route(_):
        start.wait()
        return jev.DeciderFirstProvider(opener=opener).classify_detail("text")[2]["model"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(classify_on_route, range(2))) == sorted((DECIDER, FALLBACK))
    assert json.loads(route_env.read_bytes())["p03_used"] == 1


@pytest.mark.parametrize("setting", ["disabled", "missing_key", "rollback"])
def test_no_decider_request_for_disabled_missing_key_or_rollback(route_env, tmp_path, monkeypatch, setting):
    if setting == "disabled":
        monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "0")
    elif setting == "missing_key":
        monkeypatch.delenv("OPENROUTER_API_KEY")
    else:
        monkeypatch.setenv("P03_CLASSIFY_ROUTE", "jev-1.13")
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        return response(model)

    monkeypatch.setattr(jev.urllib.request, "urlopen", opener)
    source = tmp_path / "source.md"
    source.write_bytes(note())
    outcome = classify.classify_if_needed(source, tmp_path / "index.json")
    assert outcome.action == "classified" and outcome.provider_calls == 1
    assert calls == [jev.JEV_MODEL if setting == "rollback" else FALLBACK]
    assert not route_env.exists()


class Truncated(io.BytesIO):
    def read(self, *args):
        raise http.client.IncompleteRead(b"decider-test-key")


@pytest.mark.parametrize("http_status", [None, 429])
def test_truncated_success_or_error_body_falls_back(route_env, http_status):
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER:
            if http_status:
                raise urllib.error.HTTPError(request.full_url, http_status, "", {}, Truncated())
            return Truncated()
        return response(model)

    details = jev.DeciderFirstProvider(opener=opener).classify_detail("text")[2]
    assert calls == [DECIDER, FALLBACK]
    assert details["model"] == FALLBACK and details["fallback_reason"].startswith("decider error:")
    assert "decider-test-key" not in str(details)
    assert not json.loads(route_env.read_bytes())["exhausted"]


def test_daily_429_persists_at_restart(route_env, monkeypatch):
    monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "10")
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER:
            raise urllib.error.HTTPError(request.full_url, 429, "", {}, io.BytesIO(b"free-models-per-day"))
        return response(model)

    for reason in ("decider daily free limit (HTTP 429)", "decider daily free limit reached"):
        provider = jev.DeciderFirstProvider(opener=opener, clock=lambda: 1797552000)
        assert provider.classify_detail("text")[2]["fallback_reason"] == reason
    assert calls == [DECIDER, FALLBACK, FALLBACK]
    assert json.loads(route_env.read_bytes())["exhausted"] is True


@pytest.mark.parametrize("reported", [None, FALLBACK, "perplexity/pplx-decider-v1.3-unpinned"])
def test_wrong_or_missing_decider_model_refuses_fallback(route_env, reported):
    calls = []

    def opener(request, timeout):
        calls.append(json.loads(request.data)["model"])
        return response(reported)

    with pytest.raises(jev.JevModelError):
        jev.DeciderFirstProvider(opener=opener).classify_detail("text")
    assert calls == [DECIDER]


@pytest.mark.parametrize("consumed", [7, 10])
def test_fallback_uses_remaining_deadline(route_env, fake_drive, monkeypatch, consumed):
    now = 50.0
    sent = []
    monkeypatch.setattr(jev.time, "monotonic", lambda: now)

    def opener(request, timeout):
        nonlocal now
        model = json.loads(request.data)["model"]
        sent.append((model, timeout))
        if model == DECIDER:
            now += consumed
            raise urllib.error.URLError("connection reset")
        return response(model)

    provider = jev.DeciderFirstProvider(opener=opener)
    report = drive._run(fake_drive, [("first", "first.md", note())], provider=provider,
                        deadline=80.0, classify_deadline=60.0)
    assert report["calls"] == 1
    if consumed == 7:
        assert sent == [(DECIDER, 10.0), (FALLBACK, 3.0)]
        assert report["ok"] == 1 and fake_drive.entries()[VID]["model"] == FALLBACK
    else:
        assert sent == [(DECIDER, 10.0)]
        assert report["ok"] == 0 and fake_drive.entries()[VID]["stale"] is True


def test_unaffordable_pacing_defers_and_persists_completed_and_cached_entries(route_env, fake_drive, monkeypatch):
    now = 10.0
    sent = []
    monkeypatch.setattr(jev.time, "monotonic", lambda: now)
    monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "10")

    def opener(request, timeout):
        sent.append(json.loads(request.data)["model"])
        return response(DECIDER)

    def provider():
        return jev.DeciderFirstProvider(opener=opener, clock=lambda: 1797552000 + now,
                                        sleep=lambda delay: pytest.fail(f"unexpected pacing wait {delay}"))

    first, pending = "ABCDEFGHIJK", "LMNOPQRSTUV"
    drive._run(fake_drive, [("cached", "cached.md", note())], provider=provider())
    cached = fake_drive.entries()[VID]
    now += 3
    report = drive._run(fake_drive, [("first", "first.md", note(first)), ("pending", "pending.md", note(pending)),
                                    ("cached", "cached.md", note())], provider=provider(),
                        deadline=60.0, classify_deadline=15.0)
    assert report["calls"] == report["ok"] == 1
    assert sent == [DECIDER, DECIDER]
    assert json.loads(route_env.read_bytes())["p03_used"] == 2
    entries = fake_drive.entries()
    assert entries[first]["model"] == DECIDER and not entries[first]["stale"]
    assert entries[pending]["stale"] and entries[pending]["cache_key"] is None
    assert entries[VID] == cached
