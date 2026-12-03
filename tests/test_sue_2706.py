import importlib
import logging
from pathlib import Path

import pandas as pd

import channel_crawl as cc
from scripts import note_catalog_utils


def test_resolve_paths_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(note_catalog_utils, "load_dotenv_project", lambda: None)
    monkeypatch.setenv("BASE_PATH", str(tmp_path))
    monkeypatch.delenv("WORK_PATH", raising=False)
    monkeypatch.delenv("OUTPUT_MD_PATH", raising=False)
    assert note_catalog_utils.resolve_paths()[3] == str(tmp_path / "output_md")
    monkeypatch.setenv("OUTPUT_MD_PATH", str(tmp_path / "env_md"))
    assert note_catalog_utils.resolve_paths()[3] == str(tmp_path / "env_md")
    assert note_catalog_utils.resolve_paths(md_path=str(tmp_path / "arg_md"))[3] == str(tmp_path / "arg_md")


def test_run_does_not_build_local_digest():
    source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "build_daily_digest" not in source
    assert callable(importlib.import_module("scripts.build_daily_digest").build_digest)


def test_crawl_filter_reason_counts(tmp_path, monkeypatch, caplog):
    cid = "UC" + "a" * 22
    cc.save_channel_df(str(tmp_path), [{
        "channel_url": f"https://www.youtube.com/channel/{cid}",
        "channel_name": "Channel", "channel_id": cid,
        "last_processed_published_at": "2026-10-20T00:00:00Z",
    }])
    queue_row = {column: "" for column in cc.CRAWL_QUEUE_COLUMNS}
    queue_row.update(video_id="queued00001", status="queued", retry_count=0)
    cc.save_crawl_queue_df(str(tmp_path), pd.DataFrame([queue_row]))
    def entry(vid, date="2026-10-22T00:00:00Z"):
        return {"video_id": vid, "published_at": date, "url": "https://youtu.be/" + vid}
    entries = [entry("newvideo001"), entry("newvideo001"),
               entry("oldvideo001", "2026-10-19T00:00:00Z"),
               entry("donevideo01"), entry("queued00001"), entry("bad"),
               entry("invalid0001", "bad-date")]
    monkeypatch.setattr(cc, "fetch_channel_via_api", lambda *args, **kwargs: (entries, "Channel", ""))
    monkeypatch.delenv("P03_CHANNEL_REQUEUE_UNPUBLISHED", raising=False)
    monkeypatch.delenv("P03_CHANNEL_EMPTY_CURSOR_BACKFILL", raising=False)
    output = pd.DataFrame([{"v_id": "donevideo01", "status": "success"}])
    with caplog.at_level(logging.INFO, logger=cc.logger.name):
        queue, _, _ = cc.build_queue_and_get_candidates(
            str(tmp_path), {"YOUTUBE_API_KEY": "fixture", "FILTERING_SHORTS_MINUTES": 0}, output,
        )
    counts = "fetched=7 new=1 cursor_filtered=1 already_done=1 in_queue=1 invalid=3"
    assert f"channel_crawl:   filter_reasons cid={cid} {counts}" in caplog.text
    assert f"channel_crawl: filter_reasons_total {counts}" in caplog.text
    assert set(queue["video_id"]) == {"newvideo001", "queued00001"}
