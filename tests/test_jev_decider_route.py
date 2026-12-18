"""Offline regressions for the P03 classification route."""

import hashlib
import http.client
import io
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import Message
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from scripts.jev_classify import classify, drive, jev
from scripts.jev_classify.__main__ import main as classify_cli
from scripts.jev_classify.index import empty_index, serialize


VID = "p8rphwT9g-A"
DECIDER = "perplexity/pplx-decider-v1.3:free"
FALLBACK = "jev-1.16.0"
MISSING_MODEL = object()


def note(vid=VID):
    return f"---\nvid: {vid}\n---\nA source note.\n".encode()


def response(model):
    answer = {"type": "score", "score": 2, "confidence": 0.9,
              "probabilities": {str(level): int(level == 2) for level in range(5)},
              "legend": {str(level): f"level {level}" for level in range(5)}}
    payload = {"answers": dict.fromkeys(jev.SCORE_TOPICS, answer)}
    if model is not MISSING_MODEL:
        payload["model"] = model
    return io.BytesIO(json.dumps(payload).encode())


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
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open",
                        lambda *a, **k: pytest.fail("unstubbed provider call"))
    return quota


def test_default_route_keeps_legacy_key_and_routes_only_new_bytes(route_env, tmp_path, monkeypatch):
    sent = []

    def opener(request, timeout):
        body = json.loads(request.data)
        sent.append((request.full_url, body))
        return response(body["model"])

    monkeypatch.setattr(jev, "_open_provider", opener)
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


@pytest.mark.parametrize("route", ["decider", "fallback", "rollback"])
@pytest.mark.parametrize("status,header,target", [
    (301, "Location", "//elsewhere.test/redirected"),
    (302, "Location", "https://elsewhere.test/redirected"),
    (302, "URI", "https://elsewhere.test/redirected"),
    (302, "Location", "http://elsewhere.test/redirected"),
    (302, "Location", "/redirected"),
    (302, "Location", "https://elsewhere.test:444/redirected"),
    (302, "Location", "https://[invalid"),
    (302, "Location", "ftp://elsewhere.test/redirected"),
    (302, "Location", ""),
    (303, "Location", "https://elsewhere.test/redirected"),
    (307, "Location", "https://elsewhere.test/redirected"),
    (308, "Location", "https://elsewhere.test/redirected"),
])
def test_bearer_requests_do_not_follow_redirects(route_env, monkeypatch, route, status, header, target):
    jev_url = f"{jev.DEFAULT_BASE_URL}/v1/systemone"
    primary = jev.OR_URL if route == "decider" else jev_url
    if route == "fallback":
        monkeypatch.delenv("OPENROUTER_API_KEY")
    opened, charged = [], []

    def open_https(handler, request):
        opened.append(request.full_url)
        headers = Message()
        if request.full_url == primary:
            expected = "decider-test-key" if route == "decider" else "jev-test-key"
            assert request.get_header("Authorization") == f"Bearer {expected}"
            headers[header] = target
            body, code = io.BytesIO(), status
        else:
            body, code = response(FALLBACK), 200
        reply = urllib.response.addinfourl(body, headers, request.full_url, code)
        reply.msg = str(code)
        return reply

    monkeypatch.setattr(urllib.request, "getproxies", dict)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", open_https)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", open_https)
    provider = jev.JevProvider() if route == "rollback" else jev.DeciderFirstProvider()

    if route == "decider":
        details = provider.classify_detail("source", on_request=lambda: charged.append(True))[2]
        assert details["fallback_reason"] == f"decider error: HTTP {status}"
        assert opened == [primary, jev_url] and len(charged) == 2
        assert json.loads(route_env.read_bytes())["used"] == 1
    else:
        with pytest.raises(jev.JevHTTPError, match=f"HTTP status {status}"):
            provider.classify_detail("source", on_request=lambda: charged.append(True))
        assert opened == [primary] and len(charged) == 1
        assert not route_env.exists()


@pytest.mark.parametrize("route", ["decider", "jev"])
def test_bearer_header_stays_on_original_request_with_custom_opener(route_env, monkeypatch, route):
    opened = []
    model = DECIDER if route == "decider" else jev.JEV_MODEL

    def open_https(handler, request):
        opened.append(request.has_header("Authorization"))
        headers = Message()
        if len(opened) == 1:
            headers["Location"] = "/redirected"
            body, status = io.BytesIO(), 302
        else:
            body, status = response(model), 200
        reply = urllib.response.addinfourl(body, headers, request.full_url, status)
        reply.msg = str(status)
        return reply

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", open_https)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    provider = jev.DeciderFirstProvider(opener=opener) if route == "decider" else jev.JevProvider(opener=opener)
    provider.classify_detail("source")
    assert opened == [True, False]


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


def set_backfill_manifest(fake_drive, monkeypatch, count):
    items = []
    for i in range(count):
        file_id = f"file-{i:03d}"
        fake_drive.data[file_id] = note(f"{i:011d}")
        items.append({"drive_file_id": file_id})
    monkeypatch.setattr("drive_api_sink.DriveApiSink",
                        lambda service=None: SimpleNamespace(_drive=fake_drive, read_manifest=lambda: {"items": items}))


@pytest.mark.parametrize("failure", ["daily-429", "http", "timeout", "connection", "truncated",
                                    "invalid-json", "non-object", "invalid-answers"])
def test_backfill_one_call_blocks_fallback_after_decider_failure(route_env, fake_drive, monkeypatch, capsys, failure):
    set_backfill_manifest(fake_drive, monkeypatch, 2)
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == FALLBACK:
            return response(model)
        if failure == "daily-429":
            raise urllib.error.HTTPError(request.full_url, 429, "", {}, io.BytesIO(b"free-models-per-day"))
        if failure == "http":
            raise urllib.error.HTTPError(request.full_url, 503, "", {}, io.BytesIO(b"unavailable"))
        if failure == "timeout":
            raise TimeoutError
        if failure == "connection":
            raise urllib.error.URLError("connection reset")
        if failure == "truncated":
            return Truncated()
        return io.BytesIO({"invalid-json": b"{", "non-object": b"[]",
                           "invalid-answers": json.dumps({"model": DECIDER}).encode()}[failure])

    monkeypatch.setattr(jev, "_open_provider", opener)
    assert classify_cli(["backfill-drive", "--max-calls", "1"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert calls == [DECIDER]
    assert report["calls"] == report["processed"] == 1
    entries = fake_drive.entries()
    assert set(entries) == {"00000000000"}
    assert entries["00000000000"]["stale"] is True
    assert entries["00000000000"]["cache_key"] is None
    assert "call limit reached" in entries["00000000000"]["error"]
    assert json.loads(route_env.read_bytes())["exhausted"] == (failure == "daily-429")


@pytest.mark.parametrize("max_calls,success", [(2, True), (2, False), (None, True)])
def test_backfill_counts_both_attempts_and_all_processes_every_source(route_env, fake_drive, monkeypatch,
                                                                     max_calls, success):
    set_backfill_manifest(fake_drive, monkeypatch, 2)
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER or not success:
            raise TimeoutError
        return response(model)

    provider = jev.DeciderFirstProvider(opener=opener)
    report = drive.backfill_drive(max_calls=max_calls, all_sources=max_calls is None,
                                  drive=fake_drive, provider=provider)

    assert calls == ([DECIDER, FALLBACK, FALLBACK] if max_calls is None else [DECIDER, FALLBACK])
    assert report["calls"] == len(calls)
    assert report["processed"] == len(calls) - 1
    assert fake_drive.entries()["00000000000"]["stale"] == (not success)


def test_backfill_carries_attempt_count_across_chunks(route_env, fake_drive, monkeypatch):
    set_backfill_manifest(fake_drive, monkeypatch, 102)
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER:
            raise TimeoutError
        return response(model)

    report = drive.backfill_drive(max_calls=102, drive=fake_drive, provider=jev.DeciderFirstProvider(opener=opener))

    assert calls == [DECIDER] + [FALLBACK] * 101
    assert report["calls"] == 102
    assert report["processed"] == len(fake_drive.entries()) == 101


def test_drive_retry_obeys_call_limit(route_env, fake_drive):
    fake_drive.data["first"] = note()
    drive._run(fake_drive, [("first", "first.md", note())], classify_deadline=0)
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER:
            raise TimeoutError
        return response(model)

    provider = jev.DeciderFirstProvider(opener=opener)
    report = drive._run(fake_drive, [], max_calls=1, provider=provider)

    assert calls == [DECIDER]
    assert report["calls"] == report["errors"] == 1
    assert fake_drive.entries()[VID]["cache_key"] is None

    report = drive._run(fake_drive, [], max_calls=1, provider=provider)
    assert calls == [DECIDER, FALLBACK]
    assert report["calls"] == report["ok"] == 1
    assert fake_drive.entries()[VID]["cache_key"] is not None


def test_drive_runs_share_quota_and_both_models_are_cached(route_env, fake_drive, tmp_path, monkeypatch, capsys):
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        return response(model)

    monkeypatch.setattr(jev, "_open_provider", opener)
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
        return response(MISSING_MODEL if setting == "rollback" else model)

    monkeypatch.setattr(jev, "_open_provider", opener)
    source = tmp_path / "source.md"
    source.write_bytes(note())
    outcome = classify.classify_if_needed(source, tmp_path / "index.json")
    assert outcome.action == "classified" and outcome.provider_calls == 1
    assert calls == [jev.JEV_MODEL if setting == "rollback" else FALLBACK]
    assert not route_env.exists()


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n ", "\t", " ", "\x1b", "\x7f", "é", "한"],
                         ids=["lf", "cr", "fold", "tab", "space", "control", "del", "latin1", "unicode"])
@pytest.mark.parametrize("route", ["decider-first", "jev-1.13", "fallback"])
def test_malformed_bearer_key_is_rejected_before_request(route_env, tmp_path, monkeypatch, route, separator):
    key = f"secret-start{separator}secret-end"
    monkeypatch.setenv("P03_CLASSIFY_ROUTE", "jev-1.13" if route == "jev-1.13" else "decider-first")
    if route == "decider-first":
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
    else:
        monkeypatch.delenv("OPENROUTER_API_KEY")
        (tmp_path / "jev-key").write_text(key + "\n", encoding="utf-8")

    def opener(request, timeout):
        # Run the stdlib's actual header serializer without opening a socket.
        conn = http.client.HTTPConnection("unused.test")
        conn.putrequest("POST", "/")
        conn.putheader("Authorization", request.get_header("Authorization"))
        return response(json.loads(request.data)["model"])

    monkeypatch.setattr(jev, "_open_provider", opener)
    source, index = tmp_path / "source.md", tmp_path / "index.json"
    source.write_bytes(note())
    outcome = classify.classify_if_needed(source, index)

    persisted = index.read_text()
    assert "secret-start" not in persisted and "secret-end" not in persisted
    assert outcome.action == "failed" and outcome.error.startswith("JevConfigError:")
    assert outcome.provider_calls == 0 and not route_env.exists()


@pytest.mark.parametrize("stage", ["open", "enter", "read", "close", "429-read", "http-error-close", "http-status"])
@pytest.mark.parametrize("model", [DECIDER, FALLBACK])
def test_provider_transport_exception_text_is_private(route_env, tmp_path, monkeypatch, stage, model):
    if model == FALLBACK:
        monkeypatch.delenv("OPENROUTER_API_KEY")
    calls = []

    class BrokenResponse(io.BytesIO):
        def __enter__(self):
            if stage == "enter":
                raise failure
            return super().__enter__()

        def read(self):
            if stage in {"read", "429-read"}:
                raise failure
            return super().read()

        def close(self):
            was_open = not self.closed
            super().close()
            if was_open and stage in {"close", "http-error-close"}:
                raise failure

    def opener(request, timeout):
        attempted_model = json.loads(request.data)["model"]
        calls.append(attempted_model)
        if attempted_model != model:
            return response(attempted_model)
        if stage == "open":
            raise failure
        body = BrokenResponse(response(model).getvalue())
        if stage == "http-status":
            raise urllib.error.HTTPError(request.full_url, str(failure), "", {}, body)
        if stage in {"429-read", "http-error-close"}:
            status = 429 if stage == "429-read" else 503
            raise urllib.error.HTTPError(request.full_url, status, str(failure), {}, body)
        return body

    failure = ValueError("secret from the bearer header")
    source, index = tmp_path / "source.md", tmp_path / "index.json"
    source.write_bytes(note())
    provider = jev.DeciderFirstProvider(opener=opener)
    outcome = classify.classify_if_needed(source, index, provider=provider)

    assert "secret from the bearer header" not in index.read_text()
    if model == DECIDER:
        assert calls == [DECIDER, FALLBACK] and outcome.action == "classified"
        assert not json.loads(route_env.read_bytes())["exhausted"]
    else:
        assert calls == [FALLBACK] and outcome.action == "failed"
        assert outcome.error.startswith("JevHTTPError:")


class Truncated(io.BytesIO):
    def read(self, *args):
        raise http.client.IncompleteRead(b"decider-test-key")


@pytest.mark.parametrize("http_status", [None, 429])
def test_truncated_success_or_error_body_falls_back(route_env, tmp_path, http_status):
    calls = []

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == DECIDER:
            if http_status:
                raise urllib.error.HTTPError(request.full_url, http_status, "", {}, Truncated())
            return Truncated()
        return response(model)

    source = tmp_path / "source.md"
    source.write_bytes(note())
    index = tmp_path / "index.json"
    outcome = classify.classify_if_needed(source, index, provider=jev.DeciderFirstProvider(opener=opener))
    assert outcome.action == "classified" and outcome.provider_calls == 2
    details = json.loads(index.read_bytes())["entries"][VID]["details"]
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


def test_429_without_body_uses_fallback_without_exhausting_quota(route_env):
    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        if model == DECIDER:
            raise urllib.error.HTTPError(request.full_url, 429, "", {}, None)
        return response(model)

    details = jev.DeciderFirstProvider(opener=opener).classify_detail("source")[2]
    assert details["model"] == FALLBACK and details["fallback_reason"] == "decider error: HTTP 429"
    assert not json.loads(route_env.read_bytes())["exhausted"]


@pytest.mark.parametrize("reported", [None, FALLBACK, "perplexity/pplx-decider-v1.3-unpinned"])
def test_wrong_or_missing_decider_model_refuses_fallback(route_env, reported):
    calls = []

    def opener(request, timeout):
        calls.append(json.loads(request.data)["model"])
        return response(reported)

    with pytest.raises(jev.JevModelError):
        jev.DeciderFirstProvider(opener=opener).classify_detail("text")
    assert calls == [DECIDER]


@pytest.mark.parametrize("reported", [pytest.param(MISSING_MODEL, id="missing-field"),
                                     None, "", jev.JEV_MODEL, FALLBACK + " ",
                                     False, 116, [FALLBACK], {"name": FALLBACK}])
def test_unverified_fallback_model_is_never_cached(route_env, tmp_path, monkeypatch, reported):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    calls = []

    def opener(request, timeout):
        calls.append(json.loads(request.data)["model"])
        return response(reported)

    source = tmp_path / "source.md"
    source.write_bytes(note())
    index = tmp_path / "index.json"
    outcome = classify.classify_if_needed(source, index, provider=jev.DeciderFirstProvider(opener=opener))

    assert calls == [FALLBACK]
    assert outcome.provider_calls == 1
    assert outcome.action == "failed" and outcome.error.startswith("JevModelError:")
    entry = json.loads(index.read_bytes())["entries"][VID]
    assert entry["stale"] is True and entry["cache_key"] is None
    assert entry["model"] != FALLBACK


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
    assert report["calls"] == len(sent)
    if consumed == 7:
        assert sent == [(DECIDER, 10.0), (FALLBACK, 3.0)]
        assert report["ok"] == 1 and fake_drive.entries()[VID]["model"] == FALLBACK
    else:
        assert sent == [(DECIDER, 10.0)]
        assert report["ok"] == 0 and fake_drive.entries()[VID]["stale"] is True


@pytest.mark.parametrize("route,stage", [
    ("decider", "open"), ("decider", "read"), ("decider", "429-read"), ("decider", "close"),
    ("fallback", "open"), ("fallback", "read"), ("rollback", "read"),
])
def test_slow_exchange_leaves_time_to_write_completed_classifications(route_env, fake_drive, monkeypatch, route, stage):
    if route == "fallback":
        monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.setenv("P03_DECIDER_DAILY_LIMIT", "10")
    started, release, closed = Event(), Event(), Event()
    sent = []

    def stall():
        started.set()
        release.wait(1.5)

    class SlowResponse(io.BytesIO):
        def read(self):
            if stage in {"read", "429-read"}:
                stall()  # A blocking read waiting for the full body/EOF.
            return super().read()

        def close(self):
            if stage == "close":
                stall()
            super().close()
            closed.set()

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        sent.append(model)
        if len(sent) == 1:
            return response(model)
        if stage == "open":
            stall()
        if stage == "429-read":
            raise urllib.error.HTTPError(request.full_url, 429, "", {}, SlowResponse(b"free-models-per-day"))
        return SlowResponse(response(model).getvalue())

    wall_clock = iter([1797552000, 1797552003]).__next__
    provider = (jev.JevProvider(opener=opener) if route == "rollback" else
                jev.DeciderFirstProvider(opener=opener, clock=wall_clock))
    second = "ABCDEFGHIJK"
    start = time.monotonic()
    try:
        report = drive._run(fake_drive, [("first", "first.md", note()), ("second", "second.md", note(second))],
                            provider=provider, deadline=start + 1.0, classify_deadline=start + 0.3)
    finally:
        release.set()

    assert started.is_set() and closed.wait(1)
    assert report["calls"] == 2 and report["ok"] == 1 and provider.usage["requests"] == 1
    expected = {"decider": DECIDER, "fallback": FALLBACK, "rollback": jev.JEV_MODEL}[route]
    assert sent == [expected, expected]
    entries = fake_drive.entries()
    assert entries[VID]["model"] == expected and entries[VID]["cache_key"]
    assert entries[second]["stale"] and entries[second]["cache_key"] is None
    if route == "decider":
        assert json.loads(route_env.read_bytes())["used"] == 2
        assert not json.loads(route_env.read_bytes())["exhausted"]


def test_decider_request_timeout_allows_fallback_without_phase_deadline(route_env, monkeypatch):
    monkeypatch.setattr(jev, "DEFAULT_TIMEOUT", 0.2)
    release, closed = Event(), Event()
    requests = []

    class SlowResponse(io.BytesIO):
        def read(self):
            if not release.wait(1):
                pytest.fail("the classification waited for the entire Decider response")
            return super().read()

        def close(self):
            super().close()
            closed.set()

    def opener(request, timeout):
        model = json.loads(request.data)["model"]
        if model == DECIDER:
            return SlowResponse(response(model).getvalue())
        return response(model)

    provider = jev.DeciderFirstProvider(opener=opener)
    try:
        details = provider.classify_detail("source", on_request=lambda: requests.append(True))[2]
    finally:
        release.set()

    assert closed.wait(1)
    assert details["model"] == FALLBACK and details["fallback_reason"] == "decider error: JevTimeoutError"
    assert len(requests) == 2 and provider.usage["requests"] == 1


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
