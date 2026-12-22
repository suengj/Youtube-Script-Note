"""
채널 기반 증분 크롤 (channel_crawl)
config CHANNEL_CRAWL=true 시 channel_df.csv 채널별 last_processed 이후
신규 영상만 수집하고, output_df_new에 이미 있는 v_id는 제외한 URL 리스트를 반환합니다.
YouTube Data API v3 사용 (YOUTUBE_API_KEY 필요). backfill/구간 지원.

경로: 함수의 첫 인자(코드상 이름 ``base_path``)는 **프로젝트 루트가 아니라 DATA_ROOT**
(``input_df.csv``, ``output_df_new.csv``, ``channel_df.csv``, ``crawl_yt_list.csv`` 가 있는 디렉터리)를 넘깁니다.
main.py는 ``config['DATA_ROOT']``를 전달합니다.
"""
import os
import sys
import re
import csv
import logging
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

# launchd 환경에서 한글 출력을 위한 인코딩 설정
if sys.stdout.encoding != 'utf-8':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
if sys.stderr.encoding != 'utf-8':
    import io
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

try:
    from urllib.request import Request, urlopen
    from urllib.error import URLError, HTTPError
    from urllib.parse import urlencode, unquote, quote
except ImportError:
    Request = urlopen = urlencode = unquote = quote = None  # type: ignore

from atomic_io import preserve_replace_permissions

logger = logging.getLogger(__name__)

# YouTube Data API v3
YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
CHANNEL_DF_FILENAME = "channel_df.csv"
CRAWL_QUEUE_FILENAME = "crawl_yt_list.csv"
CHANNEL_DF_COLUMNS = [
    "channel_url",
    "channel_name",
    "usage_channel",
    "channel_id",           # UCxxx (캐시, extract/API 생략용)
    "uploads_playlist_id",  # UUxxx (캐시, channels.list 생략용)
    "last_processed_published_at",
    "last_discovered_published_at",
    "auto_sub_only",
    "obsidian",             # 사용자 마커: 문자 그대로 "recording" (strip+lower) 일 때만 ON
]
OBSIDIAN_COLUMN = "obsidian"
OBSIDIAN_ON_MARKER = "recording"
CRAWL_QUEUE_COLUMNS = [
    "video_id",
    "url",
    "channel_id",
    "channel_url",
    "channel_name",
    "usage_channel",
    "published_at",
    "status",
    "retry_count",
    "last_error",
    "discovered_at",
    "last_attempted_at",
    "done_at",
    "is_shorts",
    "duration_iso",
    "default_audio_lang",
    "auto_sub_only",
    "obsidian",
    "next_retry_at",    # failed row: not selected before this UTC time
    "caption_checks",   # number of attempts that found no caption track
    "terminal_reason",  # failed row: why it is never selected again
]
RETRY_STATE_COLUMNS = ("next_retry_at", "caption_checks", "terminal_reason")
# obsidian and the retry state were added after the queue schema was established
# and remain optional migration columns. Every other queue column participates in
# reading, writing, selection, or inventory coverage and must be present on disk.
CRAWL_QUEUE_REQUIRED_COLUMNS = set(CRAWL_QUEUE_COLUMNS) - {OBSIDIAN_COLUMN, *RETRY_STATE_COLUMNS}
CHANNEL_DF_REQUIRED_COLUMNS = set(CHANNEL_DF_COLUMNS) - {OBSIDIAN_COLUMN}
DONE_STATUSES = {"success", "already_existed", "oversized_file"}
SKIPPED_AUTO_SUBS_ONLY_STATUS = "skipped_auto_subs_only"
FAILED_STATUSES = {"error", "download_failed", "mlx_error", "captions_error", "SOURCE_UNAVAILABLE", "source_unavailable", "api_error", "file_error"}
SHORTS_STATUS = "passed_shorts"
LIVE_SCHEDULED_STATUS = "live_scheduled"
VIDEO_UNAVAILABLE_STATUS = "video_unavailable"
NO_AUTO_CAPTION_STATUS = "NO_AUTO_CAPTION"

# Spaced retries (SUE-2752). Hours to wait after the 1st, 2nd and 3rd failure; the
# 4th failure is final. An attempt that may have been billed keeps the old limit.
RETRY_DELAYS_HOURS = (6, 24, 72)
PAID_STAGE_STATUSES = {"api_error", "manual_review"}
PAID_STAGE_MAX_FAILURES = 2
# Rows that failed this often before spacing existed get exactly one more attempt.
LEGACY_MAX_FAILURES = 2
# Captions often appear a day or two after upload.
CAPTION_FIRST_RECHECK_HOURS = 48
CAPTION_FIRST_RECHECK_MAX_HOURS = 72
CAPTION_RECHECK_GAP_HOURS = 24
CAPTION_LATER_CHECKS = 2
# Only these statuses carry YouTube's own words about the video. An LLM, API or file
# error can use the same words ("model is no longer available") about something else.
SOURCE_FAILURE_STATUSES = {"download_failed", "SOURCE_UNAVAILABLE", "source_unavailable", VIDEO_UNAVAILABLE_STATUS}
PERMANENT_FAILURE_MARKERS = (
    ("members_only", ("members-only", "members only", "available to this channel's members",
                      "join this channel to get access")),
    ("private", ("private video", "video is private")),
    ("removed", ("removed by the uploader", "removed by uploader", "video has been removed",
                 "no longer available", "has been terminated")),
)
VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{11}")
_COVERAGE_CLASSIFICATIONS = {
    "success-verified",
    "already-processed-verified",
    "failed",
    "unresolved",
}


class BatchCoverageLedger:
    """Monotonic, row-level coverage evidence for one processing batch."""

    def __init__(self):
        self.items: List[Dict[str, Any]] = []
        self.anomaly_count = 0
        self.unresolved_count = 0
        self.extra_unresolved_count = 0
        self._pending_count = 0
        self._next_item_id = 0
        self._items_by_id: Dict[str, Dict[str, Any]] = {}
        self._items_by_video_id: Dict[str, List[Dict[str, Any]]] = {}
        self._items_by_source_row: Dict[Tuple[str, Any], Dict[str, Any]] = {}

    @staticmethod
    def normalize_video_id(value) -> str:
        if value is None:
            return ""
        try:
            if value != value:  # NaN
                return ""
        except Exception:
            pass
        value = str(value).strip()
        return "" if value.casefold() in {"nan", "none"} else value

    def declare(
        self, source: str, video_id, *, row_index=None, anomaly: str = "",
        in_scope: bool = True, anomaly_is_extra_unresolved: bool = False,
    ) -> str:
        normalized = self.normalize_video_id(video_id)
        valid_id = bool(VIDEO_ID_PATTERN.fullmatch(normalized))
        if not valid_id and not anomaly:
            anomaly = "malformed_video_id"
        self._next_item_id += 1
        item_id = f"coverage-{self._next_item_id}"
        item = {
            "item_id": item_id,
            "source": str(source),
            "row_index": row_index,
            "video_id": normalized,
            "in_scope": bool(in_scope),
            "classification": None,
            "reason": "",
            "status": "",
            "anomaly": "",
        }
        self.items.append(item)
        self._items_by_id[item_id] = item
        self._items_by_video_id.setdefault(normalized, []).append(item)
        try:
            self._items_by_source_row[(str(source), row_index)] = item
        except TypeError:
            pass
        self._pending_count += 1
        if anomaly:
            self.add_anomaly(item_id, anomaly, extra_unresolved=anomaly_is_extra_unresolved)
        if not valid_id:
            self.extra_unresolved_count += 1
            self.classify(item_id, "unresolved", reason=anomaly or "malformed_video_id")
        return item_id

    def add_anomaly(self, item_id: str, reason: str, *, extra_unresolved: bool = False) -> None:
        item = self._item(item_id)
        if not item["anomaly"]:
            item["anomaly"] = str(reason or "coverage_anomaly")
            self.anomaly_count += 1
            if extra_unresolved:
                self.extra_unresolved_count += 1

    def set_in_scope(self, item_id: str, in_scope: bool) -> None:
        self._item(item_id)["in_scope"] = bool(in_scope)

    def classify(
        self, item_id: str, classification: str, *, reason: str = "", status: str = "",
    ) -> bool:
        if classification not in _COVERAGE_CLASSIFICATIONS:
            raise ValueError(f"unknown coverage classification: {classification}")
        item = self._item(item_id)
        previous = item["classification"]
        if previous is not None:
            if previous != classification:
                raise ValueError(f"coverage item {item_id} already classified as {previous}")
            if status and not item["status"]:
                item["status"] = str(status)
            return False
        item["classification"] = classification
        item["reason"] = str(reason or "")
        item["status"] = str(status or "")
        self._pending_count -= 1
        if classification == "unresolved":
            self.unresolved_count += 1
        return True

    def classify_video_id(
        self, video_id, classification: str, *, reason: str = "", status: str = "",
    ) -> int:
        normalized = self.normalize_video_id(video_id)
        changed = 0
        for item in self._items_by_video_id.get(normalized, ()):
            if item["video_id"] == normalized and item["classification"] is None:
                changed += int(self.classify(
                    item["item_id"], classification, reason=reason, status=status,
                ))
        return changed

    def classify_source_row(
        self, source: str, row_index, classification: str, *, reason: str = "", status: str = "",
    ) -> bool:
        item = self._items_by_source_row.get((str(source), row_index))
        if item is None or item["classification"] is not None:
            return False
        return self.classify(item["item_id"], classification, reason=reason, status=status)

    def classify_pending_as_unresolved(self, reason: str = "batch_ended_before_classification") -> None:
        for item in self.items:
            if item["classification"] is None:
                self.classify(item["item_id"], "unresolved", reason=reason)

    def is_complete(self) -> bool:
        return (
            self._pending_count == 0
            and self.unresolved_count == 0
            and self.anomaly_count == 0
        )

    def pending_count(self) -> int:
        return self._pending_count

    def scoped_video_ids(self) -> List[str]:
        return sorted({
            item["video_id"] for item in self.items
            if item["in_scope"] and VIDEO_ID_PATTERN.fullmatch(item["video_id"])
        })

    def extra_unresolved(self) -> int:
        return self.extra_unresolved_count

    def _item(self, item_id: str) -> Dict[str, Any]:
        return self._items_by_id[item_id]


def _coverage_classification_for_status(status: str, *, already_processed: bool = False) -> str:
    normalized = str(status or "").strip().casefold()
    failed_statuses = {value.casefold() for value in FAILED_STATUSES} | {
        "retry_exhausted", "no_auto_caption", "manual_review", "durable_transcript_unreadable",
    }
    terminal_statuses = (
        {value.casefold() for value in DONE_STATUSES}
        | {SHORTS_STATUS, "short", VIDEO_UNAVAILABLE_STATUS, SKIPPED_AUTO_SUBS_ONLY_STATUS}
    )
    if normalized in failed_statuses:
        return "failed"
    if normalized in terminal_statuses:
        if already_processed or normalized == "already_existed":
            return "already-processed-verified"
        return "success-verified"
    return "unresolved"
# /channel/UCxxx (24 chars: UC + 22 base64url)
CHANNEL_URL_ID_PATTERN = re.compile(r"youtube\.com/channel/(UC[\w-]{22})", re.IGNORECASE)
# @handle: youtube.com/@Handle or youtube.com/@Handle/videos (한글 등 모든 문자 포함, /?&# 전까지)
HANDLE_URL_PATTERN = re.compile(r"youtube\.com/@([^/?#\s]+)", re.IGNORECASE)
# Canonical link: points to THIS page's channel (most reliable; avoids picking a related/recommended channel ID)
CHANNEL_ID_CANONICAL_LINK_PATTERN = re.compile(
    r'<link\s+rel="canonical"\s+href="https?://(?:www\.)?youtube\.com/channel/(UC[\w-]{22})"',
    re.IGNORECASE,
)
# JSON canonicalBaseUrl: same idea (page's own channel)
CHANNEL_ID_CANONICAL_BASEURL_PATTERN = re.compile(
    r'"canonicalBaseUrl"\s*:\s*"https://www\.youtube\.com/channel/(UC[\w-]{22})"',
)
# Fallback: first channelId/externalId in page (can be wrong if another channel appears earlier in HTML)
CHANNEL_ID_IN_PAGE_PATTERN = re.compile(r'"(?:channelId|externalId)"\s*:\s*"(UC[\w-]{22})"')


def extract_channel_id_from_url(channel_url: str) -> Optional[str]:
    """
    Extract channel_id from YouTube channel URL.
    - https://www.youtube.com/channel/UCxxx → returns UCxxx
    - https://www.youtube.com/@Handle or /@Handle/videos → resolves via channel page, returns UCxxx or None
    URL 인코딩된 handle(%EA%B9%80... 등)도 처리함.
    """
    if not channel_url or not channel_url.strip():
        return None
    url = channel_url.strip()
    # URL 디코딩 (인코딩된 @handle 처리)
    try:
        url_decoded = unquote(url) if unquote else url
    except Exception:
        url_decoded = url
    m = CHANNEL_URL_ID_PATTERN.search(url_decoded)
    if m:
        return m.group(1)
    handle_m = HANDLE_URL_PATTERN.search(url_decoded)
    if handle_m:
        handle = handle_m.group(1)
        # handle도 디코딩 (한글 등이 %XX로 인코딩된 경우)
        try:
            handle_decoded = unquote(handle) if unquote else handle
        except Exception:
            handle_decoded = handle
        return _resolve_handle_to_channel_id(handle_decoded)
    return None


def _resolve_handle_to_channel_id(handle: str) -> Optional[str]:
    """Resolve @handle to channel_id by fetching the channel page and parsing channelId from HTML."""
    handle = (handle or "").strip().lstrip("@")
    if not handle:
        return None
    # urllib Request expects ASCII-safe URL; non-ASCII handles must be percent-encoded.
    encoded_handle = quote(handle, safe="") if quote else handle
    url = f"https://www.youtube.com/@{encoded_handle}"
    logger.info("channel_crawl: resolving handle @%s", handle)
    try:
        req = Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; rv:91.0) Gecko/20100101 Firefox/91.0"},
        )
        with urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        # Prefer canonical link: it points to THIS page's channel (avoids wrong ID from related/recommended channels)
        found = CHANNEL_ID_CANONICAL_LINK_PATTERN.search(html)
        if found:
            return found.group(1)
        # Then canonicalBaseUrl in JSON (same meaning)
        found = CHANNEL_ID_CANONICAL_BASEURL_PATTERN.search(html)
        if found:
            return found.group(1)
        # Last resort: first channelId/externalId in page (may be wrong if another channel appears earlier)
        found = CHANNEL_ID_IN_PAGE_PATTERN.search(html)
        if found:
            return found.group(1)
    except (URLError, HTTPError, OSError, UnicodeError, ValueError) as e:
        # handle에 한글이 포함될 수 있으므로 안전하게 처리
        try:
            safe_handle = str(handle).encode('utf-8', errors='replace').decode('utf-8', errors='replace')
            safe_error = str(e).encode('utf-8', errors='replace').decode('utf-8', errors='replace')
            logger.warning("Failed to resolve @%s to channel_id: %s", safe_handle, safe_error)
        except Exception:
            logger.warning("Failed to resolve handle to channel_id: [encoding error]")
    return None


def _parse_iso_date(s: Any) -> Optional[datetime]:
    """Parse an ISO 8601 string or datetime; return None for unsupported values."""
    if isinstance(s, datetime):
        return s.replace(tzinfo=None)
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d"):
        try:
            if fmt.endswith("%z"):
                return datetime.strptime(s.replace("Z", "+00:00").replace("+00:00", ""), "%Y-%m-%dT%H:%M:%S")
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _is_valid_channel_id(s: str) -> bool:
    """UC + 22 chars = 24 total."""
    return bool(s and len(s) == 24 and s.startswith("UC") and s[2:].replace("-", "").replace("_", "").isalnum())


def _is_valid_uploads_playlist_id(s: str) -> bool:
    """UU + 22 chars = 24 total."""
    return bool(s and len(s) == 24 and s.startswith("UU") and s[2:].replace("-", "").replace("_", "").isalnum())


class ChannelDfSchemaError(ValueError):
    """channel_df.csv header/value conflict that must be fixed by the owner."""


class CoverageStateReadError(OSError):
    """A persisted crawl state file could not be read safely for coverage."""

    def __init__(self, state_name: str, path: str, cause: Exception):
        self.state_name = state_name
        self.path = path
        super().__init__(f"{state_name} read failed at {path}: {type(cause).__name__}: {cause}")


def _norm_marker(value: Any) -> str:
    """strip+lower for marker comparison; NaN/None -> ''."""
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value).strip().lower()


def is_obsidian_on(value: Any) -> bool:
    """Approved marker policy: only the literal ``recording`` (strip+lower) is ON; blank/other is OFF."""
    return _norm_marker(value) == OBSIDIAN_ON_MARKER


def read_channel_df_raw(path: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """
    Read channel_df.csv without dropping rows or columns.
    Returns (header, rows) where header has ``Obsidian`` (any case) folded into the canonical
    ``obsidian`` column. Differing non-blank values for the same row -> ChannelDfSchemaError.
    Any other duplicated header name -> ChannelDfSchemaError. Never yields two obsidian columns.
    """
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        raw_header = next(reader, None)
        if raw_header is None:
            return [], []
        canon = [OBSIDIAN_COLUMN if h.strip().lower() == OBSIDIAN_COLUMN else h for h in raw_header]
        seen = set()
        for h, c in zip(raw_header, canon):
            if c != OBSIDIAN_COLUMN and c in seen:
                raise ChannelDfSchemaError(f"channel_df: duplicate column header {h!r}")
            seen.add(c)
        header: List[str] = []
        for c in canon:
            if c not in header:
                header.append(c)
        rows: List[Dict[str, str]] = []
        for lineno, rec in enumerate(reader, start=2):
            if not any(cell.strip() for cell in rec):
                continue
            row: Dict[str, str] = {h: "" for h in header}
            for c, cell in zip(canon, rec):
                if c == OBSIDIAN_COLUMN:
                    prev = row[c]
                    if prev.strip() and cell.strip() and _norm_marker(prev) != _norm_marker(cell):
                        raise ChannelDfSchemaError(
                            f"channel_df: conflicting obsidian values on line {lineno} "
                            f"({prev.strip()!r} vs {cell.strip()!r}); resolve manually"
                        )
                    row[c] = prev if prev.strip() else cell.strip()
                else:
                    row[c] = cell
            rows.append(row)
    return header, rows


def write_channel_df_atomic(path: str, header: List[str], rows: List[Dict[str, Any]]) -> None:
    """Whole-file replace via temp file in the same directory (+ os.replace)."""
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    preserve_replace_permissions(tmp_path, path)
    os.replace(tmp_path, path)


def load_channel_df(base_path: str) -> List[Dict[str, Any]]:
    """
    Load channel_df.csv. Returns list of dicts with channel_url, channel_name, channel_id, uploads_playlist_id, etc.
    Uses cached channel_id/uploads_playlist_id from CSV when valid; otherwise resolves from URL/API.
    Rows whose channel_url does not yield a channel_id are retained with an empty
    channel_id so discovery coverage can report them and a later run can retry.
    Unknown columns (and ``obsidian``, if present) are carried through on each row so save_channel_df
    can write them back unchanged.
    """
    path = os.path.join(base_path, CHANNEL_DF_FILENAME)
    if not os.path.exists(path):
        logger.warning(f"channel_df.csv not found: {path}")
        return []
    rows = []
    try:
        _header, all_rows = read_channel_df_raw(path)
        missing = sorted(CHANNEL_DF_REQUIRED_COLUMNS - set(_header))
        if missing:
            raise ValueError(f"channel_df missing required columns: {', '.join(missing)}")
    except ChannelDfSchemaError:
        raise
    except Exception as exc:
        raise CoverageStateReadError("channel_df", path, exc) from exc
    total_rows = len(all_rows)
    logger.info("channel_crawl: loading %d rows from channel_df.csv", total_rows)
    for idx, row in enumerate(all_rows, start=1):
        url_s = (row.get("channel_url") or "").strip()
        logger.info("channel_crawl: parsing channel row [%d/%d] url=%s", idx, total_rows, url_s[:80])
        cid_cached = (row.get("channel_id") or "").strip()
        if _is_valid_channel_id(cid_cached):
            cid = cid_cached
        else:
            cid = extract_channel_id_from_url(url_s)
        if not cid:
            try:
                safe_url = url_s[:60].encode('utf-8', errors='replace').decode('utf-8', errors='replace')
                logger.warning("channel_df: unresolved channel_id for configured row: %s...", safe_url)
            except Exception:
                logger.warning("channel_df: unresolved channel_id for configured row: [URL encoding error]")
        uploads_cached = (row.get("uploads_playlist_id") or "").strip()
        uploads_id = uploads_cached if _is_valid_uploads_playlist_id(uploads_cached) else ""
        out = dict(row)  # keeps unknown columns + obsidian untouched
        out.update({
            "channel_url": url_s,
            "channel_name": (row.get("channel_name") or "").strip(),
            "usage_channel": (row.get("usage_channel") or "").strip(),
            "channel_id": cid or "",
            "uploads_playlist_id": uploads_id,
            "last_processed_published_at": (row.get("last_processed_published_at") or "").strip(),
            "last_discovered_published_at": (row.get("last_discovered_published_at") or "").strip(),
            "auto_sub_only": (row.get("auto_sub_only") or "").strip(),
        })
        rows.append(out)
    return rows


def save_channel_df(base_path: str, rows: List[Dict[str, Any]]) -> None:
    """
    Save channel_df.csv (atomic replace) with dual cursors and cached channel_id/uploads_playlist_id.
    Header = existing file header (order kept, incl. unknown columns) + any legacy canonical column
    that is missing + any extra key present on rows. ``obsidian`` is only added if the file already
    has it or a row carries a value (the migration CLI is what adds it).
    """
    path = os.path.join(base_path, CHANNEL_DF_FILENAME)
    header: List[str] = []
    if os.path.exists(path):
        try:
            header, _ = read_channel_df_raw(path)
        except ChannelDfSchemaError:
            raise
    for c in CHANNEL_DF_COLUMNS:
        if c == OBSIDIAN_COLUMN:
            continue
        if c not in header:
            header.append(c)
    for r in rows:
        for k in r:
            if k not in header and (k != OBSIDIAN_COLUMN or str(r.get(k) or "").strip()):
                header.append(k)
    out_rows = [{h: ("" if r.get(h) is None else r.get(h, "")) for h in header} for r in rows]
    write_channel_df_atomic(path, header, out_rows)


def _api_request(api_key: str, path: str, params: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """GET YouTube Data API v3; returns JSON as dict or None on failure."""
    url = f"{YOUTUBE_API_BASE}/{path}?{urlencode({**params, 'key': api_key})}"
    try:
        req = Request(url, headers={"Accept": "application/json"})
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (URLError, HTTPError, OSError, json.JSONDecodeError) as e:
        logger.warning(f"YouTube API request failed: {e}")
        return None


def _chunked(items: List[str], n: int) -> List[List[str]]:
    return [items[i:i + n] for i in range(0, len(items), n)]


def _now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_duration_to_seconds(duration_iso: str) -> Optional[int]:
    """
    Parse ISO 8601 duration (PT#H#M#S) to seconds.
    """
    if not duration_iso or not duration_iso.startswith("PT"):
        return None
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration_iso)
    if not m:
        return None
    h = int(m.group(1) or 0)
    mm = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    return h * 3600 + mm * 60 + s


def _fetch_video_durations(api_key: str, video_ids: List[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Call videos.list(part=contentDetails,snippet) in batches(<=50).
    Returns (duration_map, default_audio_lang_map).
    duration_map: {video_id: duration_iso}
    default_audio_lang_map: {video_id: defaultAudioLanguage or ""}
    Quota note: videos.list is quota-based, not IP-block based.
    """
    duration_map: Dict[str, str] = {}
    default_audio_lang_map: Dict[str, str] = {}
    for chunk in _chunked(video_ids, 50):
        data = _api_request(
            api_key,
            "videos",
            {"part": "contentDetails,snippet", "id": ",".join(chunk), "maxResults": "50"},
        )
        if not data:
            continue
        for it in data.get("items", []):
            vid = it.get("id")
            if not vid:
                continue
            vid = str(vid)
            dur = (it.get("contentDetails") or {}).get("duration") or ""
            if dur:
                duration_map[vid] = str(dur)
            default_lang = (it.get("snippet") or {}).get("defaultAudioLanguage") or ""
            default_audio_lang_map[vid] = str(default_lang)
    return duration_map, default_audio_lang_map


def _queue_path(base_path: str) -> str:
    return os.path.join(base_path, CRAWL_QUEUE_FILENAME)


def load_crawl_queue_df(base_path: str):
    import pandas as pd
    path = _queue_path(base_path)
    if not os.path.exists(path):
        return pd.DataFrame(columns=CRAWL_QUEUE_COLUMNS)
    try:
        for attempt in range(3):
            try:
                df = pd.read_csv(path, encoding="utf-8-sig")
                break
            except OSError as e:
                if getattr(e, "errno", None) == 11 and attempt < 2:
                    import time
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        missing = sorted(CRAWL_QUEUE_REQUIRED_COLUMNS - set(df.columns))
        if missing:
            raise ValueError(f"crawl queue missing required columns: {', '.join(missing)}")
        for col in CRAWL_QUEUE_COLUMNS:
            if col not in df.columns:
                df[col] = ""
        df = df[CRAWL_QUEUE_COLUMNS].copy()
        # CSV columns containing only blanks are inferred as float64 by pandas
        # 3.x. SharedStateWriter later assigns timestamps and status strings into
        # these columns, which raises instead of accepting the value. Every queue
        # column except retry_count is a text field and stays mutable as object.
        for col in CRAWL_QUEUE_COLUMNS:
            if col != "retry_count":
                df[col] = df[col].astype(object)
        for col in RETRY_STATE_COLUMNS:
            df[col] = df[col].map(_cell_text)
        df["caption_checks"] = df["caption_checks"].map(lambda value: str(_cell_count(value) or ""))
        return df
    except Exception as e:
        raise CoverageStateReadError("crawl_queue", path, e) from e


def save_crawl_queue_df(base_path: str, queue_df) -> None:
    """Save queue CSV via temp file + atomic replace to avoid iCloud lock (Errno 11)."""
    path = _queue_path(base_path)
    tmp_path = path + ".tmp"
    q = queue_df.copy()
    for col in CRAWL_QUEUE_COLUMNS:
        if col not in q.columns:
            q[col] = ""
    q = q[CRAWL_QUEUE_COLUMNS]
    max_retries = 3
    for attempt in range(max_retries):
        try:
            q.to_csv(tmp_path, index=False, encoding="utf-8-sig")
            preserve_replace_permissions(tmp_path, path)
            os.replace(tmp_path, path)
            return
        except OSError as e:
            if getattr(e, "errno", None) == 11 and attempt < max_retries - 1:
                import time
                time.sleep(2 * (attempt + 1))
                continue
            raise


def _cell_text(value: Any) -> str:
    """Queue cell as text; blank, None and NaN are all the empty string."""
    text = "" if value is None or value != value else str(value).strip()
    return "" if text.casefold() == "nan" else text


def _cell_count(value: Any) -> int:
    try:
        return max(0, int(float(_cell_text(value) or 0)))
    except (ValueError, OverflowError):
        return 0


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def permanent_failure_reason(error_text: Any, status: str) -> str:
    """Name the permanent reason in a failure message, or "" when a retry can help."""
    text = _cell_text(error_text).replace("\u2019", "'").casefold()
    if "input_too_long" in text:
        return "input_too_long"
    if status not in SOURCE_FAILURE_STATUSES:
        return ""
    return next((reason for reason, markers in PERMANENT_FAILURE_MARKERS
                 if any(marker in text for marker in markers)), "")


def _caption_recheck_at(row, checks: int, checked_at: datetime) -> datetime:
    """When to look for captions again after `checks` attempts found none."""
    due = checked_at + timedelta(hours=CAPTION_RECHECK_GAP_HOURS)
    if checks <= 1:
        first_seen = (_parse_iso_date(_cell_text(row.get("published_at")))
                      or _parse_iso_date(_cell_text(row.get("discovered_at"))))
        if first_seen:
            due = max(due, min(first_seen + timedelta(hours=CAPTION_FIRST_RECHECK_HOURS),
                               checked_at + timedelta(hours=CAPTION_FIRST_RECHECK_MAX_HOURS)))
    return due


def _retry_delay(failures: int) -> timedelta:
    index = min(max(failures, 1), len(RETRY_DELAYS_HOURS)) - 1
    return timedelta(hours=RETRY_DELAYS_HOURS[index])


def _ensure_retry_columns(queue_df) -> None:
    for col in RETRY_STATE_COLUMNS:
        if col not in queue_df.columns:
            queue_df[col] = ""
        queue_df[col] = queue_df[col].astype(object)


def schedule_unspaced_retries(queue_df, output_df, max_retries: int, now: Optional[datetime] = None):
    """Give rows written before spaced retries existed a place in the schedule.

    Runs every batch and changes a row once. Videos dropped after a single caption
    check get their later checks, and exhausted failures get one last attempt.
    """
    if queue_df is None or len(queue_df) == 0:
        return queue_df
    now = now or datetime.utcnow()
    q = queue_df.copy()
    _ensure_retry_columns(q)
    no_caption_ids = set()
    last_status = {}
    if output_df is not None and {"v_id", "status"}.issubset(getattr(output_df, "columns", ())):
        history = output_df[["v_id", "status"]].astype(str).apply(lambda col: col.str.strip())
        last_status = dict(zip(history["v_id"], history["status"]))
        candidates = set(history.loc[history["status"] == NO_AUTO_CAPTION_STATUS, "v_id"])
        history = history[history["v_id"].isin(candidates)]
        latest = history.drop_duplicates(subset=["v_id"], keep="last")
        # Later runs skipped these videos as "already_existed" without looking again.
        dropped = set(latest.loc[latest["status"].isin({NO_AUTO_CAPTION_STATUS, "already_existed"}), "v_id"])
        no_caption_ids = dropped - set(history.loc[history["status"] == "success", "v_id"])
    video_ids = q["video_id"].astype(str).str.strip()
    status = q["status"].astype(str).str.strip()
    unscheduled = (q["next_retry_at"].map(_cell_text) == "") & (q["terminal_reason"].map(_cell_text) == "")
    unchecked = unscheduled & (q["caption_checks"].map(_cell_count) == 0)
    waiting_live = q["last_error"].map(_cell_text) == LIVE_SCHEDULED_STATUS

    captions = q.index[unchecked & ~waiting_live & video_ids.isin(no_caption_ids) & status.isin({"done", "failed"})]
    for idx in captions:
        checked_at = _parse_iso_date(_cell_text(q.at[idx, "last_attempted_at"])) or now
        q.at[idx, "status"] = "failed"
        q.at[idx, "done_at"] = ""
        q.at[idx, "last_error"] = NO_AUTO_CAPTION_STATUS
        q.at[idx, "caption_checks"] = "1"
        q.at[idx, "next_retry_at"] = _iso(_caption_recheck_at(q.loc[idx], 1, checked_at))
    failures = q.index[unchecked & (status == "failed") & ~q.index.isin(captions)]
    revived = 0
    for idx in failures:
        reason = permanent_failure_reason(q.at[idx, "last_error"], last_status.get(video_ids.at[idx], ""))
        count = _cell_count(q.at[idx, "retry_count"])
        if reason:
            q.at[idx, "terminal_reason"] = reason
        elif count < LEGACY_MAX_FAILURES:
            attempted = _parse_iso_date(_cell_text(q.at[idx, "last_attempted_at"])) or now
            q.at[idx, "next_retry_at"] = _iso(attempted + _retry_delay(count))
        elif count < max_retries:
            q.at[idx, "retry_count"] = max_retries - 1
            q.at[idx, "next_retry_at"] = _iso(now)
            revived += 1
    if len(captions) or len(failures):
        logger.info("channel_crawl: retry schedule migration: caption rechecks=%d last-chance failures=%d "
                    "other failed rows=%d", len(captions), revived, len(failures) - revived)
    return q


def reconcile_queue_with_output_df(
    queue_df, output_df, channel_requeue_unpublished=None, has_drive_canonical=None, max_retries=3
):
    """
    output_df_new.csv 상태를 기준으로 queue 상태를 보정.
    """
    import pandas as pd

    if queue_df is None or len(queue_df) == 0 or output_df is None or len(output_df) == 0:
        return queue_df
    if "v_id" not in output_df.columns or "status" not in output_df.columns:
        return queue_df

    out = output_df[["v_id", "status"]].copy()
    out["v_id"] = out["v_id"].astype(str).str.strip()
    out["status"] = out["status"].astype(str).str.strip()
    out = out.drop_duplicates(subset=["v_id"], keep="last")
    status_map = dict(zip(out["v_id"], out["status"]))

    now_iso = _now_iso()
    q = queue_df.copy()
    q["video_id"] = q["video_id"].astype(str).str.strip()
    q["status"] = q["status"].astype(str).str.strip()

    for idx, row in q.iterrows():
        vid = row.get("video_id", "")
        if not vid or vid not in status_map:
            continue
        st = status_map[vid]
        replay_state = str(row.get("last_error", "")).strip()
        # A replay rediscovered as a short is terminal even if the only output
        # row still says live_scheduled (the duplicate output row may be omitted).
        if replay_state == SHORTS_STATUS:
            q.at[idx, "status"] = "done"
            if not str(row.get("done_at", "")).strip():
                q.at[idx, "done_at"] = now_iso
            continue
        # Probe failures while waiting for a live replay are observations about this
        # attempt, not a replacement for the bounded replay-wait state.
        if replay_state == "live_no_replay":
            q.at[idx, "status"] = "done"
            continue
        if replay_state == LIVE_SCHEDULED_STATUS and st in FAILED_STATUSES:
            q.at[idx, "status"] = "queued"
            q.at[idx, "done_at"] = ""
            continue
        # A missing caption track is waiting for its next check (or has its terminal
        # reason). Older runs logged "already_existed" for it without checking again.
        if replay_state == NO_AUTO_CAPTION_STATUS and st in {NO_AUTO_CAPTION_STATUS, "already_existed"}:
            continue
        # A live_scheduled output row is an observation, not a completed video.
        # Keep old queues recoverable too, unless the bounded replay window expired.
        if st == LIVE_SCHEDULED_STATUS:
            if str(row.get("last_error", "")).strip() != "live_no_replay":
                q.at[idx, "status"] = "queued"
                q.at[idx, "done_at"] = ""
                q.at[idx, "last_error"] = LIVE_SCHEDULED_STATUS
            continue
        channel_id = str(row.get("channel_id", "")).strip()
        if (
            channel_id in (channel_requeue_unpublished or set())
            and st == "unknown"
            and has_drive_canonical is not None
        ):
            retry_count = pd.to_numeric(q.at[idx, "retry_count"], errors="coerce") if "retry_count" in q.columns else 0
            retry_count = int(retry_count) if pd.notna(retry_count) else 0
            if str(q.at[idx, "status"]).strip() == "failed":
                continue
            if retry_count >= max_retries:
                q.at[idx, "status"] = "failed"
                q.at[idx, "last_error"] = "requeue_retry_limit"
                continue
            if has_drive_canonical(vid):
                q.at[idx, "status"] = "done"
                if not str(q.at[idx, "done_at"]).strip():
                    q.at[idx, "done_at"] = now_iso
                q.at[idx, "last_error"] = ""
            else:
                q.at[idx, "status"] = "queued"
                q.at[idx, "done_at"] = ""
                q.at[idx, "last_error"] = ""
            continue
        if st in DONE_STATUSES or st == SHORTS_STATUS or st == VIDEO_UNAVAILABLE_STATUS or st == SKIPPED_AUTO_SUBS_ONLY_STATUS:
            q.at[idx, "status"] = "done"
            if not str(q.at[idx, "done_at"]).strip():
                q.at[idx, "done_at"] = now_iso
            q.at[idx, "last_error"] = ""
        elif st in FAILED_STATUSES and str(q.at[idx, "status"]).strip() != "done":
            q.at[idx, "status"] = "failed"
            if not str(q.at[idx, "last_attempted_at"]).strip():
                q.at[idx, "last_attempted_at"] = now_iso
            if not str(q.at[idx, "last_error"]).strip():
                q.at[idx, "last_error"] = st
    return q


def expire_live_replay_rows(queue_df, wait_hours: float = 72, now: Optional[datetime] = None):
    """Mark deferred live rows terminal after their bounded replay wait window."""
    if queue_df is None or len(queue_df) == 0:
        return queue_df
    q = queue_df.copy()
    now = now or datetime.utcnow()
    wait_seconds = max(0.0, float(wait_hours)) * 3600
    for idx, row in q.iterrows():
        if str(row.get("status", "")).strip() != "queued":
            continue
        if str(row.get("last_error", "")).strip() != LIVE_SCHEDULED_STATUS:
            continue
        discovered = _parse_iso_date(str(row.get("discovered_at", "") or ""))
        published = _parse_iso_date(str(row.get("published_at", "") or ""))
        since = discovered or published
        if since is None or (now - since).total_seconds() < wait_seconds:
            continue
        q.at[idx, "status"] = "done"
        q.at[idx, "last_error"] = "live_no_replay"
        q.at[idx, "done_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return q


def _retry_masks(q, max_retries: int, now: datetime):
    """Return (retryable, due) masks for failed rows that still have an attempt left."""
    captions = q["last_error"].map(_cell_text) == NO_AUTO_CAPTION_STATUS
    retryable = ((q["status"].astype(str).str.strip() == "failed")
                 & (q["terminal_reason"].map(_cell_text) == "")
                 & (captions | (q["retry_count"].map(_cell_count) < max_retries)))
    # A blank or unreadable time is due: a row must never wait forever.
    due = q["next_retry_at"].map(lambda value: (_parse_iso_date(_cell_text(value)) or now) <= now).astype(bool)
    return retryable, retryable & due


def retry_schedule_counts(queue_df, max_retries: int, now: Optional[datetime] = None) -> Dict[str, int]:
    """Count retries that are due and those whose time has not come."""
    if queue_df is None or len(queue_df) == 0:
        return {"due": 0, "waiting": 0}
    q = queue_df.copy()
    _ensure_retry_columns(q)
    retryable, due = _retry_masks(q, max_retries, now or datetime.utcnow())
    return {"due": int(due.sum()), "waiting": int((retryable & ~due).sum())}


def select_process_candidates(
    queue_df, max_retries: int, live_retry_min_interval_min: float = 60,
    now: Optional[datetime] = None, retry_cap: Optional[int] = None, only_video_id: str = "",
):
    """Queued videos (oldest first), then at most `retry_cap` due retries (newest first).

    `is_retry` marks the second group. `only_video_id` is an explicit request for one
    video: it ignores the retry time and the cap, but never a terminal reason.
    """
    if queue_df is None or len(queue_df) == 0:
        return queue_df
    q = queue_df.copy()
    _ensure_retry_columns(q)
    q["status"] = q["status"].astype(str).str.strip()
    q["retry_count"] = q["retry_count"].fillna(0).astype(int)
    now = now or datetime.utcnow()
    retryable, due = _retry_masks(q, max_retries, now)
    if only_video_id:
        due = due | (retryable & (q["video_id"].astype(str).str.strip() == only_video_id))
    q["is_retry"] = due
    cand = q[(q["status"] == "queued") | due].copy()
    if len(cand) == 0:
        return cand
    min_interval = max(0.0, float(live_retry_min_interval_min)) * 60
    if min_interval:
        is_live_retry = cand["last_error"].astype(str).str.strip() == LIVE_SCHEDULED_STATUS
        attempted = cand["last_attempted_at"].map(_parse_iso_date)
        recent = attempted.map(lambda dt: bool(dt and (now - dt).total_seconds() < min_interval))
        cand = cand[~(is_live_retry & recent)]
    if len(cand) == 0:
        return cand
    # deterministic order by publication, then discovery time
    cand["_sort_pub"] = cand["published_at"].astype(str)
    cand["_sort_disc"] = cand["discovered_at"].astype(str)
    cand = cand.sort_values(by=["_sort_pub", "_sort_disc"]).drop(columns=["_sort_pub", "_sort_disc"])
    retries = cand[cand["is_retry"]].iloc[::-1]
    if retry_cap is not None and not only_video_id:
        retries = retries.iloc[:max(0, int(retry_cap))]
    fresh = cand[~cand["is_retry"]]
    if len(retries) == 0 or len(fresh) == 0:
        return fresh if len(retries) == 0 else retries
    import pandas as pd
    return pd.concat([fresh, retries])


def apply_result_to_queue(queue_df, video_id: str, status: str, error_msg: Optional[str],
                          now: Optional[datetime] = None):
    if queue_df is None or len(queue_df) == 0 or not video_id:
        return queue_df
    q = queue_df.copy()
    _ensure_retry_columns(q)
    q["video_id"] = q["video_id"].astype(str).str.strip()
    idx_list = q.index[q["video_id"] == str(video_id).strip()].tolist()
    if not idx_list:
        return q
    idx = idx_list[-1]
    now = now or datetime.utcnow()
    now_iso = _iso(now)
    was_waiting_for_replay = str(q.at[idx, "last_error"] or "").strip() == LIVE_SCHEDULED_STATUS
    q.at[idx, "last_attempted_at"] = now_iso
    q.at[idx, "next_retry_at"] = ""
    q.at[idx, "terminal_reason"] = ""

    if status == LIVE_SCHEDULED_STATUS:
        q.at[idx, "status"] = "queued"
        q.at[idx, "done_at"] = ""
        q.at[idx, "last_error"] = LIVE_SCHEDULED_STATUS
    elif status in DONE_STATUSES or status == SHORTS_STATUS or status == VIDEO_UNAVAILABLE_STATUS or status == SKIPPED_AUTO_SUBS_ONLY_STATUS:
        q.at[idx, "status"] = "done"
        q.at[idx, "done_at"] = now_iso
        q.at[idx, "last_error"] = ""
        if status == VIDEO_UNAVAILABLE_STATUS:
            q.at[idx, "terminal_reason"] = permanent_failure_reason(error_msg, status) or VIDEO_UNAVAILABLE_STATUS
    elif status == NO_AUTO_CAPTION_STATUS:
        checks = _cell_count(q.at[idx, "caption_checks"]) + 1
        q.at[idx, "status"] = "failed"
        q.at[idx, "done_at"] = ""
        q.at[idx, "last_error"] = NO_AUTO_CAPTION_STATUS
        q.at[idx, "caption_checks"] = str(checks)
        if checks > CAPTION_LATER_CHECKS:
            q.at[idx, "terminal_reason"] = "no_auto_caption"
        else:
            q.at[idx, "next_retry_at"] = _iso(_caption_recheck_at(q.loc[idx], checks, now))
    else:
        if was_waiting_for_replay:
            q.at[idx, "status"] = "queued"
            q.at[idx, "done_at"] = ""
            q.at[idx, "last_error"] = LIVE_SCHEDULED_STATUS
            return q
        q.at[idx, "status"] = "failed"
        failures = _cell_count(q.at[idx, "retry_count"]) + 1
        q.at[idx, "retry_count"] = failures
        q.at[idx, "last_error"] = (error_msg or status or "failed")
        limit = PAID_STAGE_MAX_FAILURES if status in PAID_STAGE_STATUSES else len(RETRY_DELAYS_HOURS) + 1
        reason = permanent_failure_reason(error_msg, status) or ("retry_exhausted" if failures >= limit else "")
        if reason:
            q.at[idx, "terminal_reason"] = reason
        else:
            q.at[idx, "next_retry_at"] = _iso(now + _retry_delay(failures))
    return q


def update_channel_last_processed_from_queue(
    base_path: str, queue_df=None, *, exclude_channel_ids=None
) -> None:
    """
    Update channel_df.last_processed_published_at based on queue rows with status=done.
    """
    import pandas as pd
    rows = load_channel_df(base_path)
    if not rows:
        return
    q = queue_df if queue_df is not None else load_crawl_queue_df(base_path)
    if q is None or len(q) == 0:
        return
    q = q.copy()
    q["status"] = q["status"].astype(str).str.strip()
    q["channel_id"] = q["channel_id"].astype(str).str.strip()
    q["published_at"] = q["published_at"].astype(str).str.strip()
    excluded = {str(value).strip() for value in (exclude_channel_ids or ()) if str(value).strip()}
    done = q[(q["status"] == "done") & ~q["channel_id"].isin(excluded)]
    if len(done) == 0:
        return

    channel_max: Dict[str, datetime] = {}
    for _, r in done.iterrows():
        cid = r.get("channel_id", "")
        pub = r.get("published_at", "")
        if not cid or not pub:
            continue
        dt = _parse_iso_date(pub)
        if not dt:
            continue
        if cid not in channel_max or dt > channel_max[cid]:
            channel_max[cid] = dt

    for ch in rows:
        cid = ch.get("channel_id", "")
        if cid in excluded:
            continue
        if cid not in channel_max:
            continue
        current = _parse_iso_date((ch.get("last_processed_published_at") or "").strip())
        if not current or channel_max[cid] > current:
            ch["last_processed_published_at"] = channel_max[cid].strftime("%Y-%m-%dT%H:%M:%SZ")
    save_channel_df(base_path, rows)


def fetch_channel_via_api(
    api_key: str,
    channel_id: str,
    uploads_id: Optional[str] = None,
    cursor_dt: Optional[datetime] = None,
    discovery_status: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], str, str]:
    """
    Fetch channel uploads via YouTube Data API v3.
    Returns (entries, channel_title, uploads_id). entries: list of {video_id, url, published_at, channel_id}.
    - uploads_id: if provided, skip channels.list (1 API call saved).
    - cursor_dt: when set (non-backfill), stop paginating when all items on a page have published_at <= cursor_dt.
    """
    channel_title = ""
    if discovery_status is not None:
        discovery_status["complete"] = True
        discovery_status["unresolved"] = int(discovery_status.get("unresolved", 0))
    if not uploads_id or not _is_valid_uploads_playlist_id(uploads_id):
        data = _api_request(api_key, "channels", {"part": "contentDetails,snippet", "id": channel_id})
        if not data or "items" not in data or not data["items"]:
            logger.warning(f"YouTube API: no channel found for {channel_id}")
            if discovery_status is not None:
                discovery_status["complete"] = False
            return [], "", ""
        item = data["items"][0]
        uploads_id = (item.get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads")
        channel_title = (item.get("snippet") or {}).get("title") or ""
        if not uploads_id:
            logger.warning(f"YouTube API: no uploads playlist for {channel_id}")
            if discovery_status is not None:
                discovery_status["complete"] = False
            return [], channel_title, ""

    entries = []
    page_token = ""
    while True:
        params = {"part": "snippet", "playlistId": uploads_id, "maxResults": "50"}
        if page_token:
            params["pageToken"] = page_token
        data = _api_request(api_key, "playlistItems", params)
        if not data or "items" not in data:
            if discovery_status is not None:
                discovery_status["complete"] = False
            break
        items = data.get("items", [])
        all_past_cursor = True
        for pl_item in items:
            sn = pl_item.get("snippet") or {}
            rid = sn.get("resourceId") or {}
            video_id = str(rid.get("videoId") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                coverage_ledger = (discovery_status or {}).get("_coverage_ledger")
                if isinstance(coverage_ledger, BatchCoverageLedger):
                    coverage_ledger.declare(
                        "api_discovery", video_id,
                        row_index=len(entries),
                        anomaly="malformed_discovery_video_id",
                    )
                if discovery_status is not None:
                    discovery_status["unresolved"] += 1
                    discovery_status["complete"] = False
                continue
            published = sn.get("publishedAt") or ""
            pub_dt = _parse_iso_date(published) if published else None
            if cursor_dt and pub_dt and pub_dt > cursor_dt:
                all_past_cursor = False
            if not channel_title:
                channel_title = sn.get("channelTitle") or sn.get("videoOwnerChannelTitle") or ""
            entries.append({
                "video_id": video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "published_at": published,
                "channel_id": channel_id,
            })
        if cursor_dt and all_past_cursor and items:
            break
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break
    return entries, channel_title, uploads_id or ""


def get_url_list_from_channel_crawl(
    base_path: str,
    config: dict,
    output_df,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """
    Build URL list from channel crawl (RSS + last_processed + optional backfill).
    Excludes video IDs already in output_df.
    Returns (url_list, meta_list) where meta_list[i] = {url, published_at, channel_id} for url_list[i].
    """
    import pandas as pd
    try:
        channels = load_channel_df(base_path)
    except CoverageStateReadError:
        raise
    except Exception as exc:
        raise CoverageStateReadError("channel_df", os.path.join(base_path, CHANNEL_DF_FILENAME), exc) from exc
    if not channels:
        logger.info("channel_crawl: no channels loaded from channel_df.csv")
        return [], []
    logger.info("channel_crawl: loaded %d channels from channel_df.csv", len(channels))

    backfill = config.get("CHANNEL_BACKFILL") or False
    start_date_s = (config.get("CHANNEL_START_DATE") or "").strip()
    end_date_s = (config.get("CHANNEL_END_DATE") or "").strip()
    if backfill and not end_date_s:
        raise ValueError("CHANNEL_BACKFILL=true requires CHANNEL_END_DATE to be set.")

    done_v_ids = set()
    if output_df is not None and hasattr(output_df, "columns") and "v_id" in output_df.columns:
        done_v_ids = set(output_df["v_id"].astype(str).str.strip())

    all_meta = []
    for idx, ch in enumerate(channels, start=1):
        cid = ch["channel_id"]
        ch_name = (ch.get("channel_name") or "").strip() or "(no_name)"
        ch_url = (ch.get("channel_url") or "").strip()
        last_s = (ch.get("last_processed_published_at") or "").strip()
        last_dt = _parse_iso_date(last_s) if last_s else None
        logger.info(
            "channel_crawl: [%d/%d] channel=%s cid=%s last_processed=%s",
            idx,
            len(channels),
            ch_name,
            cid,
            last_s or "(empty)",
        )
        if ch_url:
            logger.info("channel_crawl:   source channel_url=%s", ch_url)

        if not backfill and not last_s:
            logger.warning(
                "channel_df: last_processed_published_at is required when CHANNEL_BACKFILL is false; "
                "skipping channel: %s",
                ch.get("channel_url", cid)[:80],
            )
            continue

        api_key = (config.get("YOUTUBE_API_KEY") or "").strip()
        if not api_key:
            raise ValueError("CHANNEL_CRAWL requires YOUTUBE_API_KEY in .env. See docs/YOUTUBE_API_SETUP.md")
        uploads_id = ch.get("uploads_playlist_id") or None
        if uploads_id and not _is_valid_uploads_playlist_id(uploads_id):
            uploads_id = None
        entries, feed_title, uploads_id_returned = fetch_channel_via_api(
            api_key, cid, uploads_id=uploads_id, cursor_dt=last_dt if not backfill else None
        )
        if uploads_id_returned:
            ch["uploads_playlist_id"] = uploads_id_returned
        logger.info("channel_crawl:   fetched %d videos from API for cid=%s", len(entries), cid)
        if not ch.get("channel_name") and feed_title:
            ch["channel_name"] = feed_title
        accepted_before = len(all_meta)
        for e in entries:
            if e["video_id"] in done_v_ids:
                continue
            pub_s = e.get("published_at") or ""
            pub_dt = _parse_iso_date(pub_s) if pub_s else None

            if not backfill:
                if last_dt and pub_dt and pub_dt <= last_dt:
                    continue
            else:
                end_dt = _parse_iso_date(end_date_s)
                if not end_dt:
                    continue
                if pub_dt and pub_dt > end_dt:
                    continue
                if start_date_s:
                    start_dt = _parse_iso_date(start_date_s)
                    if start_dt and pub_dt and pub_dt < start_dt:
                        continue
            all_meta.append(e)
        accepted_now = len(all_meta) - accepted_before
        logger.info("channel_crawl:   accepted %d videos after filters for cid=%s", accepted_now, cid)

    # Persist channel_name filled from RSS (for rows that had empty channel_name)
    save_channel_df(base_path, channels)

    # Dedupe by video_id, keep first (oldest published if sorted)
    seen = set()
    unique = []
    for m in all_meta:
        vid = m["video_id"]
        if vid in seen:
            continue
        seen.add(vid)
        unique.append(m)

    # Sort by published_at ascending (oldest first)
    def _sort_key(m):
        dt = _parse_iso_date(m.get("published_at") or "")
        return (dt or datetime.min).timestamp()

    before_dedupe = len(all_meta)
    unique.sort(key=_sort_key)
    url_list = [m["url"] for m in unique]
    meta_list = [{"url": m["url"], "published_at": m.get("published_at", ""), "channel_id": m["channel_id"]} for m in unique]
    logger.info(
        "channel_crawl: total selected videos=%d (before_dedupe=%d, after_dedupe=%d)",
        len(url_list),
        before_dedupe,
        len(unique),
    )
    if url_list:
        preview_n = min(10, len(url_list))
        logger.info("channel_crawl: URL preview (first %d)", preview_n)
        for i in range(preview_n):
            m = meta_list[i]
            logger.info(
                "channel_crawl:   [%d] %s | published_at=%s | channel_id=%s",
                i + 1,
                m["url"],
                m.get("published_at", ""),
                m.get("channel_id", ""),
            )
    return url_list, meta_list


def inventory_cutoff_snapshot(base_path: str, config: dict) -> dict:
    """Capture the configured producer discovery boundary without external calls."""
    backfill = bool(config.get("CHANNEL_BACKFILL") or False)
    empty_cursor_backfill = {
        channel_id.strip()
        for channel_id in os.getenv("P03_CHANNEL_EMPTY_CURSOR_BACKFILL", "").split(",")
        if channel_id.strip()
    }
    channels = load_channel_df(base_path)
    cursors = {}
    for channel in channels:
        cid = str(channel.get("channel_id") or "").strip()
        if not cid:
            continue
        last_discovered = (channel.get("last_discovered_published_at") or "").strip()
        last_processed = (channel.get("last_processed_published_at") or "").strip()
        empty_backfill = cid in empty_cursor_backfill and not last_discovered and not last_processed
        effective_cursor = last_discovered if _parse_iso_date(last_discovered) else last_processed
        effective_cursor_valid = bool(effective_cursor and _parse_iso_date(effective_cursor))
        cursors[cid] = {
            "exclusive_after": None if backfill or empty_backfill or not effective_cursor_valid else effective_cursor,
            "empty_cursor_backfill": bool(empty_backfill),
            "invalid_cursor": bool(not backfill and not empty_backfill and (last_discovered or last_processed)
                                    and not effective_cursor_valid),
        }
    return {
        "mode": "backfill" if backfill else "channel_cursor",
        "backfill_start": (config.get("CHANNEL_START_DATE") or "").strip() or None,
        "backfill_end": (config.get("CHANNEL_END_DATE") or "").strip() or None,
        "channels": cursors,
        "manual_since": (os.getenv("P03_MANUAL_SINCE") or "").strip() or None,
        "sheet_import_since": (os.getenv("P03_SHEET_IMPORT_SINCE") or "").strip() or None,
        "selected_max": config.get("MAX_VIDEOS"),
    }


def _select_for_run(queue_df, max_retries: int, config: dict, discovery_report: Optional[Dict[str, Any]]):
    """Select this run's candidates and report the retry backlog behind them."""
    if discovery_report is not None:
        discovery_report["retry_schedule"] = retry_schedule_counts(queue_df, max_retries)
    return select_process_candidates(
        queue_df, max_retries, config.get("LIVE_RETRY_MIN_INTERVAL_MIN", 60), None,
        config.get("RETRY_MAX_PER_RUN", 10), str(config.get("VIDEO_ID_FILTER") or "").strip(),
    )


def build_queue_and_get_candidates(
    base_path: str,
    config: dict,
    output_df,
    has_drive_canonical=None,
    discovery_report: Optional[Dict[str, Any]] = None,
):
    """
    Channel crawl discovery -> queue persistence -> candidate selection.
    Returns (queue_df, candidates_df, shorts_rows_for_output_df).
    """
    import pandas as pd

    report_requested = discovery_report is not None
    if discovery_report is None:
        discovery_report = {}
    channel_requeue_unpublished = {
        channel_id.strip()
        for channel_id in os.getenv("P03_CHANNEL_REQUEUE_UNPUBLISHED", "").split(",")
        if channel_id.strip()
    }

    reuse_batch_ledger = bool(
        discovery_report is not None and discovery_report.pop("_coverage_ledger_created_at_batch", False)
    )
    coverage_ledger = (
        discovery_report.get("coverage_ledger")
        if reuse_batch_ledger and discovery_report is not None else None
    )
    if not isinstance(coverage_ledger, BatchCoverageLedger):
        coverage_ledger = BatchCoverageLedger()

    channels = load_channel_df(base_path)
    if discovery_report is not None:
        discovery_report.clear()
        discovery_report.update({
            "enabled": True,
            "channel_count": len(channels),
            "channels_succeeded": 0,
            "channels_failed": [],
            "cursor_blocked_channels": [],
            "unresolved": 0,
            "channel_unresolved": 0,
            "coverage_ledger": coverage_ledger,
            "coverage_anomalies": 0,
            "coverage_unresolved": 0,
            "coverage_pending": 0,
            "queue_scope_unresolved": 0,
            "unresolved_channels": [],
            "complete": False,
            "discovery_complete": False,
            "cutoff": inventory_cutoff_snapshot(base_path, config) if report_requested else None,
        })
    if not channels:
        logger.info("channel_crawl: no channels loaded from channel_df.csv")
        q = load_crawl_queue_df(base_path)
        if discovery_report is not None:
            _declare_inventory_queue_rows(discovery_report, q)
        q = reconcile_queue_with_output_df(
            q, output_df, channel_requeue_unpublished, has_drive_canonical,
            int(config.get("CRAWL_QUEUE_MAX_RETRIES", 3) or 3),
        )
        q = expire_live_replay_rows(q, config.get("LIVE_REPLAY_WAIT_HOURS", 72))
        q = schedule_unspaced_retries(q, output_df, int(config.get("CRAWL_QUEUE_MAX_RETRIES", 3) or 3))
        if discovery_report is not None:
            _record_inventory_queue_scope(
                discovery_report, q, int(config.get("CRAWL_QUEUE_MAX_RETRIES", 3) or 3), output_df
            )
            discovery_report["discovery_complete"] = False
            _sync_coverage_report(discovery_report)
            discovery_report["complete"] = False
        save_crawl_queue_df(base_path, q)
        return q, _select_for_run(q, int(config.get("CRAWL_QUEUE_MAX_RETRIES", 3)), config, discovery_report), []

    logger.info("channel_crawl: loaded %d channels from channel_df.csv", len(channels))
    queue_df = load_crawl_queue_df(base_path)
    if discovery_report is not None:
        _declare_inventory_queue_rows(discovery_report, queue_df)
    max_retries = int(config.get("CRAWL_QUEUE_MAX_RETRIES", 3) or 3)
    queue_df = reconcile_queue_with_output_df(
        queue_df, output_df, channel_requeue_unpublished, has_drive_canonical, max_retries
    )
    queue_df = expire_live_replay_rows(queue_df, config.get("LIVE_REPLAY_WAIT_HOURS", 72))
    queue_df = schedule_unspaced_retries(queue_df, output_df, max_retries)

    backfill = bool(config.get("CHANNEL_BACKFILL") or False)
    start_date_s = (config.get("CHANNEL_START_DATE") or "").strip()
    end_date_s = (config.get("CHANNEL_END_DATE") or "").strip()
    empty_cursor_backfill = {
        channel_id.strip()
        for channel_id in os.getenv("P03_CHANNEL_EMPTY_CURSOR_BACKFILL", "").split(",")
        if channel_id.strip()
    }
    if backfill and not end_date_s:
        raise ValueError("CHANNEL_BACKFILL=true requires CHANNEL_END_DATE to be set.")

    shorts_minutes = int(config.get("FILTERING_SHORTS_MINUTES", 3) or 0)
    shorts_seconds_threshold = shorts_minutes * 60
    api_key = (config.get("YOUTUBE_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("CHANNEL_CRAWL requires YOUTUBE_API_KEY in .env. See docs/YOUTUBE_API_SETUP.md")

    done_v_ids = set()
    output_status_by_vid = {}
    if output_df is not None and hasattr(output_df, "columns") and "v_id" in output_df.columns:
        done_v_ids = set(output_df["v_id"].astype(str).str.strip())
        if "status" in output_df.columns:
            statuses = output_df[["v_id", "status"]].copy()
            statuses["v_id"] = statuses["v_id"].astype(str).str.strip()
            statuses["status"] = statuses["status"].astype(str).str.strip()
            output_status_by_vid = dict(zip(statuses["v_id"], statuses["status"]))

    queue_video_ids = set()
    if queue_df is not None and len(queue_df) > 0 and "video_id" in queue_df.columns:
        queue_video_ids = set(queue_df["video_id"].astype(str).str.strip())

    if discovery_report is not None:
        _record_inventory_queue_scope(discovery_report, queue_df, max_retries, output_df)

    discovered_rows: List[Dict[str, Any]] = []
    shorts_rows_for_output_df: List[Dict[str, str]] = []
    discovered_cursor_updates: Dict[str, str] = {}
    now_iso = _now_iso()
    filter_totals = dict.fromkeys(("fetched", "new", "cursor_filtered", "already_done", "in_queue", "invalid"), 0)

    def log_filter_reasons(cid, reasons):
        for reason, count in reasons.items():
            filter_totals[reason] += count
        logger.info(
            "channel_crawl:   filter_reasons cid=%s fetched=%d new=%d cursor_filtered=%d already_done=%d in_queue=%d invalid=%d",
            cid, *reasons.values(),
        )

    for idx, ch in enumerate(channels, start=1):
        cid = str(ch.get("channel_id") or "").strip()
        filter_reasons = dict.fromkeys(filter_totals, 0)
        ch_name = (ch.get("channel_name") or "").strip() or "(no_name)"
        ch_usage = (ch.get("usage_channel") or "").strip()
        ch_url = (ch.get("channel_url") or "").strip()
        last_processed_s = (ch.get("last_processed_published_at") or "").strip()
        last_discovered_s = (ch.get("last_discovered_published_at") or "").strip()

        logger.info(
            "channel_crawl: [%d/%d] channel=%s cid=%s last_processed=%s last_discovered=%s",
            idx,
            len(channels),
            ch_name,
            cid,
            last_processed_s or "(empty)",
            last_discovered_s or "(empty)",
        )
        if ch_url:
            logger.info("channel_crawl:   source channel_url=%s", ch_url)

        if not _is_valid_channel_id(cid):
            logger.warning("channel_df: unresolved configured channel URL: %s", ch_url[:80] or "(blank URL)")
            if discovery_report is not None:
                _add_channel_unresolved(discovery_report)
                discovery_report["channels_failed"].append(ch_url or f"row:{idx}")
                discovery_report["unresolved_channels"].append({
                    "channel_url": ch_url,
                    "reason": "channel_id_unresolved",
                })
            log_filter_reasons(cid, filter_reasons)
            continue

        channel_empty_backfill = (
            cid in empty_cursor_backfill and not last_discovered_s and not last_processed_s
        )
        if not backfill and not channel_empty_backfill and not last_discovered_s and not last_processed_s:
            logger.warning(
                "channel_df: last_processed_published_at/last_discovered_published_at is required when CHANNEL_BACKFILL is false; "
                "skipping channel: %s",
                ch.get("channel_url", cid)[:80],
            )
            if discovery_report is not None:
                discovery_report["channels_failed"].append(cid)
                discovery_report["cursor_blocked_channels"].append(cid)
                _add_channel_unresolved(discovery_report)
            log_filter_reasons(cid, filter_reasons)
            continue

        cursor_dt = _parse_iso_date(last_discovered_s) if last_discovered_s else None
        if not cursor_dt and last_processed_s:
            cursor_dt = _parse_iso_date(last_processed_s)
        if not backfill and not channel_empty_backfill and (last_discovered_s or last_processed_s) and not cursor_dt:
            logger.warning("channel_df: invalid discovery cursor; skipping channel: %s", cid)
            if discovery_report is not None:
                discovery_report["channels_failed"].append(cid)
                discovery_report["cursor_blocked_channels"].append(cid)
                _add_channel_unresolved(discovery_report)
            log_filter_reasons(cid, filter_reasons)
            continue
        uploads_id = ch.get("uploads_playlist_id") or None
        if uploads_id and not _is_valid_uploads_playlist_id(uploads_id):
            uploads_id = None

        unresolved_before_fetch = coverage_ledger.unresolved_count
        channel_discovery = {
            "complete": True,
            "unresolved": 0,
            "_coverage_ledger": coverage_ledger,
        }
        try:
            try:
                entries, feed_title, uploads_id_returned = fetch_channel_via_api(
                    api_key, cid, uploads_id=uploads_id,
                    cursor_dt=cursor_dt if not backfill and not channel_empty_backfill else None,
                    discovery_status=channel_discovery,
                )
            except TypeError as exc:
                # Older integrations/tests may replace the fetcher with the
                # original three-argument callable. A successful return from
                # that callable still proves that the fetch completed.
                if "discovery_status" not in str(exc):
                    raise
                entries, feed_title, uploads_id_returned = fetch_channel_via_api(
                    api_key, cid, uploads_id=uploads_id,
                    cursor_dt=cursor_dt if not backfill and not channel_empty_backfill else None,
                )
        except Exception as exc:
            logger.warning("channel_crawl: discovery failed for cid=%s: %s: %s", cid, type(exc).__name__, exc)
            entries, feed_title, uploads_id_returned = [], "", ""
            channel_discovery["complete"] = False
        if discovery_report is not None:
            fetch_unresolved = int(channel_discovery.get("unresolved", 0) or 0)
            ledger_unresolved = coverage_ledger.unresolved_count - unresolved_before_fetch
            if fetch_unresolved > ledger_unresolved:
                _add_channel_unresolved(discovery_report, fetch_unresolved - ledger_unresolved)
            if channel_discovery.get("complete"):
                discovery_report["channels_succeeded"] += 1
            else:
                discovery_report["channels_failed"].append(cid)
                # A malformed/unresolved item already represents the failed
                # discovery call in coverage counts; otherwise count the
                # failed channel discovery itself as one unresolved source.
                if fetch_unresolved == 0:
                    _add_channel_unresolved(discovery_report)
                discovery_report["unresolved_channels"].append({
                    "channel_url": ch_url,
                    "channel_id": cid,
                    "reason": "channel_discovery_failed",
                })
        if uploads_id_returned:
            ch["uploads_playlist_id"] = uploads_id_returned
        logger.info("channel_crawl:   fetched %d videos from API for cid=%s", len(entries), cid)
        filter_reasons["fetched"] = len(entries)
        if not ch.get("channel_name") and feed_title:
            ch["channel_name"] = feed_title
            ch_name = feed_title

        filtered_entries: List[Dict[str, Any]] = []
        seen_discovery_ids: set[str] = set()
        discovered_dt_max: Optional[datetime] = cursor_dt
        channel_cursor_safe = (
            bool(channel_discovery.get("complete")) and
            int(channel_discovery.get("unresolved", 0) or 0) == 0
        )

        for entry_index, e in enumerate(entries):
            if isinstance(e, dict):
                vid = coverage_ledger.normalize_video_id(e.get("video_id"))
                malformed_row = ""
            else:
                vid = ""
                malformed_row = "malformed_discovery_row"
            coverage_item_id = coverage_ledger.declare(
                "discovery", vid, row_index=(cid, entry_index), anomaly=malformed_row,
            )
            if not isinstance(e, dict):
                channel_cursor_safe = False
                filter_reasons["invalid"] += 1
                continue
            if vid and vid in seen_discovery_ids:
                coverage_ledger.add_anomaly(
                    coverage_item_id, "duplicate_discovery_video_id", extra_unresolved=True,
                )
            elif vid:
                seen_discovery_ids.add(vid)
            if not VIDEO_ID_PATTERN.fullmatch(vid):
                channel_cursor_safe = False
                filter_reasons["invalid"] += 1
                continue

            pub_s = e.get("published_at") or ""
            pub_dt = _parse_iso_date(pub_s) if pub_s else None
            if not pub_dt:
                channel_cursor_safe = False
                filter_reasons["invalid"] += 1
                coverage_ledger.add_anomaly(coverage_item_id, "malformed_discovery_published_at")
                if coverage_ledger._item(coverage_item_id)["classification"] is None:
                    coverage_ledger.classify(
                        coverage_item_id, "unresolved", reason="malformed_discovery_published_at",
                    )
                continue

            if backfill:
                end_dt = _parse_iso_date(end_date_s)
                if not end_dt:
                    coverage_ledger.set_in_scope(coverage_item_id, False)
                    coverage_ledger.classify(
                        coverage_item_id, "already-processed-verified",
                        reason="outside_configured_discovery_window",
                    )
                    continue
                if pub_dt > end_dt:
                    coverage_ledger.set_in_scope(coverage_item_id, False)
                    coverage_ledger.classify(
                        coverage_item_id, "already-processed-verified",
                        reason="outside_configured_discovery_window",
                    )
                    continue
                if start_date_s:
                    start_dt = _parse_iso_date(start_date_s)
                    if start_dt and pub_dt < start_dt:
                        coverage_ledger.set_in_scope(coverage_item_id, False)
                        coverage_ledger.classify(
                            coverage_item_id, "already-processed-verified",
                            reason="outside_configured_discovery_window",
                        )
                        continue
            elif not channel_empty_backfill and cursor_dt and pub_dt <= cursor_dt:
                filter_reasons["cursor_filtered"] += 1
                queue_records = coverage_ledger._items_by_video_id.get(vid, ())
                prior_queue_classification = next((
                    item for item in queue_records
                    if item["source"] == "queue" and item["classification"] is not None
                ), None)
                if prior_queue_classification:
                    coverage_ledger.classify(
                        coverage_item_id,
                        prior_queue_classification["classification"],
                        reason="verified_existing_queue_row",
                        status=prior_queue_classification["status"],
                    )
                elif vid in done_v_ids:
                    status = str(output_status_by_vid.get(vid, "") or "").strip()
                    classification = _coverage_classification_for_status(
                        status, already_processed=True,
                    )
                    coverage_ledger.classify(
                        coverage_item_id, classification,
                        reason="verified_output_df_status", status=status,
                    )
                    if classification == "unresolved":
                        channel_cursor_safe = False
                else:
                    coverage_ledger.classify(
                        coverage_item_id, "unresolved",
                        reason="cursor_filtered_without_durable_record",
                    )
                    channel_cursor_safe = False
                continue

            if not discovered_dt_max or pub_dt > discovered_dt_max:
                discovered_dt_max = pub_dt

            if vid in done_v_ids:
                retry_unpublished = (
                    cid in channel_requeue_unpublished
                    and output_status_by_vid.get(vid, "") == "unknown"
                    and has_drive_canonical is not None
                    and not has_drive_canonical(vid)
                )
                retry_live_replay = output_status_by_vid.get(vid, "") == LIVE_SCHEDULED_STATUS
                if not retry_unpublished and not retry_live_replay:
                    filter_reasons["already_done"] += 1
                    if vid not in queue_video_ids:
                        status = str(output_status_by_vid.get(vid, "") or "").strip()
                        classification = _coverage_classification_for_status(
                            status, already_processed=True,
                        )
                        coverage_ledger.classify_video_id(
                            vid, classification, reason="verified_output_df_status", status=status,
                        )
                        if classification == "unresolved":
                            channel_cursor_safe = False
                    continue
            if vid in queue_video_ids:
                filter_reasons["in_queue"] += 1
                continue
            if coverage_ledger._item(coverage_item_id)["anomaly"]:
                filter_reasons["invalid"] += 1
                continue
            filtered_entries.append(e)
            filter_reasons["new"] += 1

        log_filter_reasons(cid, filter_reasons)

        if not channel_cursor_safe and discovery_report is not None:
            blocked = discovery_report.setdefault("cursor_blocked_channels", [])
            if cid not in blocked:
                blocked.append(cid)

        if channel_cursor_safe and discovered_dt_max and (
            not last_discovered_s or discovered_dt_max > (_parse_iso_date(last_discovered_s) or datetime.min)
        ):
            discovered_cursor_updates[cid] = discovered_dt_max.strftime("%Y-%m-%dT%H:%M:%SZ")

        if not filtered_entries:
            logger.info("channel_crawl:   accepted 0 videos after dedupe/date/output filters for cid=%s", cid)
            continue

        duration_map: Dict[str, str] = {}
        default_audio_lang_map: Dict[str, str] = {}
        if shorts_seconds_threshold > 0:
            duration_map, default_audio_lang_map = _fetch_video_durations(
                api_key, [str(x.get("video_id", "")) for x in filtered_entries]
            )

        accepted = 0
        shorts_skipped = 0
        for e in filtered_entries:
            vid = str(e.get("video_id") or "").strip()
            url = str(e.get("url") or "").strip()
            pub_s = str(e.get("published_at") or "").strip()
            duration_iso = duration_map.get(vid, "")
            default_audio_lang = default_audio_lang_map.get(vid, "")
            is_shorts = False
            if shorts_seconds_threshold > 0 and duration_iso:
                sec = _parse_duration_to_seconds(duration_iso)
                # YouTube can report PT0S while processing a live replay. Keep that
                # deferred item eligible until metadata contains a real duration.
                replay_pending = output_status_by_vid.get(vid, "") == LIVE_SCHEDULED_STATUS
                is_shorts = bool(
                    sec is not None
                    and sec <= shorts_seconds_threshold
                    and not (replay_pending and sec <= 0)
                )
            if is_shorts:
                shorts_skipped += 1
                # Persist shorts as done in queue and also mark output_df with passed_shorts.
                discovered_rows.append({
                    "video_id": vid,
                    "url": url,
                    "channel_id": cid,
                    "channel_url": ch_url,
                    "channel_name": ch_name,
                    "usage_channel": ch_usage,
                    "published_at": pub_s,
                    "status": "done",
                    "retry_count": 0,
                    "last_error": SHORTS_STATUS,
                    "discovered_at": now_iso,
                    "last_attempted_at": now_iso,
                    "done_at": now_iso,
                    "is_shorts": "true",
                    "duration_iso": duration_iso,
                    "default_audio_lang": default_audio_lang,
                    "auto_sub_only": (ch.get("auto_sub_only") or "").strip(),
                })
                shorts_rows_for_output_df.append({
                    "date": datetime.today().strftime("%Y-%m-%d"),
                    "url": url,
                    "v_id": vid,
                    "status": SHORTS_STATUS,
                })
                queue_video_ids.add(vid)
                continue

            discovered_rows.append({
                "video_id": vid,
                "url": url,
                "channel_id": cid,
                "channel_url": ch_url,
                "channel_name": ch_name,
                "usage_channel": ch_usage,
                "published_at": pub_s,
                "status": "queued",
                "retry_count": 0,
                "last_error": (
                    LIVE_SCHEDULED_STATUS
                    if output_status_by_vid.get(vid, "") == LIVE_SCHEDULED_STATUS
                    else ""
                ),
                "discovered_at": now_iso,
                "last_attempted_at": "",
                "done_at": "",
                "is_shorts": "false",
                "duration_iso": duration_iso,
                "default_audio_lang": default_audio_lang,
                "auto_sub_only": (ch.get("auto_sub_only") or "").strip(),
                "obsidian": (ch.get("obsidian") or "").strip(),
            })
            queue_video_ids.add(vid)
            accepted += 1

        logger.info(
            "channel_crawl:   accepted %d videos (shorts_skipped=%d) for cid=%s",
            accepted,
            shorts_skipped,
            cid,
        )

    logger.info(
        "channel_crawl: filter_reasons_total fetched=%d new=%d cursor_filtered=%d already_done=%d in_queue=%d invalid=%d",
        *filter_totals.values(),
    )
    if discovered_rows:
        add_df = pd.DataFrame(discovered_rows)
        queue_df = pd.concat([queue_df, add_df], ignore_index=True)

    # Final queue dedupe by video_id (keep first discovered row)
    if len(queue_df) > 0:
        queue_df["video_id"] = queue_df["video_id"].map(coverage_ledger.normalize_video_id)
        queue_df = queue_df[queue_df["video_id"].map(
            lambda value: bool(VIDEO_ID_PATTERN.fullmatch(value))
        )]
        queue_df = queue_df.drop_duplicates(subset=["video_id"], keep="first")
        # Backfill usage_channel for rows with empty (from channel_df by channel_id)
        if "usage_channel" not in queue_df.columns:
            queue_df["usage_channel"] = ""
        cid_to_usage = {
            str(ch.get("channel_id") or "").strip(): str(ch.get("usage_channel") or "").strip()
            for ch in channels
            if str(ch.get("channel_id") or "").strip()
        }
        for idx, row in queue_df.iterrows():
            usage = str(row.get("usage_channel") or "").strip()
            cid = str(row.get("channel_id") or "").strip()
            if not usage and cid:
                u = cid_to_usage.get(cid, "")
                if u:
                    queue_df.at[idx, "usage_channel"] = u

        # Latest channel policy wins, keyed by stable channel_id only (never title/alias).
        cid_to_obsidian = {
            str(ch.get("channel_id") or "").strip(): str(ch.get("obsidian") or "").strip()
            for ch in channels
            if str(ch.get("channel_id") or "").strip()
        }
        q_cids = queue_df["channel_id"].astype(str).str.strip()
        known = q_cids.isin(cid_to_obsidian.keys())
        queue_df["obsidian"] = queue_df["obsidian"].where(~known, q_cids.map(cid_to_obsidian)).fillna("")

    queue_persisted = False
    cursors_persisted = False
    queue_save_error = None
    try:
        # The queue is the durable record of discovered sources. Commit and
        # read it back before moving the discovery cursor past those sources.
        save_crawl_queue_df(base_path, queue_df)
        persisted_queue = load_crawl_queue_df(base_path)
        expected_ids = set(queue_df["video_id"].astype(str).str.strip()) if len(queue_df) else set()
        persisted_ids = (
            set(persisted_queue["video_id"].astype(str).str.strip())
            if persisted_queue is not None and len(persisted_queue) and "video_id" in persisted_queue.columns
            else set()
        )
        if persisted_ids != expected_ids:
            raise RuntimeError(
                f"crawl queue readback mismatch: expected {len(expected_ids)} video IDs, "
                f"read {len(persisted_ids)}"
            )
        queue_persisted = True
    except Exception as exc:
        queue_save_error = exc
        logger.warning("channel_crawl: queue persistence/readback failed; discovery cursors not advanced: %s: %s",
                       type(exc).__name__, exc)

    if queue_persisted:
        for ch in channels:
            cid = str(ch.get("channel_id") or "").strip()
            if cid in discovered_cursor_updates:
                ch["last_discovered_published_at"] = discovered_cursor_updates[cid]
        try:
            # This save intentionally follows the verified queue commit. If the
            # process stops before or during this write, the next run safely
            # rediscovers and deduplicates the already-persisted queue rows.
            save_channel_df(base_path, channels)
            cursors_persisted = True
        except Exception as exc:
            logger.warning("channel_crawl: channel cursor save failed after queue commit: %s: %s",
                           type(exc).__name__, exc)
            queue_save_error = exc

    discovery_complete = False
    if discovery_report is not None:
        discovery_report["queue_persisted"] = queue_persisted
        discovery_report["cursors_persisted"] = cursors_persisted
        if not queue_persisted or not cursors_persisted:
            discovery_report["queue_persistence_error"] = (
                f"{type(queue_save_error).__name__}: {queue_save_error}"
                if queue_save_error else "queue or cursor persistence did not complete"
            )
            for cid in discovered_cursor_updates:
                if cid not in discovery_report["channels_failed"]:
                    discovery_report["channels_failed"].append(cid)
                if cid not in discovery_report["cursor_blocked_channels"]:
                    discovery_report["cursor_blocked_channels"].append(cid)
            discovery_complete = False
        else:
            discovery_report["queue_persisted"] = True
            discovery_complete = bool(
                discovery_report.get("channel_count", 0) > 0 and
                discovery_report.get("channels_succeeded", 0) == discovery_report.get("channel_count", 0) and
                not discovery_report.get("channels_failed") and
                int(discovery_report.get("channel_unresolved", 0)) == 0
            )
        discovery_report["discovery_complete"] = discovery_complete

    candidates_df = _select_for_run(queue_df, max_retries, config, discovery_report)
    if discovery_report is not None:
        _sync_coverage_report(discovery_report)
        discovery_report["complete"] = bool(discovery_complete and coverage_ledger.is_complete())
    logger.info(
        "channel_crawl: queue persisted. total=%d, candidates=%d",
        len(queue_df),
        len(candidates_df),
    )
    if len(candidates_df) > 0:
        preview_n = min(10, len(candidates_df))
        logger.info("channel_crawl: queue candidate preview (first %d)", preview_n)
        for i in range(preview_n):
            r = candidates_df.iloc[i]
            logger.info(
                "channel_crawl:   [%d] %s | vid=%s | status=%s | retry=%s",
                i + 1,
                r.get("url", ""),
                r.get("video_id", ""),
                r.get("status", ""),
                r.get("retry_count", 0),
            )
    return queue_df, candidates_df, shorts_rows_for_output_df


def _coverage_ledger_for_report(report: Dict[str, Any]) -> BatchCoverageLedger:
    ledger = report.get("coverage_ledger")
    if not isinstance(ledger, BatchCoverageLedger):
        ledger = BatchCoverageLedger()
        report["coverage_ledger"] = ledger
    return ledger


def _declare_inventory_queue_rows(report: Dict[str, Any], queue_df) -> None:
    """Declare every raw queue row before reconciliation, cleanup, or dedupe."""
    ledger = _coverage_ledger_for_report(report)
    if report.get("_queue_scope_declared"):
        return
    seen = set()
    if queue_df is not None and len(queue_df) > 0:
        for row_index, row in queue_df.iterrows():
            video_id = ledger.normalize_video_id(row.get("video_id"))
            anomaly = ""
            duplicate = bool(video_id and VIDEO_ID_PATTERN.fullmatch(video_id) and video_id in seen)
            if duplicate:
                anomaly = "duplicate_queue_video_id"
            elif video_id and VIDEO_ID_PATTERN.fullmatch(video_id):
                seen.add(video_id)
            elif not video_id:
                anomaly = "blank_queue_video_id"
            else:
                anomaly = "malformed_queue_video_id"
            ledger.declare(
                "queue", video_id, row_index=row_index, anomaly=anomaly,
                anomaly_is_extra_unresolved=duplicate,
            )
    report["_queue_scope_declared"] = True
    _sync_coverage_report(report)


def _add_channel_unresolved(report: Dict[str, Any], count: int = 1) -> None:
    count = max(0, int(count or 0))
    if not count:
        return
    report["channel_unresolved"] = int(report.get("channel_unresolved", 0) or 0) + count
    report["unresolved"] = int(report.get("unresolved", 0) or 0) + count


def _sync_coverage_report(report: Dict[str, Any]) -> None:
    """Publish monotonic ledger counters and union scope without replacing evidence."""
    ledger = _coverage_ledger_for_report(report)
    report["coverage_anomalies"] = max(
        int(report.get("coverage_anomalies", 0) or 0), ledger.anomaly_count,
    )
    report["coverage_unresolved"] = max(
        int(report.get("coverage_unresolved", 0) or 0), ledger.unresolved_count,
    )
    report["queue_scope_unresolved"] = max(
        int(report.get("queue_scope_unresolved", 0) or 0), ledger.extra_unresolved(),
    )
    report["unresolved"] = max(
        int(report.get("unresolved", 0) or 0),
        int(report.get("channel_unresolved", 0) or 0) + ledger.unresolved_count,
    )
    report["coverage_pending"] = ledger.pending_count()
    report["coverage_complete"] = ledger.is_complete()
    existing_ids = set(report.get("queue_scope_video_ids") or ())
    existing_ids.update(ledger.scoped_video_ids())
    report["queue_scope_video_ids"] = sorted(existing_ids)
    existing_outcomes = dict(report.get("queue_scope_outcomes") or {})
    retry_exhausted = set(report.get("retry_exhausted_video_ids") or ())
    for item in ledger.items:
        video_id = item["video_id"]
        if not item["in_scope"] or not VIDEO_ID_PATTERN.fullmatch(video_id):
            continue
        status = item.get("status") or ""
        if status:
            existing_outcomes[video_id] = status
            if status == "retry_exhausted":
                retry_exhausted.add(video_id)
        elif item["classification"] == "failed" and item.get("reason") == "retry_exhausted":
            existing_outcomes[video_id] = "retry_exhausted"
            retry_exhausted.add(video_id)
    report["queue_scope_outcomes"] = existing_outcomes
    report["retry_exhausted_video_ids"] = sorted(retry_exhausted)


def _record_inventory_queue_scope(
    report: Dict[str, Any], queue_df, max_retries: int, output_df=None,
) -> None:
    """Classify queue declarations from reconciled queue and durable output state."""
    ledger = _coverage_ledger_for_report(report)
    _declare_inventory_queue_rows(report, queue_df)
    output_status_by_vid = {}
    if output_df is not None and {"v_id", "status"}.issubset(getattr(output_df, "columns", ())):
        output_ids = output_df["v_id"].map(ledger.normalize_video_id)
        output_status_by_vid = dict(zip(output_ids, output_df["status"]))
    if queue_df is not None and len(queue_df) > 0:
        def _retry_count(value):
            try:
                return max(0, int(float(value)))
            except (TypeError, ValueError, OverflowError):
                return 0

        for row_index, row in queue_df.iterrows():
            video_id = ledger.normalize_video_id(row.get("video_id"))
            if not VIDEO_ID_PATTERN.fullmatch(video_id):
                continue
            state = str(row.get("status") or "").strip().casefold()
            status = ""
            if state == "done":
                status = str(output_status_by_vid.get(video_id, "") or "").strip()
                if not status:
                    status = "unresolved"
            elif state == "failed" and (
                _cell_text(row.get("terminal_reason"))
                or (_cell_text(row.get("last_error")) != NO_AUTO_CAPTION_STATUS
                    and _retry_count(row.get("retry_count")) >= max_retries)
            ):
                status = "retry_exhausted"
            elif state in {
                "success", "already_existed", "oversized_file", SHORTS_STATUS, "short",
                VIDEO_UNAVAILABLE_STATUS, SKIPPED_AUTO_SUBS_ONLY_STATUS,
            }:
                status = state
            elif state not in {"queued", "failed"}:
                status = state or "unresolved"
            if not status:
                continue
            classification = _coverage_classification_for_status(
                status, already_processed=(state == "done"),
            )
            ledger.classify_source_row(
                "queue", row_index, classification,
                reason=("retry_exhausted" if status == "retry_exhausted" else "queue_output_status"),
                status=status,
            )
    _sync_coverage_report(report)


def update_channel_last_processed(
    base_path: str,
    url_list: List[str],
    meta_list: List[Dict[str, Any]],
    output_df_path: str,
    success_statuses: Tuple[str, ...] = ("success", "oversized_file", "already_existed"),
) -> None:
    """
    After processing, update channel_df last_processed_published_at per channel
    using the latest published_at among successfully processed videos (by url match).
    """
    import pandas as pd
    if not url_list or not meta_list or len(url_list) != len(meta_list):
        return
    try:
        for attempt in range(3):
            try:
                out = pd.read_csv(output_df_path, encoding="utf-8-sig")
                break
            except OSError as e:
                if getattr(e, "errno", None) == 11 and attempt < 2:
                    import time
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
    except Exception as e:
        logger.warning(f"Could not read output_df for channel update: {e}")
        return
    if "url" not in out.columns or "status" not in out.columns:
        return
    url_to_meta = {m["url"]: m for m in meta_list}
    channel_max = {}
    n = len(url_list)
    tail = out.tail(n)
    if len(tail) < n:
        return
    for i, url in enumerate(url_list):
        if i >= len(tail):
            break
        row = tail.iloc[i]
        if row.get("status") not in success_statuses:
            continue
        meta = url_to_meta.get(url)
        if not meta:
            continue
        cid = meta.get("channel_id", "")
        pub = meta.get("published_at", "")
        if not cid or not pub:
            continue
        dt = _parse_iso_date(pub)
        if not dt:
            continue
        if cid not in channel_max or dt > channel_max[cid]:
            channel_max[cid] = dt

    rows = load_channel_df(base_path)
    for r in rows:
        cid = r["channel_id"]
        if cid in channel_max:
            r["last_processed_published_at"] = channel_max[cid].strftime("%Y-%m-%dT%H:%M:%SZ")
    save_channel_df(base_path, rows)
