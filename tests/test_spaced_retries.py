"""SUE-2752: caption rechecks, spaced retries and the bounded backlog."""
from datetime import datetime, timedelta

import pandas as pd
import pytest

import channel_crawl as cc
import config as p03_config
import main
from job_workspace import VideoJobWorkspace, cleanup_stale_jobs

NOW = datetime(2026, 12, 23, 4, 0, 0)
MAX = 4


def _queue(*rows):
    frame = []
    for number, updates in enumerate(rows):
        row = {column: "" for column in cc.CRAWL_QUEUE_COLUMNS}
        row.update(video_id=f"video{number:06d}", url=f"https://youtu.be/video{number:06d}", status="queued",
                   retry_count=0, published_at="2026-12-01T00:00:00Z", discovered_at="2026-12-01T00:00:00Z")
        row.update(updates)
        frame.append(row)
    return pd.DataFrame(frame)


def _ids(frame):
    return frame["video_id"].tolist()


def _due(queue):
    return cc._parse_iso_date(queue.iloc[0]["next_retry_at"])


def _fail(queue, status="download_failed", message="network error", now=NOW):
    return cc.apply_result_to_queue(queue, "video000000", status, message, now)


def test_failures_wait_6_24_72_hours_and_then_stop():
    queue, now = _queue({}), NOW
    for hours in (6, 24, 72):
        queue = _fail(queue, now=now)
        assert _due(queue) == now + timedelta(hours=hours)
        assert not len(cc.select_process_candidates(queue, MAX, now=_due(queue) - timedelta(minutes=1)))
        now = _due(queue)
        assert _ids(cc.select_process_candidates(queue, MAX, now=now)) == ["video000000"]
    queue = _fail(queue, now=now)
    assert queue.iloc[0][["terminal_reason", "next_retry_at", "retry_count"]].tolist() == ["retry_exhausted", "", 4]
    assert not len(cc.select_process_candidates(queue, MAX, now=now + timedelta(days=99)))


def test_a_failure_after_a_paid_call_is_tried_only_twice():
    queue = _fail(_queue({}), "api_error", "BadRequestError")
    assert queue.iloc[0]["terminal_reason"] == ""
    assert _fail(queue, "api_error", "BadRequestError").iloc[0]["terminal_reason"] == "retry_exhausted"


@pytest.mark.parametrize("message, reason", [
    ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", "private"),
    ("Join this channel to get access to members-only content like this video", "members_only"),
    ("This video is available to this channel’s members on level: Gold", "members_only"),
    ("This video has been removed by the uploader", "removed"),
    ("This video is no longer available because the account has been terminated", "removed"),
])
def test_permanent_reasons_are_final_at_once(message, reason):
    queue = _fail(_queue({}), "SOURCE_UNAVAILABLE", message)
    assert queue.iloc[0]["terminal_reason"] == reason
    assert not len(cc.select_process_candidates(queue, MAX, now=NOW + timedelta(days=99)))
    done = _fail(_queue({}), "video_unavailable", message)
    assert done.iloc[0][["status", "terminal_reason"]].tolist() == ["done", reason]


@pytest.mark.parametrize("message", [
    "Sign in to confirm you're not a bot", "HTTP Error 429", "Premieres in 5 hours", None, float("nan"), ""])
def test_temporary_reasons_are_not_permanent(message):
    assert cc.permanent_failure_reason(message, "download_failed") == ""


@pytest.mark.parametrize("status", ["api_error", "manual_review", "file_error", "mlx_error", "error"])
def test_the_same_words_about_a_model_or_a_file_are_not_about_the_video(status):
    assert _fail(_queue({}), status, "This model is no longer available").iloc[0]["terminal_reason"] == ""
    assert _fail(_queue({}), status, "input_too_long: 9; manual review required").iloc[0][
        "terminal_reason"] == "input_too_long"
    old = _queue({"status": "failed", "retry_count": 2, "last_error": "This model is no longer available"})
    assert not cc.schedule_unspaced_retries(old, _output(("video000000", status)), MAX, NOW).iloc[0]["terminal_reason"]


@pytest.mark.parametrize("age_hours, wait_hours", [(1, 47), (30, 24), (400, 24), (-200, 72)])
def test_first_caption_recheck_is_48_to_72_hours_after_upload_and_a_day_after_the_check(age_hours, wait_hours):
    published = (NOW - timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queue = _fail(_queue({"published_at": published}), "NO_AUTO_CAPTION", "none")
    assert _due(queue) == NOW + timedelta(hours=wait_hours)
    assert queue.iloc[0][["status", "last_error", "caption_checks", "retry_count"]].tolist() == [
        "failed", "NO_AUTO_CAPTION", "1", 0]


def test_captions_get_two_later_checks_and_a_recorded_end():
    queue, now = _fail(_queue({}), "NO_AUTO_CAPTION"), NOW
    for _ in range(2):
        assert queue.iloc[0]["terminal_reason"] == ""
        assert _due(queue) - now >= timedelta(hours=24)
        now = _due(queue)
        assert _ids(cc.select_process_candidates(queue, MAX, now=now)) == ["video000000"]
        queue = _fail(queue, "NO_AUTO_CAPTION", now=now)
    assert queue.iloc[0][["status", "terminal_reason", "caption_checks"]].tolist() == ["failed", "no_auto_caption", "3"]
    assert not len(cc.select_process_candidates(queue, MAX, now=now + timedelta(days=99)))


def test_success_clears_the_schedule():
    queue = _fail(_fail(_queue({}), "NO_AUTO_CAPTION"), "success", None)
    assert queue.iloc[0][["status", "next_retry_at", "terminal_reason", "last_error"]].tolist() == ["done", "", "", ""]


def test_new_videos_come_first_and_retries_are_capped_newest_first():
    rows = [{"status": "failed", "retry_count": 1, "last_error": "x", "published_at": f"2026-11-{day:02d}T00:00:00Z"}
            for day in range(1, 6)]
    queue = _queue(*rows, {"published_at": "2026-12-20T00:00:00Z"}, {"published_at": "2026-12-19T00:00:00Z"})
    picked = cc.select_process_candidates(queue, MAX, now=NOW, retry_cap=2)
    assert _ids(picked) == ["video000006", "video000005", "video000004", "video000003"]
    assert picked["is_retry"].tolist() == [False, False, True, True]
    assert cc.retry_schedule_counts(queue, MAX, NOW) == {"due": 5, "waiting": 0}


def test_an_explicit_video_ignores_the_wait_but_not_a_terminal_reason():
    queue = _fail(_queue({}))
    assert _ids(cc.select_process_candidates(queue, MAX, now=NOW, retry_cap=0, only_video_id="video000000"))
    queue = _fail(_queue({}), "SOURCE_UNAVAILABLE", "Private video")
    assert not len(cc.select_process_candidates(queue, MAX, now=NOW, only_video_id="video000000"))


def _output(*pairs):
    return pd.DataFrame(pairs, columns=["v_id", "status"])


def test_videos_dropped_after_one_caption_check_become_eligible_once_and_stay():
    old = {"status": "done", "retry_count": 1, "last_attempted_at": "2026-12-10T00:00:00Z", "done_at": "x"}
    queue = _queue(old, old, old, old)
    output = _output(("video000000", "NO_AUTO_CAPTION"), ("video000000", "already_existed"),
                     ("video000001", "NO_AUTO_CAPTION"), ("video000001", "success"),
                     ("video000001", "already_existed"), ("video000002", "already_existed"))
    queue = cc.schedule_unspaced_retries(queue, output, MAX, NOW)
    assert queue["status"].tolist() == ["failed", "done", "done", "done"]
    again = cc.schedule_unspaced_retries(queue, output, MAX, NOW + timedelta(days=1))
    pd.testing.assert_frame_equal(again, queue)
    # The old "already_existed" row must not close it again before the check.
    reconciled = cc.reconcile_queue_with_output_df(queue, output)
    assert _ids(cc.select_process_candidates(reconciled, MAX, now=NOW)) == ["video000000"]
    found = pd.concat([output, _output(("video000000", "success"))], ignore_index=True)
    assert cc.reconcile_queue_with_output_df(queue, found).iloc[0]["status"] == "done"


def test_exhausted_failures_get_exactly_one_more_attempt():
    queue = _queue({"status": "failed", "retry_count": 2, "last_error": "YouTube refused caption access",
                    "last_attempted_at": "2026-12-10T00:00:00Z"},
                   {"status": "failed", "retry_count": 2, "last_error": "Private video"},
                   {"status": "failed", "retry_count": 1, "last_error": "x", "last_attempted_at": "2026-12-23T03:00:00Z"})
    queue = cc.schedule_unspaced_retries(queue, _output(("video000001", "SOURCE_UNAVAILABLE")), MAX, NOW)
    assert queue["terminal_reason"].tolist() == ["", "private", ""]
    assert _ids(cc.select_process_candidates(queue, MAX, now=NOW)) == ["video000000"]
    queue = _fail(queue)
    assert queue.iloc[0]["terminal_reason"] == "retry_exhausted"
    again = cc.schedule_unspaced_retries(queue, None, MAX, NOW + timedelta(days=30))
    assert not again.iloc[0]["next_retry_at"]
    assert _ids(cc.select_process_candidates(again, MAX, now=NOW + timedelta(days=30))) == ["video000002"]


def test_state_survives_disk_and_queue_files_without_the_new_columns_load(tmp_path):
    queue = _fail(_fail(_queue({}, {}), "NO_AUTO_CAPTION"), "NO_AUTO_CAPTION", now=NOW + timedelta(days=3))
    cc.save_crawl_queue_df(str(tmp_path), queue)
    loaded = cc.load_crawl_queue_df(str(tmp_path))
    assert loaded[list(cc.RETRY_STATE_COLUMNS)].values.tolist() == queue[list(cc.RETRY_STATE_COLUMNS)].values.tolist()
    path = tmp_path / cc.CRAWL_QUEUE_FILENAME
    pd.read_csv(path).drop(columns=list(cc.RETRY_STATE_COLUMNS)).to_csv(path, index=False)
    loaded = cc.load_crawl_queue_df(str(tmp_path))
    assert loaded[list(cc.RETRY_STATE_COLUMNS)].values.tolist() == [["", "", ""]] * 2


@pytest.mark.parametrize("recheck, history, downloads", [
    (True, ["NO_AUTO_CAPTION", "already_existed"], 1),
    (True, ["NO_AUTO_CAPTION", "success", "already_existed"], 0),
    (False, ["NO_AUTO_CAPTION", "already_existed"], 0),
])
def test_a_caption_recheck_reaches_youtube_again_unless_it_already_succeeded(
        tmp_path, monkeypatch, recheck, history, downloads):
    calls = []
    monkeypatch.setattr(main.stt, "yt_downloader", lambda **kwargs: calls.append(kwargs) or (
        "__NO_AUTO_CAPTION__", None, "video000000", None, None, None, None, None, None, "", ""))
    output = pd.DataFrame({"v_id": "video000000", "url": "u", "status": history})
    result = main.process_single_video(
        v_url="https://youtu.be/video000000", openai_client=None, main_llm=None, output_df=output,
        config={"caption_recheck": recheck, "WORK_PATH": str(tmp_path), "BASE_PATH": str(tmp_path),
                "DATA_ROOT": str(tmp_path), "TRANSCRIPT_CACHE_ENABLED": False},
        base_path=str(tmp_path), audio_path=str(tmp_path), output_full_path=str(tmp_path),
        output_smm_path=str(tmp_path), output_md_path=str(tmp_path), prompt_log_path=str(tmp_path),
        hf_path=str(tmp_path))
    assert len(calls) == downloads
    assert result.status == ("NO_AUTO_CAPTION" if downloads else "already_existed")


def test_a_paid_summary_outlives_the_longest_retry_gap(tmp_path):
    import os
    paid, plain, ancient = (VideoJobWorkspace(str(tmp_path), name) for name in ("paid", "plain", "ancient"))
    for job, days in ((paid, 5), (plain, 5), (ancient, 20)):
        job.ensure()
        if job is not plain:
            open(job.generation_cache_path(), "w").close()
        stamp = datetime.now().timestamp() - days * 86400
        os.utime(job.root, (stamp, stamp))
    cleanup_stale_jobs(str(tmp_path), max_age_sec=6 * 3600)
    assert [os.path.isdir(job.root) for job in (paid, plain, ancient)] == [True, False, False]


@pytest.fixture
def discovery(tmp_path, monkeypatch):
    """The real queue build with the real config; only the YouTube API is replaced."""
    channel = "UC" + "a" * 22
    pd.DataFrame([{**dict.fromkeys(cc.CHANNEL_DF_COLUMNS, ""), "channel_url": "https://youtube.test/a",
                   "channel_id": channel, "uploads_playlist_id": "UU" + "a" * 22,
                   "last_discovered_published_at": "2026-12-01T00:00:00Z"}]).to_csv(
        tmp_path / cc.CHANNEL_DF_FILENAME, index=False, encoding="utf-8-sig")
    monkeypatch.setattr(cc, "fetch_channel_via_api", lambda _key, _cid, uploads_id=None, **_: ([], "", uploads_id))

    def build(queue, output=None, **overrides):
        cc.save_crawl_queue_df(str(tmp_path), queue.assign(channel_id=channel))
        report = {}
        config = {**p03_config.get_config_dict(), "CHANNEL_CRAWL": True, "YOUTUBE_API_KEY": "synthetic", **overrides}
        _queue_after, candidates, _shorts = cc.build_queue_and_get_candidates(
            str(tmp_path), config, output if output is not None else _output(), discovery_report=report)
        return candidates, report
    return build


def _failed(count, retries=1, **updates):
    return [{"status": "failed", "retry_count": retries, "last_error": "x",
             "next_retry_at": "2026-12-02T00:00:00Z", **updates}] * count


def test_a_batch_schedules_the_old_backlog(discovery):
    old = {"last_attempted_at": "2026-12-02T00:00:00Z"}
    candidates, report = discovery(
        _queue({"status": "failed", "retry_count": 2, "last_error": "x", **old}, {"status": "done", **old}, {}),
        _output(("video000001", "NO_AUTO_CAPTION"), ("video000001", "already_existed")))
    assert sorted(_ids(candidates)) == ["video000000", "video000001", "video000002"]
    assert _ids(candidates)[0] == "video000002"
    assert report["retry_schedule"] == {"due": 2, "waiting": 0}


def test_a_batch_uses_the_configured_retry_cap(discovery):
    queue = _queue(*_failed(15))
    candidates, report = discovery(queue)
    assert len(candidates) == p03_config.RETRY_MAX_PER_RUN == 10 and report["retry_schedule"]["due"] == 15
    assert len(discovery(queue, RETRY_MAX_PER_RUN=3)[0]) == 3


def test_a_batch_allows_every_spaced_attempt(discovery):
    last = len(cc.RETRY_DELAYS_HOURS)
    candidates, _ = discovery(_queue(*_failed(1, retries=last), *_failed(1, retries=last + 1)))
    assert _ids(candidates) == ["video000000"]


def test_a_terminal_reason_is_final_in_the_inventory_scope(discovery):
    _, report = discovery(_queue(*_failed(1, next_retry_at="", terminal_reason="private"),
                                 *_failed(1, retries=0, last_error="NO_AUTO_CAPTION", caption_checks="3",
                                          next_retry_at="", terminal_reason="no_auto_caption"), *_failed(1)))
    assert report["retry_exhausted_video_ids"] == ["video000000", "video000001"]
    assert "video000002" not in report["queue_scope_outcomes"]


def test_the_reset_script_clears_the_retry_state(tmp_path, monkeypatch):
    from scripts import reset_download_failed_by_date as reset
    queue = _fail(_fail(_queue({}), "NO_AUTO_CAPTION"), "download_failed", "Private video")
    cc.save_crawl_queue_df(str(tmp_path), queue)
    pd.DataFrame([{"date": "2026-12-23", "url": "https://www.youtube.com/watch?v=video000000",
                   "v_id": "video000000", "status": "download_failed"}]).to_csv(
        tmp_path / "output_df_new.csv", index=False)
    monkeypatch.setattr("sys.argv", ["reset", "--date", "2026-12-23", "--data-root", str(tmp_path)])
    reset.main()
    loaded = cc.load_crawl_queue_df(str(tmp_path))
    assert loaded.iloc[0][["status", "retry_count", *cc.RETRY_STATE_COLUMNS]].tolist() == ["queued", 0, "", "", ""]
    assert _ids(cc.select_process_candidates(loaded, MAX, now=NOW)) == ["video000000"]
