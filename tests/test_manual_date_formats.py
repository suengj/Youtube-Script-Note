"""SUE-2752: dates people type in the sheet, and a reason for every skipped row."""
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

import manual_video_input as mvi
import processed_video_registry as pvr
from scripts import import_manual_urls_from_sheet as importer
from scripts.import_manual_urls_from_sheet import import_rows


@pytest.mark.parametrize("text", [
    "2026.11.8", "2026-11-08", "2026/11/8", "2026. 11. 8.", "2026. 11. 8", " 2026.11.08 ", "20261108",
    "2026년 11월 8일", "2026년11월8일", "2026. 11. 8 (일)", "2026-11-08 일요일", "2026-11-08T04:16:43.354Z",
    "2026-11-08T04:16:43+09:00", "2026-11-08 23:59", "2026. 11. 8 오후 3:20:11", "2026-11-08 15:20 KST",
    "２０２６．１１．８",
])
def test_unambiguous_dates_are_read_as_written(text):
    assert mvi.parse_input_date_reason(text) == (date(2026, 11, 8), "")


@pytest.mark.parametrize("text, reason", [
    ("", "date_missing"), (None, "date_missing"), (float("nan"), "date_missing"),
    ("11/8/2026", "date_ambiguous"), ("08.11.2026", "date_ambiguous"), ("26.11.8", "date_ambiguous"),
    ("11/8", "date_ambiguous"), ("11월 8일", "date_ambiguous"),
    ("2026-13-01", "date_invalid"), ("2026.2.30", "date_invalid"), ("20261340", "date_invalid"),
    ("yesterday", "date_unrecognized"), ("46334", "date_unrecognized"), ("2026-11.08", "date_unrecognized"),
    ("2026-11-08 or 09", "date_unrecognized"),
])
def test_other_dates_are_not_guessed(text, reason):
    assert mvi.parse_input_date_reason(text) == (None, reason)


def test_dates_after_tomorrow_in_kst_are_not_used():
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).date()
    assert mvi.parse_input_date_reason((today + timedelta(days=1)).isoformat())[1] == ""
    assert mvi.parse_input_date_reason((today + timedelta(days=3)).isoformat()) == (None, "date_future")
    skipped = mvi.SkippedRows("input_df")
    rows, _ = mvi.select_manual_input_rows(_frame([("https://youtu.be/aaaaaaaaaaa", "2099-01-01"),
                                                   ("https://youtu.be/bbbbbbbbbbb", "2026-11-08")]),
                                           "2026-11-01", 1, skipped=skipped)
    assert rows == ["https://youtu.be/bbbbbbbbbbb"] and skipped.counts == {"date_future": 1}


def _frame(rows):
    return pd.DataFrame(rows, columns=["url", "date"])


def test_selector_takes_the_stuck_iso_rows_and_counts_the_rest(caplog):
    frame = _frame([("https://youtu.be/aaaaaaaaaaa", "2026-11-11T04:16:43.354Z"),
                    ("https://youtu.be/bbbbbbbbbbb", "8/11/2026"), ("https://youtu.be/ccccccccccc", ""),
                    ("https://youtu.be/ddddddddddd", "??"), ("https://youtu.be/eeeeeeeeeee", "2020.1.1"),
                    ("https://youtu.be/fffffffffff", "2026.11.12"), ("https://youtu.be/ggggggggggg", "2026.11.10"),
                    ("https://youtu.be/aaaaaaaaaaa", "2026.11.11"), ("", "2026.11.11")])
    skipped = mvi.SkippedRows("input_df")
    rows, _ = mvi.select_manual_input_rows(frame, "2026-11-01", 1, exclude_ids={"fffffffffff", "ddddddddddd"},
                                           skipped=skipped)
    assert rows == ["https://youtu.be/aaaaaaaaaaa"]
    assert skipped.counts == {"date_ambiguous": 1, "date_missing": 1, "already_processed": 2, "before_cutoff": 1,
                              "duplicate_row": 1, "url_missing": 1, "over_run_cap": 1}
    lines = [r.message for r in caplog.records if r.message.startswith("Manual row skipped")]
    assert len(lines) == 2 and "row=3 video=bbbbbbbbbbb reason=date_ambiguous value='8/11/2026'" in lines[0]


def test_the_log_is_bounded_but_the_count_is_not(caplog):
    skipped = mvi.SkippedRows("input_df")
    mvi.select_manual_input_rows(_frame([(f"https://youtu.be/v{n:010d}", "?") for n in range(200)]), "2026-11-01",
                                 skipped=skipped)
    assert skipped.counts == {"date_unrecognized": 200}
    assert sum(r.message.startswith("Manual row skipped") for r in caplog.records) == skipped.MAX_LINES


def test_importer_accepts_the_same_dates_and_reports_what_it_skips(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    pvr.write_registry(pd.DataFrame(columns=pvr.REGISTRY_COLUMNS), pvr.registry_path(data))
    pd.DataFrame(columns=["date", "url", "category"]).to_csv(data / "input_df.csv", index=False)
    rows = [["Updated/Published Time/", "URL", "Source", "Download 여부"]] + [[when, url, "", ""] for when, url in (
        ("2026. 11. 8.", "https://youtu.be/aaaaaaaaaaa"), ("2026-11-10T00:00:00Z", "https://youtu.be/bbbbbbbbbbb"),
        ("11/8/2026", "https://youtu.be/ccccccccccc"), ("2020.1.1", "https://youtu.be/ddddddddddd"),
        ("2026.11.9", "https://example.com/x"), ("2026.11.9", ""), ("", ""))]
    result = import_rows(rows, data / "input_df.csv", data, since="2026-11-01", max_new=1)
    assert (result["new"], result["deferred"]) == (1, 1)
    assert result["skipped"] == {"date_ambiguous": 1, "before_cutoff": 1, "url_unsupported": 1, "url_missing": 1}
    assert pd.read_csv(data / "input_df.csv")["url"].tolist() == ["https://youtu.be/bbbbbbbbbbb"]


def test_importer_names_the_state_it_could_not_read(tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("synthetic")
    rows = [["URL", "Source", "Download 여부"]]
    assert importer.import_from_sheet(tmp_path)["error"] == "processed_registry_missing"
    assert import_rows(rows, tmp_path / "input_df.csv", tmp_path)["error"] == "processed_registry_missing"
    pvr.write_registry(pd.DataFrame(columns=pvr.REGISTRY_COLUMNS), pvr.registry_path(tmp_path))
    monkeypatch.setattr(importer, "_read_sheet_rows", lambda *_: rows)
    assert "error" not in importer.import_from_sheet(tmp_path, dry_run=True)
    monkeypatch.setattr(importer, "processed_id_union", fail)
    assert importer.import_from_sheet(tmp_path)["error"] == "processed_state_read_failed"
    monkeypatch.setattr(importer, "_read_sheet_rows", fail)
    assert importer.import_from_sheet(tmp_path)["error"] == "sheet_read_failed"
