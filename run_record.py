"""Machine-readable result of one P03 batch; later stages start from this file (SUE-2752).

<DATA_ROOT>/run_records/<run_id>.json and run_records/last-run.json (the newest run) are replaced atomically
when the batch starts, after every video and at the end, on failure too.

  running     the batch is working, or it was killed: the next batch closes such a record as `failed`
  ok          every video of this run was handled, and discovery and the sheet import were complete
  incomplete  the batch reached its end, but videos failed or are left over, or an input could not be read
  failed      stopped by an error; `stage` and `reason` say where and why
  skipped     nothing was attempted (another batch is running, or crawling is switched off)

Only `ok` is full success. Results of `incomplete` are final and usable. The exit code of main.py does not carry this.

counts: new (first attempts selected: channel and manual), retries (spaced retries and caption rechecks selected),
succeeded, failed, skipped (handled without a summary, by reason), left_over (due but not handled, by reason) and
waiting (retries whose time has not come; not a defect). manual_rows_skipped: {input: {reason: rows}}.
videos: {video id: status} of this run. cost_usd is the estimate logged for summary calls; classification calls are
not included (cost_scope), and cost_unpriced_calls counts summary calls without an estimate.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
SKIPPED_STATUSES = {"already_existed", "live_scheduled", "video_unavailable", "skipped_auto_subs_only",
                    "passed_shorts", "oversized_file", "NO_AUTO_CAPTION"}
_SECRETS = (re.compile(r"(?i)\b((?:bearer|basic)\s+)[^\s,;\"']+"),
            re.compile(r"(?i)((?:key|token|secret|password|authorization)[\"']?\s*[=:]\s*[\"']?)"
                       r"(?!bearer\s|basic\s)[^\s&,;\"']+"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _masked(text) -> str:
    text = str(text)
    for pattern in _SECRETS:
        text = pattern.sub(r"\1***", text)
    return text


def _load(path: Path) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return True


class RunRecord:
    """Collects one batch's outcome. Recording problems are logged and never stop the batch."""

    def __init__(self, data_root=None):
        self.run_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self.root = Path(data_root) / "run_records" if data_root else None
        self._usage = Path(data_root) / "logs" / "llm_usage.jsonl" if data_root else None
        self._usage_start = self._usage.stat().st_size if self._usage and self._usage.is_file() else 0
        self._admitted: dict[str, str] = {}  # url -> new | retry
        self._handled: dict[str, tuple[str, str]] = {}  # url -> (video id, status)
        self._skipped = collections.Counter()
        self._left_over = collections.Counter()
        self._left_reasons: dict[str, str] = {}
        self._stop_reason = "not_reached"
        self.closed = False
        self._holds_lock = False
        self.record = dict(schema=1, pipeline="p03-batch", status="running", stage="start", reason=None,
                           run_id=self.run_id, pid=os.getpid(), started_at=_now(), finished_at=None,
                           counts={}, failed_by_status={}, skipped_by_reason={}, left_over_by_reason={},
                           manual_rows_skipped={}, videos={}, cost_usd=None, cost_unpriced_calls=0,
                           cost_scope="summary calls (estimate)", warnings=[])
        self._waiting = 0

    # facts reported by the batch
    def stage(self, name: str) -> None:
        self.record["stage"] = name
        self._write()

    def admit(self, urls, retry_urls=()) -> None:
        self._admitted.update({url: "retry" if url in retry_urls else "new" for url in urls})

    def handled(self, url: str, video_id: str, status: str) -> None:
        self._handled[url] = (str(video_id or "unknown"), str(status))
        self._write()

    def skipped(self, reason: str, count: int = 1) -> None:
        self._skipped[reason] += int(count)

    def left_over(self, reason: str, count: int = 1) -> None:
        self._left_over[reason] += int(count)

    def left_over_urls(self, urls, reason: str) -> None:
        self._left_reasons.update(dict.fromkeys(urls, reason))

    def stopped(self, reason: str) -> None:
        self._stop_reason = reason

    def waiting(self, count: int) -> None:
        self._waiting = int(count)

    def manual_rows(self, source: str, counts: dict) -> None:
        self.record["manual_rows_skipped"][source] = dict(counts)

    def warn(self, *reasons) -> None:
        self.record["warnings"] = sorted({*self.record["warnings"], *(str(reason) for reason in reasons if reason)})

    # life cycle
    def start(self) -> None:
        """Call with the batch lock held."""
        self._holds_lock = True
        previous = self._last()
        if previous.get("status") == "running" and previous.get("run_id") and self.root:
            previous.update(status="failed", finished_at=_now(),
                            reason="stopped without a result (killed, out of memory or reboot)")
            self._replace(self.root / f"{Path(str(previous['run_id'])).name}.json", previous)
        self._write()

    def skip(self, reason: str) -> None:
        self._end("skipped", reason)

    def fail(self, reason, stage: str = "") -> None:
        if stage:
            self.record["stage"] = stage
        self._stop_reason = "run_failed"
        self._end("failed", _masked(reason)[:300])

    def finish(self) -> None:
        self._summarise()
        counts = self.record["counts"]
        partial = counts["failed"] or counts["left_over"] or self.record["warnings"]
        self._end("incomplete" if partial else "ok")

    def close(self) -> None:
        self.fail("stopped without a result")  # no effect after another end

    def _end(self, status: str, reason=None) -> None:
        if self.closed:
            return
        self.closed = True
        self.record.update(status=status, reason=reason, finished_at=_now())
        self._write()

    def _summarise(self) -> None:
        handled = collections.Counter(status for _, status in self._handled.values())
        skipped = self._skipped + collections.Counter(
            {status: count for status, count in handled.items() if status in SKIPPED_STATUSES})
        failed = {status: count for status, count in handled.items()
                  if status != "success" and status not in SKIPPED_STATUSES}
        open_urls = [url for url in self._admitted if url not in self._handled]
        left_over = self._left_over + collections.Counter(
            self._left_reasons.get(url, self._stop_reason) for url in open_urls)
        kinds = collections.Counter(self._admitted.values())
        self.record.update(
            counts=dict(new=kinds["new"], retries=kinds["retry"], succeeded=handled["success"],
                        failed=sum(failed.values()), skipped=sum(skipped.values()),
                        left_over=sum(left_over.values()), waiting=self._waiting),
            failed_by_status=failed, skipped_by_reason=dict(skipped), left_over_by_reason=dict(left_over),
            videos={video_id: status for video_id, status in self._handled.values()})
        self._add_cost()

    def _add_cost(self) -> None:
        if not self._usage:
            return
        cost, unpriced = 0.0, 0
        try:
            with open(self._usage, "rb") as handle:
                handle.seek(self._usage_start)
                for line in handle:
                    value = json.loads(line).get("est_cost_usd")
                    cost, unpriced = (cost, unpriced + 1) if value is None else (cost + float(value), unpriced)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("Run cost unknown: %s", type(exc).__name__)
            self.record.update(cost_usd=None)
            return
        self.record.update(cost_usd=round(cost, 6), cost_unpriced_calls=unpriced)

    def _last(self) -> dict:
        return _load(self.root / "last-run.json") if self.root else {}

    def _write(self) -> None:
        if not self.root or not self.root.parent.is_dir():
            return  # a batch refused by its configuration must not create DATA_ROOT
        self._summarise()
        self._replace(self.root / f"{self.run_id}.json", self.record)
        last = {} if self._holds_lock else self._last()
        if last.get("status") == "running" and last.get("pid") != os.getpid() and _alive(last.get("pid")):
            return  # last-run.json belongs to the batch that holds the lock
        self._replace(self.root / "last-run.json", self.record)

    @staticmethod
    def _replace(path: Path, record: dict) -> None:
        tmp = None
        try:
            path.parent.mkdir(exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o640)
            os.replace(tmp, path)
            tmp = None
        except OSError as exc:
            logger.warning("Run record was not written: %s: %s", type(exc).__name__, exc)
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
