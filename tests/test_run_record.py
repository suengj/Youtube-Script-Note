"""SUE-2752: the machine-readable result of a batch."""
import json
import os

import pandas as pd
import pytest

import main
from pipeline_models import VideoProcessResult
from run_record import RunRecord
from tests.test_run_budget_min import _Claims, _Writer, budget_run  # noqa: F401 (fixture)


def _last(root):
    return json.loads((root / "run_records" / "last-run.json").read_text(encoding="utf-8"))


def _started(root):
    record = RunRecord(root)
    record.start()
    return record


def test_full_success_and_its_cost(tmp_path):
    usage = tmp_path / "logs" / "llm_usage.jsonl"
    usage.parent.mkdir()
    usage.write_text('{"est_cost_usd": 9}\n')
    record = _started(tmp_path)
    assert _last(tmp_path)["status"] == "running"
    record.admit(["a", "b"], {"b"})
    record.handled("a", "id-a", "success")
    with usage.open("a") as handle:
        handle.write('{"est_cost_usd": 0.002}\n{"est_cost_usd": 0.003}\n{"est_cost_usd": null}\n')
    record.handled("b", "id-b", "already_existed")
    record.waiting(7)
    record.finish()
    record.close()
    last = _last(tmp_path)
    assert (last["status"], last["cost_usd"], last["cost_unpriced_calls"]) == ("ok", 0.005, 1)
    assert last["counts"] == {"new": 1, "retries": 1, "succeeded": 1, "failed": 0, "skipped": 1, "left_over": 0,
                              "waiting": 7}
    assert last["videos"] == {"id-a": "success", "id-b": "already_existed"}
    assert last["started_at"] <= last["finished_at"]
    assert json.loads((tmp_path / "run_records" / f"{record.run_id}.json").read_text()) == last
    assert not [name for name in os.listdir(tmp_path / "run_records") if name.endswith(".tmp")]


@pytest.mark.parametrize("change", [
    lambda r: r.admit(["never reached"]), lambda r: r.left_over("manual_run_cap", 1),
    lambda r: r.handled("a", "id", "download_failed"), lambda r: r.warn("sheet_import_failed")])
def test_anything_missing_is_not_full_success(tmp_path, change):
    record = _started(tmp_path)
    change(record)
    record.finish()
    assert _last(tmp_path)["status"] == "incomplete"


def test_failure_keeps_the_counts_and_hides_secrets(tmp_path):
    record = _started(tmp_path)
    record.admit(["a", "b"])
    record.handled("a", "id-a", "success")
    record.fail("HttpError: https://x/videos?key=SECRETVALUE&part=id")
    record.finish()
    last = _last(tmp_path)
    assert last["status"] == "failed" and "SECRETVALUE" not in json.dumps(last)
    assert last["counts"]["succeeded"] == 1 and last["left_over_by_reason"] == {"run_failed": 1}


def test_a_killed_batch_is_closed_by_the_next_one(tmp_path):
    killed = _started(tmp_path)
    path = tmp_path / "run_records" / "last-run.json"
    path.write_text(json.dumps({**killed.record, "pid": os.getppid()}))  # its pid now belongs to someone else
    record = _started(tmp_path)
    old = json.loads((tmp_path / "run_records" / f"{killed.run_id}.json").read_text())
    assert old["status"] == "failed" and "killed" in old["reason"]
    assert _last(tmp_path)["run_id"] == record.run_id


def test_a_batch_that_finds_the_lock_taken_leaves_the_running_record(tmp_path):
    running = _started(tmp_path)
    path = tmp_path / "run_records" / "last-run.json"
    path.write_text(json.dumps({**running.record, "pid": os.getppid()}))
    second = RunRecord(tmp_path)
    second.skip("another batch holds the run lock")
    assert _last(tmp_path)["run_id"] == running.run_id
    assert json.loads((path.parent / f"{second.run_id}.json").read_text())["status"] == "skipped"


def test_recording_problems_never_stop_the_batch(tmp_path):
    (tmp_path / "run_records").write_text("not a directory")
    _started(tmp_path).finish()
    RunRecord(tmp_path / "missing").start()
    RunRecord().start()
    assert not (tmp_path / "missing").exists()


@pytest.fixture
def batch(budget_run, monkeypatch, tmp_path):  # noqa: F811
    """A batch with one new channel video, two manual videos and three retries."""
    config, sink, _ = budget_run
    config.update(CHANNEL_CRAWL=True, _RUN_RECORD=RunRecord(config["DATA_ROOT"]))
    rows = [{"url": f"https://youtu.be/{vid}", "video_id": vid, "is_retry": vid.startswith("retry"),
             "last_error": "NO_AUTO_CAPTION" if vid == "retry000001" else "x"}
            for vid in ("newvideo001", "retry000001", "retry000002", "retry000003")]
    seen, clock, results = [], [0.0], {}

    def build(_root, _config, _output, discovery_report=None, **_kwargs):
        discovery_report.update(complete=True, discovery_complete=True, retry_schedule={"due": 5, "waiting": 9})
        return None, pd.DataFrame(rows), []

    def process(**kwargs):
        vid = kwargs["v_url"].rsplit("/", 1)[-1].rsplit("=", 1)[-1]
        seen.append((vid, kwargs["config"]["caption_recheck"]))
        clock[0] += config.get("SECONDS_PER_VIDEO", 0)
        return VideoProcessResult(video_id=vid, source_url=kwargs["v_url"], status=results.get(vid, "success"), error_message=results.get(vid),
                                  metadata_updates={"drive_verified": True})

    pd.DataFrame(columns=["v_id", "status", "url", "date"]).to_csv(tmp_path / "data" / "output_df_new.csv", index=False)
    monkeypatch.setattr(main.channel_crawl, "build_queue_and_get_candidates", build)
    monkeypatch.setattr(main.channel_crawl, "inventory_cutoff_snapshot", lambda *_: {})
    monkeypatch.setattr(main.channel_crawl, "update_channel_last_processed_from_queue", lambda *_, **__: None)
    monkeypatch.setattr(main, "process_single_video", process)
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(_Writer, "apply", lambda *_: None, raising=False)
    monkeypatch.setattr(_Claims, "try_claim", lambda *_, **__: True, raising=False)
    monkeypatch.setattr(_Claims, "release", lambda *_: None, raising=False)
    monkeypatch.setenv("P03_RUN_BUDGET_MIN", "100")

    def run():
        config["_RUN_RECORD"].start()
        main.process_videos(config)
        config["_RUN_RECORD"].finish()
        return [vid for vid, _ in seen], _last(tmp_path / "data")

    run.config, run.results, run.seen = config, results, seen
    return run


def test_retries_run_after_new_and_manual_videos(batch):
    order, last = batch()
    assert order[0] == "newvideo001" and set(order[1:3]) == {"abcdefghijk", "lmnopqrstuv"}
    assert order[3:] == ["retry000001", "retry000002", "retry000003"]
    assert [recheck for _, recheck in batch.seen] == [False, False, False, True, False, False]
    assert last["counts"] == {"new": 3, "retries": 3, "succeeded": 6, "failed": 0, "skipped": 0, "left_over": 2,
                              "waiting": 9}
    assert last["left_over_by_reason"] == {"retry_run_cap": 2}


def test_retries_do_not_start_when_little_time_is_left(batch):
    batch.config["SECONDS_PER_VIDEO"] = 23 * 60  # 92 minutes after four videos, 8 left
    order, last = batch()
    assert order[3:] == ["retry000001"]
    assert last["status"] == "incomplete"
    assert last["left_over_by_reason"] == {"retry_run_cap": 2, "retry_time_reserve": 2}


def test_retries_do_not_continue_into_a_refusal_streak(batch):
    batch.results.update(abcdefghijk="SOURCE_UNAVAILABLE", lmnopqrstuv="SOURCE_UNAVAILABLE")
    order, last = batch()
    assert len(order) == 3
    assert last["counts"]["failed"] == 2 and last["failed_by_status"] == {"SOURCE_UNAVAILABLE": 2}
    assert last["left_over_by_reason"]["consecutive_failures"] == 3


def test_time_running_out_on_new_videos_is_visible(batch):
    batch.config["SECONDS_PER_VIDEO"] = 101 * 60
    order, last = batch()
    assert order == ["newvideo001"]
    assert last["status"] == "incomplete" and last["left_over_by_reason"]["run_budget"] == 5


def test_a_failed_discovery_is_a_failed_run(batch, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("quota")
    monkeypatch.setattr(main.channel_crawl, "build_queue_and_get_candidates", broken)
    order, last = batch()
    assert order == [] and last["status"] == "failed" and last["stage"] == "discovery"
    assert "quota" in last["reason"] and "channel_discovery_incomplete" in last["warnings"]


def _run_main(monkeypatch, tmp_path, process, acquired=True):
    class _Lock:
        def release(self):
            pass
    config = {"DATA_ROOT": str(tmp_path), "BASE_PATH": str(tmp_path), "CHANNEL_CRAWL": True}
    monkeypatch.setattr(main, "load_config", lambda: config)
    monkeypatch.setattr(main, "apply_work_path_scratch_env", lambda: None)
    monkeypatch.setattr(main.run_lock, "acquire_run_lock", lambda *_: (acquired, _Lock() if acquired else None, "busy"))
    monkeypatch.setattr(main, "process_videos", process)
    monkeypatch.setenv("P03_STATE_BACKUP", "0")
    monkeypatch.setenv("P03_DRIVE_BACKEND", "desktop")  # no Drive calls after the batch
    main.main([])


def test_main_records_success_failure_and_a_busy_lock(tmp_path, monkeypatch):
    _run_main(monkeypatch, tmp_path, lambda _config: None)
    assert _last(tmp_path)["status"] == "ok"

    def crash(_config):
        raise RuntimeError("boom")
    with pytest.raises(SystemExit) as stopped:
        _run_main(monkeypatch, tmp_path, crash)
    assert stopped.value.code == 1
    assert (_last(tmp_path)["status"], _last(tmp_path)["reason"]) == ("failed", "RuntimeError: boom")
    _run_main(monkeypatch, tmp_path, crash, acquired=False)
    assert _last(tmp_path)["status"] == "skipped"
