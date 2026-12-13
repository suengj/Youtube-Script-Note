from __future__ import annotations

import sys
from itertools import chain, repeat
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import main  # noqa: E402
import processed_video_registry as pvr  # noqa: E402


class _Writer:
    def __init__(self, **kwargs):
        self.output_df = kwargs["output_df"]

    def get_output_df(self):
        return self.output_df

    def get_crawl_queue_df(self):
        return None


class _Claims:
    def __init__(self, *_args):
        pass

    def recover_all_stale(self):
        return []


class _InventorySink:
    def __init__(self):
        self.records = []

    def write_inventory(self, record, *, start=False, **_kwargs):
        self.records.append((record, start))
        return {"inventory_revision": len(self.records)}


@pytest.fixture
def budget_run(tmp_path, monkeypatch):
    data, base, md = (tmp_path / name for name in ("data", "base", "md"))
    data.mkdir()
    base.mkdir()
    md.mkdir()
    (data / "input_df.csv").write_text(
        "date,url,category\n2026-10-01,https://youtu.be/abcdefghijk,manual\n"
        "2026-10-01,https://youtu.be/lmnopqrstuv,manual\n",
        encoding="utf-8",
    )
    pvr.write_registry(pd.DataFrame(columns=pvr.REGISTRY_COLUMNS), pvr.registry_path(data))
    sink = _InventorySink()
    cleanup_calls = []
    monkeypatch.setattr(main, "initialize_clients", lambda _config: (None, None, None))
    monkeypatch.setattr(main, "create_transcript_preprocessor", lambda *_args: object())
    monkeypatch.setattr(main, "SharedStateWriter", _Writer)
    monkeypatch.setattr(main, "ClaimManager", _Claims)
    monkeypatch.setattr(main.processed_video_registry, "read_sheet_marked_ids", lambda: set())
    monkeypatch.setattr(main.channel_crawl, "load_channel_df", lambda _root: [])
    monkeypatch.setattr(main, "_run_batch_cleanup", lambda *args, **kwargs: cleanup_calls.append(args))
    monkeypatch.setattr(main, "process_single_video", lambda **_kwargs: pytest.fail("picked a video"))
    monkeypatch.setenv("P03_DRIVE_BACKEND", "api")
    monkeypatch.setenv("P03_DRIVE_SYNC_ENABLED", "0")
    monkeypatch.setenv("P03_RUN_BUDGET_MIN", "1")
    monkeypatch.setenv("P03_MANUAL_SINCE", "2026-10-01")
    config = {
        "BASE_PATH": str(base), "DATA_ROOT": str(data), "WORK_PATH": str(base),
        "HF_HOME": str(tmp_path / "hf"), "OUTPUT_MD_PATH": str(md),
        "CHANNEL_CRAWL": False, "VIDEO_WORKERS": 1, "DRIVE_API_SINK": sink,
        "MIN_WAIT_BETWEEN_VIDEOS": 0, "MAX_WAIT_BETWEEN_VIDEOS": 0,
        "EXTENDED_WAIT_INTERVAL": 100, "EXTENDED_WAIT_DURATION": 0,
        "MAX_CONSECUTIVE_FAILURES": 2, "FAILURE_WAIT_MULTIPLIER": 1,
        "CRAWL_QUEUE_MAX_RETRIES": 2,
    }
    return config, sink, cleanup_calls


def test_over_budget_picks_no_new_video_and_logs_remaining(budget_run, monkeypatch, caplog):
    config, _sink, _cleanup_calls = budget_run
    ticks = chain((0.0,), repeat(61.0))
    monkeypatch.setattr(main.time, "monotonic", lambda: next(ticks))

    main.process_videos(config)

    lines = [record.message for record in caplog.records if record.message.startswith("budget reached:")]
    assert lines == ["budget reached: processed 0, remaining 2"]


def test_budget_stop_runs_end_phase_and_finalizes_inventory(budget_run, monkeypatch):
    config, sink, cleanup_calls = budget_run
    ticks = chain((0.0,), repeat(61.0))
    monkeypatch.setattr(main.time, "monotonic", lambda: next(ticks))

    main.process_videos(config)

    assert cleanup_calls
    assert sink.records[-1][0]["batch_completed"] is True
    assert sink.records[-1][1] is False


def test_under_budget_sequential_run_tracks_zero_based_remaining(budget_run, monkeypatch):
    from pipeline_models import VideoProcessResult

    config, _sink, _cleanup_calls = budget_run
    remaining_values = []

    class _ProgressBar:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def set_description(self, *_args):
            pass

        def set_postfix(self, values):
            remaining_values.append(values["Remaining"])

        def update(self, *_args):
            pass

    monkeypatch.setattr(main, "tqdm", _ProgressBar)
    monkeypatch.setattr(main.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(_Writer, "apply", lambda *_args, **_kwargs: None, raising=False)
    monkeypatch.setattr(_Claims, "try_claim", lambda *_args, **_kwargs: True, raising=False)
    monkeypatch.setattr(_Claims, "release", lambda *_args: None, raising=False)
    monkeypatch.setattr(
        main,
        "process_single_video",
        lambda **kwargs: VideoProcessResult(
            video_id=kwargs["v_url"].rsplit("/", 1)[-1],
            source_url=kwargs["v_url"],
            status="download_failed",
            retryable=True,
            error_message="temporary download failure",
        ),
    )

    main.process_videos(config)

    assert remaining_values == [1, 0]


def test_active_backoff_cannot_claim_work_past_batch_budget(budget_run, monkeypatch, caplog):
    config, sink, cleanup_calls = budget_run
    monkeypatch.setattr(main.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(main.DownloadAdmissionLimiter, "remaining_extended_block", lambda self: 90.0)
    monkeypatch.setattr(_Claims, "try_claim", lambda *_args, **_kwargs: pytest.fail("claimed deferred video"),
                        raising=False)

    main.process_videos(config)

    assert cleanup_calls
    record, starting = sink.records[-1]
    assert not starting
    assert record["batch_completed"] is True
    assert "run_budget_reached" in record["incomplete_reason"]
    assert record["source_counts"]["unresolved"] >= 2
    assert "budget reached: processed 0, remaining 2" in caplog.text


def test_post_video_backoff_does_not_sleep_past_batch_budget(budget_run, monkeypatch):
    from pipeline_models import VideoProcessResult

    config, sink, _ = budget_run
    config.update(MIN_WAIT_BETWEEN_VIDEOS=90, MAX_WAIT_BETWEEN_VIDEOS=90)
    now = [0.0]
    sleep_calls = []
    attempted = []

    def sleep(duration):
        sleep_calls.append(duration)
        now[0] += duration

    def attempt(**kwargs):
        url = kwargs["v_url"]
        attempted.append(url)
        return VideoProcessResult(
            video_id=url.rsplit("/", 1)[-1], source_url=url,
            status="download_failed", retryable=True, error_message="HTTP Error 429",
        )

    monkeypatch.setattr(main.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(main.time, "sleep", sleep)
    monkeypatch.setattr(_Writer, "apply", lambda *_args, **_kwargs: None, raising=False)
    monkeypatch.setattr(_Claims, "try_claim", lambda *_args, **_kwargs: True, raising=False)
    monkeypatch.setattr(_Claims, "release", lambda *_args: None, raising=False)
    monkeypatch.setattr(main, "process_single_video", attempt)

    main.process_videos(config)

    assert len(attempted) == 1
    assert sleep_calls == [60.0]
    assert "run_budget_reached" in sink.records[-1][0]["incomplete_reason"]
