#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Speech-to-Text v4.1 - Main Script
YouTube 비디오를 다운로드하고 음성을 텍스트로 변환한 후 요약하여 마크다운으로 저장합니다.
"""

import os
import re
import sys
import subprocess
import time
import random
import logging
import json
import hashlib
import glob
import argparse
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass
from typing import Optional, Tuple, List
from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parent

# Load .env before resolving configuration.
load_dotenv(_PROJECT_ROOT / ".env")
try:
    os.chdir(_PROJECT_ROOT)
except OSError:
    pass  # launchd may lack Documents TCC; imports use __file__ dir via sys.path[0]
from config import (
    APP_VERSION,
    apply_work_path_scratch_env,
    get_config_dict,
    log_macos_deadlock_path_warnings,
    resolve_data_root,
)
from models_registry import p03_settings

from tqdm import tqdm
import pandas as pd
from openai import OpenAI

# launchd 환경에서 한글 출력을 위한 인코딩 설정
if sys.stdout.encoding != 'utf-8':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
if sys.stderr.encoding != 'utf-8':
    import io
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

import stt_function_v3 as stt
import channel_crawl
import manual_video_input
import processed_video_registry
from atomic_io import preserve_replace_permissions
from input_df_csv import read_input_df
from scripts import import_manual_urls_from_sheet
from filename_utils import fit_filename, parse_note_name, validate_llm_suffix
import run_lock
from run_record import RunRecord
from job_workspace import VideoJobWorkspace, cleanup_stale_jobs
from transcript_cache import (
    TranscriptCache,
    should_write_transcript_cache,
)
from scripts.note_catalog_utils import extract_vid_from_filename
from subtitle_lifecycle import (
    cleanup_expired_quarantine,
    delete_subtitle_file,
    quarantine_job_subtitles,
    cleanup_legacy_yt_subs,
)
from pipeline_models import VideoProcessResult
from pipeline_context import set_pipeline_context, clear_video_context, attach_pipeline_context_filter
from claim_manager import ClaimManager
from shared_state_writer import SharedStateWriter
from admission_limiter import DownloadAdmissionLimiter, ProviderCooldown
from preprocess_backend import create_transcript_preprocessor, TranscriptPreprocessor
from llm_responses import call_responses, ResponsesCallError
from runtime_resources import device_compute_route, get_device_semaphore
from p03_state_backup import backup_state
from scripts.drive_yt_summary.manifest import build_inventory_record, reconcile_inventory_scope, utc_now_iso
from concurrent.futures import ThreadPoolExecutor, as_completed


class VideoNotQueuedError(ValueError):
    """Explicit --video-id is absent from the selected queue."""


def _copy_video_config(config: dict) -> dict:
    """Copy worker settings while retaining a shared per-run JEV receipt list."""
    config.setdefault("_JEV_DRIVE_UPLOADS", [])
    return {**config}


def _record_jev_drive_upload(config: dict, receipt, name: str, summary: bytes) -> None:
    """Record a verified Drive summary upload for the batch-end JEV hook."""
    try:
        summary_id = (receipt or {}).get("summary", {}).get("id")
        uploads = config.get("_JEV_DRIVE_UPLOADS")
        if summary_id and uploads is not None:
            uploads.append((summary_id, name, summary))
    except Exception:
        pass  # optional classification bookkeeping must not affect a verified publish


def select_batch_manual_rows(data_root, manual_df, cutoff, max_rows, output_df, ledger,
                             exclude_ids=None, return_processed=False, skipped=None):
    """Select manual rows only when every processed-ID source is readable."""
    try:
        processed = processed_video_registry.processed_id_union(
            data_root, manual_video_input.normalize_youtube_url,
            output_df, ledger_df=ledger)
    except Exception as exc:
        logger.warning("Manual queue processed-state read/validation failed; manual admission is disabled: %s", exc)
        return ([], None) if return_processed else []
    processed |= set(exclude_ids or ())
    rows, _ = manual_video_input.select_manual_input_rows(
        manual_df, cutoff, max_rows, exclude_ids=processed, skipped=skipped)
    return (rows, processed) if return_processed else rows


def _apply_channel_video_metadata(
    video_config: dict, v_url: str, direct_input_set: set,
    url_to_obsidian_mirror: dict, url_to_default_audio_lang: dict,
    url_to_auto_subs_only: dict, url_to_usage_channel: dict, url_to_channel_id: dict,
    manual_video_ids: Optional[set] = None,
    manual_auto_subs_only_ids: Optional[set] = None,
) -> dict:
    """Apply per-video channel crawl metadata to the processing config."""
    video_config["obsidian_mirror"] = resolve_obsidian_mirror(
        v_url, direct_input_set, url_to_obsidian_mirror
    )
    if url_to_default_audio_lang and v_url in url_to_default_audio_lang:
        video_config["default_audio_lang"] = url_to_default_audio_lang[v_url]
    if url_to_auto_subs_only and v_url in url_to_auto_subs_only:
        video_config["auto_subs_only"] = True
    if url_to_usage_channel and v_url in url_to_usage_channel:
        video_config["usage_channel"] = url_to_usage_channel[v_url]
    if url_to_channel_id and v_url in url_to_channel_id:
        video_config["channel_id"] = url_to_channel_id[v_url]
    if v_url in direct_input_set:
        video_config["from_input"] = True
    try:
        video_id = stt.extract_youtube_id(v_url) or ""
    except (ValueError, TypeError):
        video_id = ""
    if video_id and manual_video_ids and video_id in manual_video_ids:
        video_config["manual_retry_no_auto_caption"] = True
    if video_id and manual_auto_subs_only_ids and video_id in manual_auto_subs_only_ids:
        video_config["auto_subs_only"] = True
    return video_config

# Configure logging
def setup_logging(log_dir: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration."""
    if log_dir is None:
        log_dir = str(_PROJECT_ROOT / "logs")
    os.makedirs(log_dir, exist_ok=True)
    
    log_file = os.path.join(log_dir, f"stt_{datetime.now().strftime('%Y%m%d')}.log")
    
    # Create root logger so logs from imported modules (e.g., channel_crawl) are visible.
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    
    # Remove existing handlers
    logger.handlers = []
    
    # File handler (always used)
    file_handler = logging.FileHandler(log_file, encoding='utf-8')
    file_handler.setLevel(logging.INFO)
    file_formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)
    
    # Console handler only when stdout is a real TTY (interactive). Under launchd/cron or
    # when stdout is redirected to a file (e.g. iCloud log), writing/flushing to it can
    # raise OSError [Errno 11]; skip StreamHandler so we only write to the log file.
    if sys.stdout.isatty():
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter(
            '%(asctime)s - %(levelname)s - %(message)s',
            datefmt='%H:%M:%S'
        )
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)
    
    return logger

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Main LLM output length target = token_range × concise input tokens
MAIN_LLM_TOKEN_RANGE = (1.5, 2.0)


@dataclass
class MainLlmConfig:
    """Primary main summarization LLM with optional fallback route."""

    primary_client: OpenAI
    primary_model: str
    primary_provider: str
    fallback_client: Optional[OpenAI] = None
    fallback_model: Optional[str] = None
    fallback_provider: Optional[str] = None

    @property
    def has_fallback(self) -> bool:
        return self.fallback_client is not None and bool(self.fallback_model)

    def summarize(
        self,
        transcription: str,
        filename: str,
        prompt: str,
        *,
        token_range=MAIN_LLM_TOKEN_RANGE,
        language: str = "Korean",
        style: str = "Markdown",
        model_used_callback=None,
    ) -> str:
        return stt.summarize_with_chunking(
            transcription=transcription,
            filename=filename,
            prompt=prompt,
            client=self.primary_client,
            token_range=token_range,
            language=language,
            style=style,
            model=self.primary_model,
            fallback_client=self.fallback_client,
            fallback_model=self.fallback_model,
            fallback_provider=self.fallback_provider,
            model_used_callback=model_used_callback,
            primary_provider=self.primary_provider,
        )


def failure_needs_long_cooldown(status: str, error_msg: Optional[str]) -> bool:
    """
    When True, apply FAILURE_WAIT_MULTIPLIER between videos (network / rate-limit / transient I/O).
    When False, use normal MIN/MAX wait (private/unavailable/subs quirks/mlx issues, etc.).
    Transient patterns are checked first so yt-dlp messages that end with a generic suffix
    still match (e.g. timeout + "Download failed after all retry attempts").
    """
    err = (error_msg or "").lower()
    st = (status or "").lower()

    transient_markers = (
        "429",
        "rate limit",
        "too many requests",
        "quota exceeded",
        "503",
        "502",
        "504",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "internal server error",
        "timeout",
        "timed out",
        "time out",
        "connection reset",
        "reset by peer",
        "broken pipe",
        "connection aborted",
        "connection refused",
        "network is unreachable",
        "no route to host",
        "temporary failure in name resolution",
        "name or service not known",
        "errno 11",
        "resource deadlock",
        "ssl",
        "certificate verify",
        "tls handshake",
        "403",
        "forbidden",
        "bot detection",
        "unable to connect",
        "connection error",
        "try again later",
        "http error 500",
    )
    if any(m in err for m in transient_markers):
        return True

    if st == "file_error" and ("errno 11" in err or "resource deadlock" in err):
        return True

    # Content / policy / clearly non-network: short cooldown
    short_markers = (
        "private",
        "members only",
        "members-only",
        "video unavailable",
        "this video is private",
        "video is private",
        "not available in your country",
        "removed by",
        "copyright",
        "blocked in your country",
        "sign in to confirm",
        "login required",
        "invalid api key",
        "no audio stream",
        "regexmatch",
        "uploader has not made",
        "age-restricted",
        "age restricted",
        "downloaded file not found after",  # post-download mismatch (not Errno 11)
        "yt-dlp is required for automatic captions",
        "exhausted retries without success",
    )
    if any(m in err for m in short_markers):
        return False

    # Generic message with no captured detail → short (avoid long idle)
    if err.strip() in ("", "download failed after all retry attempts"):
        return False

    # Unknown errors: prefer short cooldown (user preference: do not block batch for minutes)
    return False


LOCAL_BASE_PATH_DEFAULT = str(_PROJECT_ROOT)


def _append_llm_usage(data_root: str, record: dict, video_id: str) -> None:
    """Append token metadata only; transcript and model reasoning are never persisted."""
    os.makedirs(os.path.join(data_root, "logs"), exist_ok=True)
    row = dict(record)
    row["video_id"] = video_id
    row.setdefault("prompt_file", DIRECT_PROMPT_FILE)
    row.setdefault("prompt_sha256", DIRECT_PROMPT_SHA256)
    with open(os.path.join(data_root, "logs", "llm_usage.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _channel_extra_tags(usage_channel: str) -> list[str]:
    """Parse P03_CHANNEL_EXTRA_TAGS entries formatted as Channel:tag,tag."""
    tags: list[str] = []
    for entry in (os.getenv("P03_CHANNEL_EXTRA_TAGS") or "").split(";"):
        channel, sep, raw_tags = entry.partition(":")
        if sep and channel.strip().casefold() == (usage_channel or "").strip().casefold():
            tags.extend(tag.strip().lower() for tag in raw_tags.split(",") if tag.strip())
    return list(dict.fromkeys(tags))


def _tags_with_channel_extras(llm_tags: list[str], usage_channel: str) -> list[str]:
    """Keep configured channel tags ahead of model tags before frontmatter capping."""
    return list(dict.fromkeys([*_channel_extra_tags(usage_channel), *llm_tags]))


def _drive_canonical_relative_path(video_id: str, config: dict, base_path: str) -> Optional[str]:
    """Find a Drive note only by exact frontmatter or parsed filename identity."""
    if not video_id:
        return None

    def filename_matches(name: str) -> bool:
        parsed = parse_note_name(name)
        if parsed is not None:
            return parsed.video_id == video_id
        return extract_vid_from_filename(name) == video_id

    def frontmatter_matches(path: Path) -> bool:
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return False
        sections = raw.split("---", 2)
        if len(sections) < 3:
            return False
        match = re.search(r"(?m)^vid:\s*['\"]?([^\s'\"]+)['\"]?\s*$", sections[1])
        return bool(match and match.group(1) == video_id)

    def destination_matches(path: Path) -> bool:
        """Trust a state entry only when its destination identifies this video."""
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return False
        sections = raw.split("---", 2)
        if len(sections) >= 3:
            match = re.search(r"(?m)^vid:\s*['\"]?([^\s'\"]+)['\"]?\s*$", sections[1])
            if match:
                return match.group(1) == video_id
        return filename_matches(path.name)

    try:
        from scripts.drive_yt_summary.config import load_config as load_drive_config
        from scripts.drive_yt_summary.state import load_state

        drive_config = load_drive_config(
            config.get("BASE_PATH") or base_path,
            config.get("WORK_PATH"),
            config.get("OUTPUT_MD_PATH"),
        )
        state = load_state(drive_config.state_path)
        for rel, entry in sorted(state.files.items()):
            if (filename_matches(Path(rel).name)
                    or filename_matches(Path(entry.dest_path).name)):
                destination = Path(entry.dest_path)
                if destination.is_file() and destination_matches(destination):
                    return entry.relative_path or rel

        source_dir = drive_config.source_dir
        if source_dir.is_dir():
            for path in sorted(source_dir.glob("*.md")):
                if filename_matches(path.name):
                    # Recover the original relative path from the manifest/state when possible.
                    for rel, entry in sorted(state.files.items()):
                        if Path(entry.dest_path) == path:
                            return entry.relative_path or rel
                    return f"canonical/{path.name}"
                if frontmatter_matches(path):
                    for rel, entry in sorted(state.files.items()):
                        if Path(entry.dest_path) == path:
                            return entry.relative_path or rel
                    return f"canonical/{path.name}"

        # A manifest can outlive a missing state entry. Match its video_id/file pair,
        # then recover the relative path from state if it is still present there.
        manifest = drive_config.sync_root / "manifest.yaml"
        if manifest.is_file():
            try:
                import yaml
                items = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
                for item in items.get("items", []):
                    name = str(item.get("file", ""))
                    if not filename_matches(name):
                        continue
                    drive_path = (source_dir / name).resolve()
                    try:
                        drive_path.relative_to(source_dir.resolve())
                    except ValueError:
                        continue
                    if not drive_path.is_file():
                        continue
                    for rel, entry in sorted(state.files.items()):
                        if entry.drive_name == name or Path(entry.dest_path).name == name:
                            return entry.relative_path or rel
                    return f"canonical/{name}"
            except Exception:
                pass
    except Exception:
        return None
    return None


def _has_drive_canonical_for_video(video_id: str, config: dict, base_path: str) -> bool:
    return _drive_canonical_relative_path(video_id, config, base_path) is not None


def _find_exact_durable_full_transcript(output_full_path: str, video_id: str) -> Optional[str]:
    """Find a durable transcript whose parsed filename video ID matches exactly."""
    if not output_full_path or not video_id or not os.path.isdir(output_full_path):
        return None
    for path in sorted(glob.glob(os.path.join(output_full_path, f"*{video_id}*.txt"))):
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            continue
        name = os.path.basename(path)
        if "+vid-" in name:
            exact_segment = re.search(
                rf"\+vid-{re.escape(video_id)}(?:_full)?\.txt$", name
            )
            parsed_video_id = video_id if exact_segment else None
        else:
            parsed_video_id = extract_vid_from_filename(name)
        if parsed_video_id == video_id:
            return path
    return None


def _read_durable_full_transcript(output_full_path: str, video_id: str) -> tuple[Optional[str], Optional[str]]:
    """Return path and readable non-empty text; a present but unreadable file returns its path."""
    path = _find_exact_durable_full_transcript(output_full_path, video_id or "") if video_id else None
    if not path or not os.path.isfile(path):
        return None, None
    try:
        if os.path.getsize(path) <= 0:
            return path, None
        try:
            with open(path, "r", encoding="utf-8-sig") as transcript_file:
                text = transcript_file.read()
        except UnicodeError:
            with open(path, "r", encoding="utf-8") as transcript_file:
                text = transcript_file.read()
        return (path, text) if text.strip() else (path, None)
    except OSError:
        return path, None
    except UnicodeError:
        return path, None


def _should_retry_unknown_with_transcript(
    status: str, durable_full_path: Optional[str], video_id: str, config: dict, base_path: str
) -> bool:
    return bool(
        status == "unknown" and durable_full_path
        and not _has_drive_canonical_for_video(video_id, config, base_path)
    )


def _is_requeue_unpublished_video(video_id: str, config: dict, base_path: str) -> bool:
    channel_id = str(config.get("channel_id") or "").strip()
    allowed_channels = {
        item.strip()
        for item in os.getenv("P03_CHANNEL_REQUEUE_UNPUBLISHED", "").split(",")
        if item.strip()
    }
    return bool(
        channel_id in allowed_channels
        and video_id
        and not _has_drive_canonical_for_video(video_id, config, base_path)
    )


def run_direct_summary(client, transcription: str, filename: str, video_id: str, config: dict):
    """Fail closed above the configured raw-input ceiling, then make one Responses call."""
    try:
        raw_tokens = len(stt.tiktoken.get_encoding("cl100k_base").encode(transcription))
    except Exception as exc:
        raise ResponsesCallError("token_count_unavailable", f"cannot count raw input tokens: {type(exc).__name__}", None) from exc
    limit = int(config.get("DIRECT_MAX_INPUT_TOKENS", 200000))
    if raw_tokens > limit:
        raise ResponsesCallError("input_too_long", f"{raw_tokens} raw tokens exceeds limit {limit}; manual review required", None)
    return call_responses(
        client,
        model=config.get("DIRECT_LLM_MODEL", "gpt-6-luna"),
        instructions=DIRECT_LUNA_PROMPT,
        input_text=f"# {filename}\n\n{transcription}",
        source_text=transcription,
        effort=config.get("DIRECT_LLM_REASONING_EFFORT", "medium"),
        max_output_tokens=int(config.get("DIRECT_MAX_OUTPUT_TOKENS", 32000)),
        sample_video_id=video_id,
    )


def summarize_with_pipeline(mode: str, *, direct_client, main_llm, direct_transcription: str,
                            legacy_transcription: str, filename: str, video_id: str,
                            config: dict, prompt: str, model_used_callback=None):
    """Keep the legacy route isolated while selecting one direct Responses call when enabled."""
    if mode == "direct_luna":
        return run_direct_summary(direct_client, direct_transcription, filename, video_id, config)
    text = main_llm.summarize(
        transcription=legacy_transcription, filename=filename, prompt=prompt,
        token_range=list(MAIN_LLM_TOKEN_RANGE), language="Korean", style="Markdown",
        model_used_callback=model_used_callback,
    )
    return text, None


def load_config(*, require_credentials: bool = True, prepare_paths: bool = True) -> dict:
    """Load configuration from .env (secrets/paths) and config.py (threshold, rate limiting, channel crawl)."""
    linux_run_root = str(Path.home() / "p03-run")
    default_base = linux_run_root if sys.platform.startswith("linux") else LOCAL_BASE_PATH_DEFAULT
    llm = p03_settings()  # environment > models.yaml > code default; raises before any client or write
    config = {
        'BASE_PATH': os.getenv('BASE_PATH', default_base),
        'WORK_PATH': os.getenv('WORK_PATH', '').strip() or (linux_run_root if sys.platform.startswith("linux") else None),
        'HF_HOME': os.getenv('HF_HOME', str(Path.home() / '.cache' / 'whisper')),
        'OUTPUT_MD_PATH': os.getenv('OUTPUT_MD_PATH', os.path.join(default_base, 'output_md')),
        'OUTPUT_MD_GIT': os.getenv('OUTPUT_MD_GIT', ''),
        'OPENAI_API_KEY': os.getenv('OPENAI_API_KEY'),
        'XAI_API_KEY': os.getenv('XAI_API_KEY'),
        'OPENROUTER_API_KEY': os.getenv('OPENROUTER_API_KEY', '').strip(),
        'MAIN_LLM_PROVIDER': llm.get('MAIN_LLM_PROVIDER', 'openai').strip().lower(),
        'MAIN_LLM_MODEL': llm.get('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07').strip(),
        'DIRECT_LLM_MODEL': llm.get('DIRECT_LLM_MODEL', 'gpt-6-luna').strip(),
        'LLM_PIPELINE_MODE': llm.get('LLM_PIPELINE_MODE', 'legacy_two_stage').strip().lower(),
        'DIRECT_LLM_REASONING_EFFORT': llm.get('DIRECT_LLM_REASONING_EFFORT', 'medium').strip().lower(),
        'DIRECT_MAX_INPUT_TOKENS': int(llm.get('DIRECT_MAX_INPUT_TOKENS', '200000')),
        'DIRECT_MAX_OUTPUT_TOKENS': int(llm.get('DIRECT_MAX_OUTPUT_TOKENS', '32000')),
        'MAIN_LLM_FALLBACK_PROVIDER': llm.get('MAIN_LLM_FALLBACK_PROVIDER', '').strip().lower(),
        'MAIN_LLM_FALLBACK_MODEL': llm.get('MAIN_LLM_FALLBACK_MODEL', '').strip(),
        'MAIN_LLM_OUTPUT_SUFFIX': llm.get('MAIN_LLM_OUTPUT_SUFFIX', '5-mini').strip(),  # 5-mini=gpt-5-mini, dS4f=deepseek
        'PREPROCESS_LLM_MODEL': llm.get('PREPROCESS_LLM_MODEL', 'gpt-5-nano-2025-08-07').strip(),
        'PROXY_ADDRESS': os.getenv('PROXY_ADDRESS', ''),
        'YOUTUBE_COOKIES_FILE': os.getenv('YOUTUBE_COOKIES_FILE', ''),
        'YOUTUBE_API_KEY': os.getenv('YOUTUBE_API_KEY', ''),
    }
    try:
        # The freshly resolved LLM settings take precedence over config.py's import snapshot.
        config.update({key: value for key, value in get_config_dict().items() if key not in config})
    except Exception as e:
        logger.warning(f"config.py load failed ({e}). Using defaults for rate limiting and AUDIO_SIZE_THRESHOLD_MB.")
        config.update({
            'AUDIO_SIZE_THRESHOLD_MB': 1024,
            'MIN_WAIT_BETWEEN_VIDEOS': 30,
            'MAX_WAIT_BETWEEN_VIDEOS': 60,
            'EXTENDED_WAIT_INTERVAL': 10,
            'EXTENDED_WAIT_DURATION': 300,
            'MAX_CONSECUTIVE_FAILURES': 5,
            'FAILURE_WAIT_MULTIPLIER': 2.0,
            'CHANNEL_CRAWL': False,
            'CHANNEL_BACKFILL': False,
            'CHANNEL_START_DATE': '',
            'CHANNEL_END_DATE': '',
            'FILTERING_SHORTS_MINUTES': 3,
            'CRAWL_QUEUE_MAX_RETRIES': 4,
            'MANUAL_MAX_RETRIES': 2,
            'LIVE_REPLAY_WAIT_HOURS': 72,
            'LIVE_RETRY_MIN_INTERVAL_MIN': 60,
            'YOUTUBE_AUTO_SCRIPT': True,
            'YOUTUBE_SUBS_LANGS': 'en,ko,jp,en-US,en-GB',
        })
    
    # Env overrides for YouTube subs ( .env takes precedence )
    for _name, _default in (("LIVE_REPLAY_WAIT_HOURS", 72), ("LIVE_RETRY_MIN_INTERVAL_MIN", 60)):
        _value = os.getenv(_name, "").strip()
        if _value:
            config[_name] = float(_value)
        else:
            config.setdefault(_name, _default)
    _auto = os.getenv('YOUTUBE_AUTO_SCRIPT', '').strip().lower()
    if _auto:
        config['YOUTUBE_AUTO_SCRIPT'] = _auto in ('true', '1', 'yes')
    _langs = os.getenv('YOUTUBE_SUBS_LANGS', '').strip()
    if _langs:
        config['YOUTUBE_SUBS_LANGS'] = _langs
    if config['LLM_PIPELINE_MODE'] not in {'direct_luna', 'legacy_two_stage'}:
        raise ValueError('LLM_PIPELINE_MODE must be direct_luna or legacy_two_stage')
    if config['DIRECT_LLM_REASONING_EFFORT'] not in {'low', 'medium', 'high'}:
        raise ValueError('DIRECT_LLM_REASONING_EFFORT must be low, medium, or high')
    if os.getenv('MAIN_LLM_OUTPUT_SUFFIX') is None and config['LLM_PIPELINE_MODE'] == 'direct_luna':
        config['MAIN_LLM_OUTPUT_SUFFIX'] = 'luna-' + config['DIRECT_LLM_REASONING_EFFORT']
    validate_llm_suffix(config['MAIN_LLM_OUTPUT_SUFFIX'])  # keeps the filename tail short
    _save_full = os.getenv('SAVE_FULL_WHEN_AUTO_SUBS', '').strip().lower()
    if _save_full:
        config['SAVE_FULL_WHEN_AUTO_SUBS'] = _save_full in ('true', '1', 'yes')
    _use_job = os.getenv('USE_JOB_WORKSPACE', '').strip().lower()
    if _use_job:
        config['USE_JOB_WORKSPACE'] = _use_job in ('true', '1', 'yes')
    if sys.platform.startswith("linux") and os.getenv("P03_DRIVE_BACKEND", "api").strip().lower() == "api":
        config['USE_JOB_WORKSPACE'] = True
    _cache_en = os.getenv('TRANSCRIPT_CACHE_ENABLED', '').strip().lower()
    if _cache_en:
        config['TRANSCRIPT_CACHE_ENABLED'] = _cache_en in ('true', '1', 'yes')
    _cache_ttl = os.getenv('TRANSCRIPT_CACHE_TTL_HOURS', '').strip()
    if _cache_ttl.isdigit():
        config['TRANSCRIPT_CACHE_TTL_HOURS'] = int(_cache_ttl)
    _vw = os.getenv('VIDEO_WORKERS', '').strip()
    if _vw.isdigit():
        config['VIDEO_WORKERS'] = int(_vw)
    _pb = os.getenv('PREPROCESS_BACKEND', '').strip()
    if _pb:
        config['PREPROCESS_BACKEND'] = _pb
    config['VIDEO_WORKERS'] = min(2, max(1, int(config.get('VIDEO_WORKERS', 2))))
    get_device_semaphore(int(config.get('DEVICE_COMPUTE_CONCURRENCY', 1)))

    # Hot CSV / append jsonl: local DATA_ROOT when WORK_PATH or DATA_ROOT env set
    config['DATA_ROOT'] = resolve_data_root(
        config['BASE_PATH'],
        config.get('WORK_PATH'),
    )
    
    # Offline benchmark runs use stubbed clients and need no credentials.
    if require_credentials:
        if not config['OPENAI_API_KEY']:
            raise ValueError("OPENAI_API_KEY가 .env 파일에 설정되지 않았습니다.")
        if config.get('MAIN_LLM_PROVIDER') == 'openrouter' and not config.get('OPENROUTER_API_KEY'):
            raise ValueError("MAIN_LLM_PROVIDER=openrouter일 때 OPENROUTER_API_KEY가 .env에 필요합니다.")
        if config.get('MAIN_LLM_FALLBACK_PROVIDER') == 'openrouter' and not config.get('OPENROUTER_API_KEY'):
            raise ValueError("MAIN_LLM_FALLBACK_PROVIDER=openrouter일 때 OPENROUTER_API_KEY가 .env에 필요합니다.")
        if config.get('CHANNEL_CRAWL') and not (config.get('YOUTUBE_API_KEY') or "").strip():
            raise ValueError("CHANNEL_CRAWL=true일 때 .env에 YOUTUBE_API_KEY가 필요합니다. docs/YOUTUBE_API_SETUP.md 참고.")
    if config.get('MAIN_LLM_FALLBACK_MODEL') and not config.get('MAIN_LLM_FALLBACK_PROVIDER'):
        raise ValueError("MAIN_LLM_FALLBACK_MODEL이 설정되면 MAIN_LLM_FALLBACK_PROVIDER도 필요합니다.")
    fallback_bits = ""
    if config.get('MAIN_LLM_FALLBACK_MODEL'):
        fallback_bits = " fallback=%s (%s)" % (
            config.get('MAIN_LLM_FALLBACK_MODEL'),
            config.get('MAIN_LLM_FALLBACK_PROVIDER'),
        )
    if config.get('LLM_PIPELINE_MODE') == 'direct_luna':
        logger.info(
            "LLM config: mode=direct_luna model=%s effort=%s prompt=%s (%s) (openai responses, single call) output_suffix=_%s",
            config.get('DIRECT_LLM_MODEL'),
            config.get('DIRECT_LLM_REASONING_EFFORT'),
            DIRECT_PROMPT_FILE,
            DIRECT_PROMPT_SHA256[:12],
            config.get('MAIN_LLM_OUTPUT_SUFFIX'),
        )
    else:
        logger.info(
            "LLM config: mode=legacy_two_stage preprocess=%s main=%s (%s)%s output_suffix=_%s",
            config.get('PREPROCESS_LLM_MODEL'),
            config.get('MAIN_LLM_MODEL'),
            config.get('MAIN_LLM_PROVIDER'),
            fallback_bits,
            config.get('MAIN_LLM_OUTPUT_SUFFIX'),
        )
    
    # Validate paths
    paths_to_check = {
        'BASE_PATH': config['BASE_PATH'],
        'HF_HOME': config['HF_HOME'],
        'OUTPUT_MD_PATH': config['OUTPUT_MD_PATH'],
    }
    
    for key, path in paths_to_check.items():
        if not os.path.exists(path):
            logger.warning(f"{key} 경로가 존재하지 않습니다: {path}")
            logger.warning(f"경로를 생성하거나 .env 파일에서 올바른 경로로 수정해주세요.")
        else:
            logger.info(f"{key} 경로 확인됨: {path}")

    if prepare_paths:
        try:
            os.makedirs(config['DATA_ROOT'], exist_ok=True)
            logger.info("DATA_ROOT (input/output/channel/queue CSV, video_metadata_live.jsonl): %s", config['DATA_ROOT'])
        except OSError as e:
            logger.warning("DATA_ROOT 생성 실패 (%s): %s", config['DATA_ROOT'], e)

    log_macos_deadlock_path_warnings(
        logger,
        data_root=config.get("DATA_ROOT"),
        work_path=config.get("WORK_PATH"),
        base_path=config.get("BASE_PATH"),
        tmpdir=os.environ.get("TMPDIR", "").strip() or None,
        xdg_cache=os.environ.get("XDG_CACHE_HOME", "").strip() or None,
    )
    
    # Optional path check
    if config.get('OUTPUT_MD_GIT') and not os.path.exists(config['OUTPUT_MD_GIT']):
        logger.warning(f"OUTPUT_MD_GIT 경로가 존재하지 않습니다: {config['OUTPUT_MD_GIT']}")
        logger.warning("필요시 디렉토리를 생성하거나 .env에서 주석 처리하세요.")
    
    return config

def _create_llm_provider_client(provider: str, config: dict, openai_client: OpenAI) -> OpenAI:
    if provider == 'openrouter':
        return OpenAI(
            api_key=config['OPENROUTER_API_KEY'],
            base_url="https://openrouter.ai/api/v1",
        )
    if provider == 'openai':
        return openai_client
    raise ValueError(f"Unsupported LLM provider: {provider}")


def initialize_clients(config: dict) -> Tuple[OpenAI, Optional[OpenAI], MainLlmConfig]:
    """Initialize OpenAI (preprocess), optional XAI, and main summarization clients."""
    logger.info("Initializing API clients...")
    
    try:
        logger.info("  Initializing OpenAI client...")
        openai_client = OpenAI(api_key=config['OPENAI_API_KEY'])
        logger.info("  ✓ OpenAI client initialized")
        
        # Test API connection with a simple request (optional)
        # This can be enabled for debugging but adds overhead
        # try:
        #     models = openai_client.models.list()
        #     logger.debug(f"  OpenAI API connection test successful")
        # except Exception as e:
        #     logger.warning(f"  OpenAI API connection test failed: {str(e)}")
        
    except Exception as e:
        error_type = type(e).__name__
        logger.error(f"[ERROR] Failed to initialize OpenAI client")
        logger.error(f"  Exception Type: {error_type}")
        logger.error(f"  Error: {str(e)}")
        logger.error(f"  Possible causes: Invalid API key, network issue")
        raise
    
    xai_client = None
    if config.get('XAI_API_KEY'):
        try:
            logger.info("  Initializing XAI (Grok) client...")
            xai_client = OpenAI(api_key=config['XAI_API_KEY'], base_url="https://api.x.ai/v1")
            logger.info("  ✓ XAI client initialized")
        except Exception as e:
            error_type = type(e).__name__
            logger.warning(f"[WARNING] Failed to initialize XAI client")
            logger.warning(f"  Exception Type: {error_type}")
            logger.warning(f"  Error: {str(e)}")
            logger.warning(f"  Continuing without XAI client (optional)")
            xai_client = None
    
    primary_provider = config.get('MAIN_LLM_PROVIDER', 'openai')
    try:
        logger.info("  Initializing main LLM client (%s)...", primary_provider)
        primary_client = _create_llm_provider_client(primary_provider, config, openai_client)
        logger.info("  ✓ Main LLM primary client initialized (model=%s)", config.get('MAIN_LLM_MODEL'))
    except Exception as e:
        error_type = type(e).__name__
        logger.error("[ERROR] Failed to initialize main LLM primary client")
        logger.error("  Exception Type: %s", error_type)
        logger.error("  Error: %s", str(e))
        raise

    fallback_client = None
    fallback_provider = config.get('MAIN_LLM_FALLBACK_PROVIDER') or None
    fallback_model = config.get('MAIN_LLM_FALLBACK_MODEL') or None
    if fallback_provider and fallback_model:
        try:
            logger.info("  Initializing main LLM fallback client (%s)...", fallback_provider)
            fallback_client = _create_llm_provider_client(fallback_provider, config, openai_client)
            logger.info("  ✓ Main LLM fallback client initialized (model=%s)", fallback_model)
        except Exception as e:
            error_type = type(e).__name__
            logger.error("[ERROR] Failed to initialize main LLM fallback client")
            logger.error("  Exception Type: %s", error_type)
            logger.error("  Error: %s", str(e))
            raise

    main_llm = MainLlmConfig(
        primary_client=primary_client,
        primary_model=config.get('MAIN_LLM_MODEL', 'gpt-5-mini-2025-08-07'),
        primary_provider=primary_provider,
        fallback_client=fallback_client,
        fallback_model=fallback_model,
        fallback_provider=fallback_provider,
    )

    return openai_client, xai_client, main_llm

def load_dataframes(data_root: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Load input and output dataframes from DATA_ROOT."""
    input_df_path = os.path.join(data_root, 'input_df.csv')
    output_df_path = os.path.join(data_root, 'output_df_new.csv')
    
    try:
        if not os.path.exists(input_df_path):
            error_msg = f"Input file not found: {input_df_path}"
            logger.error(f"[ERROR] FileNotFoundError - {error_msg}")
            logger.error(f"  Expected path: {input_df_path}")
            logger.error(f"  Solution: Create input_df.csv with 'url' column")
            raise FileNotFoundError(error_msg)
        
        logger.info(f"Loading input dataframe: {input_df_path}")
        input_df = read_input_df(
            input_df_path,
            read_csv=lambda path, **kwargs: _read_csv_with_retry(path, **kwargs),
        )
        missing = sorted({"url", "date"} - set(input_df.columns))
        if missing:
            error_msg = f"Input dataframe missing required columns: {', '.join(missing)}"
            logger.error(f"[ERROR] ValueError - {error_msg}")
            logger.error(f"  Columns found: {list(input_df.columns)}")
            raise ValueError(error_msg)
        
        logger.info(f"  Loaded {len(input_df)} URLs from input file")
        
    except pd.errors.EmptyDataError as e:
        logger.error(f"[ERROR] EmptyDataError - Input file is empty: {input_df_path}")
        raise
    except pd.errors.ParserError as e:
        logger.error(f"[ERROR] ParserError - Invalid CSV format: {input_df_path}")
        logger.error(f"  Error: {str(e)}")
        raise
    except UnicodeDecodeError as e:
        logger.error(f"[ERROR] UnicodeDecodeError - Encoding issue: {input_df_path}")
        logger.error("  Tried encodings: utf-8-sig, cp949")
        logger.error(f"  Solution: Check file encoding or convert to UTF-8")
        raise
    
    try:
        if os.path.exists(output_df_path):
            logger.info(f"Loading output dataframe: {output_df_path}")
            output_df = _read_csv_with_retry(output_df_path)
            _validate_inventory_state_columns(
                output_df, {"date", "url", "v_id", "status"}, "output_df", output_df_path
            )
            logger.info(f"  Loaded {len(output_df)} existing records")
        else:
            logger.info(f"Output file not found, creating new: {output_df_path}")
            output_df = pd.DataFrame(columns=['date', 'url', 'v_id', 'status'])
            _save_output_df_with_retry(output_df, output_df_path, na_rep="")
            logger.info(f"  Created empty output dataframe")
        
    except Exception as e:
        error_type = type(e).__name__
        logger.error(f"[ERROR] {error_type} - Failed to load/create output dataframe")
        logger.error(f"  File path: {output_df_path}")
        logger.error(f"  Error: {str(e)}")
        raise
    
    return input_df, output_df


def _save_output_df_with_retry(output_df: pd.DataFrame, output_df_path: str, na_rep: str = "unknown", max_retries: int = 3) -> None:
    """Save output_df to CSV with retry on iCloud lock (Errno 11). Uses temp file + os.replace."""
    tmp_path = output_df_path + ".tmp"
    for attempt in range(max_retries):
        try:
            output_df.to_csv(tmp_path, na_rep=na_rep, index=False, encoding="utf-8-sig")
            preserve_replace_permissions(tmp_path, output_df_path)
            os.replace(tmp_path, output_df_path)
            return
        except OSError as e:
            if getattr(e, "errno", None) == 11 and attempt < max_retries - 1:
                wait = 2 * (attempt + 1)
                logger.warning("CSV write Errno 11 (iCloud lock), retry %d/%d in %ds: %s", attempt + 1, max_retries, wait, output_df_path)
                time.sleep(wait)
                continue
            raise


def _read_csv_with_retry(path: str, encoding: str = 'utf-8-sig', max_retries: int = 6) -> pd.DataFrame:
    """Read CSV with retry on iCloud lock (Errno 11). Fallback: copy to temp then read."""
    for attempt in range(max_retries):
        try:
            return pd.read_csv(path, encoding=encoding)
        except OSError as e:
            if getattr(e, "errno", None) != 11:
                raise
            if attempt < max_retries - 1:
                wait = 3 * (attempt + 1)
                logger.warning("CSV read Errno 11 (iCloud lock), retry %d/%d in %ds: %s", attempt + 1, max_retries, wait, path)
                time.sleep(wait)
                continue
            # Last attempt failed; try reading via temp copy (avoids holding iCloud file open)
            try:
                import tempfile
                import shutil
                fd, tmp_path = tempfile.mkstemp(suffix=".csv")
                os.close(fd)
                for copy_attempt in range(3):
                    try:
                        shutil.copy2(path, tmp_path)
                        break
                    except OSError as e2:
                        if getattr(e2, "errno", None) == 11 and copy_attempt < 2:
                            time.sleep(5)
                            continue
                        raise
                try:
                    return pd.read_csv(tmp_path, encoding=encoding)
                finally:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
            except Exception:
                raise


def load_output_df_only(data_root: str) -> pd.DataFrame:
    """Load or create output_df_new.csv only (for channel_crawl mode when input_df is not used)."""
    output_df_path = os.path.join(data_root, 'output_df_new.csv')
    if os.path.exists(output_df_path):
        output_df = _read_csv_with_retry(output_df_path)
        _validate_inventory_state_columns(
            output_df, {"date", "url", "v_id", "status"}, "output_df", output_df_path
        )
        logger.info(f"Loaded output dataframe: {output_df_path} ({len(output_df)} records)")
    else:
        output_df = pd.DataFrame(columns=['date', 'url', 'v_id', 'status'])
        _save_output_df_with_retry(output_df, output_df_path, na_rep="")
        logger.info(f"Created output dataframe: {output_df_path}")
    return output_df


def get_url_list(input_df: pd.DataFrame, output_df: pd.DataFrame) -> List[str]:
    """Get list of URLs to process (excluding already processed ones)."""
    url_list = input_df['url'].tolist()
    done_urls = output_df['url'].tolist() if 'url' in output_df.columns else []
    
    url_list = list(set(url_list) - set(done_urls))
    url_list.reverse()
    
    return url_list


def get_input_urls_for_channel_crawl(data_root: str, output_df: pd.DataFrame) -> List[str]:
    """
    When CHANNEL_CRAWL=true: load input_df.csv if present and return URLs not yet in output_df.
    Returns [] if input_df.csv contains no rows. Missing/read/schema failures propagate
    because they leave the manual portion of discovery scope unknown.
    """
    input_df_path = os.path.join(data_root, 'input_df.csv')
    if not os.path.exists(input_df_path):
        raise channel_crawl.CoverageStateReadError(
            "input_df", input_df_path, FileNotFoundError("state file is missing")
        )
    try:
        input_df = read_input_df(
            input_df_path,
            read_csv=lambda path, **kwargs: _read_csv_with_retry(path, **kwargs),
        )
        _validate_inventory_state_columns(input_df, {"url", "date"}, "input_df", input_df_path)
        if input_df.empty:
            return []
        return get_url_list(input_df, output_df)
    except Exception as e:
        raise channel_crawl.CoverageStateReadError("input_df", input_df_path, e) from e


def _validate_inventory_state_columns(frame, required_columns, state_name: str, path: str) -> None:
    """Reject padded or partial CSV headers before they can shrink inventory scope."""
    missing = sorted(set(required_columns) - set(getattr(frame, "columns", ())))
    if missing:
        cause = ValueError(f"{state_name} missing required columns: {', '.join(missing)}")
        raise channel_crawl.CoverageStateReadError(state_name, path, cause) from cause

# Prompt templates
def build_token_query(retention_min: int, retention_max: int, *, auto_subs: bool = False) -> str:
    """Build nano minimization prompt with configurable retention (Phase 1c)."""
    filler = (
        "Remove Korean filler words (e.g. 음, 어, 그, 네, 막, 좀) and repeated phrases.\n"
        if auto_subs
        else ""
    )
    return f"""
your task is to review the given text and remove any redundant or unnecessary wording (e.g., interjections, filler words), ensuring the task is covering as possible as the full meaning and content of the original text.
{filler}
The length of the revision must not exceed the original text, but DO NOT oversimplify or excessively reduce the content.
Please, you should keep {retention_min}~{retention_max}% of the length of the original contents (excluding timestamps if exists); Do NOT miss important details in the text!

Return only the revised text in plain text format **without** adding any commentary, acknowledgments, or opinions of your own.
"""


TOKEN_QUERY = build_token_query(80, 95)

TOKEN_INPUT_ROLE = """
Please effectively corrects typos and removes unnecessary words in text
"""

PRE_TASK_TYPE = "nano_preprocess"

CONTEXT_QUERY = """
YouTube transcription → Obsidian MD. Reorganize into clear topic structure (reorder/merge OK). Mobile-scannable but substantively complete — do not skim.
"""

MOBILE_STRUCTURE_QUERY = """
Section order (exact):
1. `# {title}` — one H1.
2. `## 한눈에 보기` — 3~5 bullets; tag at start: [확정] or [정황] only (video facts; no [추정]/[외부지식]).
3. Main body — 3~6 topic `##` sections mirroring the video arc; each with 2+ concrete points (names, numbers, claims) under `##` or `###`.
4. At most one table; no mermaid/diagrams.
5. Collapsible Insights callout — every line inside must start with `>`; 2~4 bullets; tag [외부지식] or [추정] only:
   > [!note]- Insights
   > - [외부지식] context not stated in the video (framework, parallel, industry norm)
6. Collapsible Key Takeaways — every line inside must start with `>`; 3~5 bullets; so-what / risks / watch-items (optional [추정] if speculative):
   > [!note]- Key Takeaways
   > - implication for the reader — not a restatement of 한눈에 보기
7. `## Tags` — 3~5 lowercase bullets (moved to YAML).
8. Optional `## 용어` — 2~4 definitions if jargon; skip if none.
"""

CONTENT_RULES_QUERY = """
Content:
- Main body: source-only facts; prefer restructuring over deleting detail.
- No invented stats/quotes; no "부족한 점" / "개선 제안".
- Use English for transliterated terms (e.g. ChatGPT not 챗지피티).
- Anti-duplication: if a point already appears in 한눈에 보기 or 본문, do not repeat it in callouts. Callouts must add new value.
"""

INSIGHTS_GROUNDING_QUERY = """
Grounding (A4) — tag placement by section:
- 한눈에 보기 / 본문: [확정]/[정황] only; source facts.
- Insights: [외부지식] or [추정] only; general domain context OK; no invented specifics (stats, quotes, named events not in source).
- Key Takeaways: implications (risks, decisions, watch-items); synthesize across topics — do not restate 한눈에 보기.
Good Key Takeaway: "의존도가 80% 이상이면 공급망 리스크를 운영 계획에 반영해야 함."
Bad Key Takeaway: "해당 국가는 기회를 가졌으나 구조적 문제로 성장하지 못함." (한눈에 보기 복붙)
"""

TONE_QUERY = """
Tone: Korean, direct (avoid ~입니다/~합니다). Raw markdown only — no code fences.
"""

INPUT_PROMPT = f"""
{CONTEXT_QUERY}

{MOBILE_STRUCTURE_QUERY}

{CONTENT_RULES_QUERY}

{INSIGHTS_GROUNDING_QUERY}

{TONE_QUERY}
"""

# Versioned direct prompt (SUE-1265): p3 = V3.1 (tech-tuned). Rollback = DIRECT_PROMPT_FILE=direct_luna_v5_p2.md (V3) or direct_luna_v5.md (V1)
DIRECT_PROMPT_FILE = os.getenv("DIRECT_PROMPT_FILE", "direct_luna_v5_p3.md").strip()
DIRECT_LUNA_PROMPT = (_PROJECT_ROOT / "prompt" / DIRECT_PROMPT_FILE).read_text(encoding="utf-8")
DIRECT_PROMPT_SHA256 = hashlib.sha256(DIRECT_LUNA_PROMPT.encode("utf-8")).hexdigest()

# Legacy alias for prompt_log compatibility
INPUT_QUERY = INPUT_PROMPT

INPUT_ROLE = """
A smart assistant specialized in organizing content with expertise in analyzing and providing insights on the given material.
"""

MAIN_TASK_TYPE = "gpt_summarization"


def _build_transcript_cache(config: dict) -> TranscriptCache:
    work_path = config.get('WORK_PATH') or config.get('BASE_PATH') or str(_PROJECT_ROOT)
    cache_root = os.path.join(work_path, 'cache')
    return TranscriptCache(
        cache_root,
        enabled=bool(config.get('TRANSCRIPT_CACHE_ENABLED', True)),
        ttl_hours=int(config.get('TRANSCRIPT_CACHE_TTL_HOURS', 72)),
    )


def _run_batch_cleanup(config: dict, *, dry_run_legacy: bool = False) -> None:
    """Expire cache/quarantine/stale jobs; optional legacy yt_subs dry-run inventory."""
    work_path = config.get('WORK_PATH') or config.get('BASE_PATH') or str(_PROJECT_ROOT)
    cache = _build_transcript_cache(config)
    n_cache = cache.cleanup_expired()
    if n_cache:
        logger.info("Cleaned %d expired transcript cache entries", n_cache)
    n_q = cleanup_expired_quarantine(
        work_path,
        max_age_days=int(config.get('SUBTITLE_QUARANTINE_DAYS', 7)),
    )
    if n_q:
        logger.info("Cleaned %d expired quarantine subtitle dirs", n_q)
    max_job_age = int(config.get('STALE_JOB_MAX_AGE_HOURS', 6)) * 3600
    removed, skipped = cleanup_stale_jobs(work_path, max_age_sec=max_job_age)
    if removed or skipped:
        logger.info("Stale job cleanup: removed=%d skipped_active=%d", removed, skipped)
    if dry_run_legacy and config.get('USE_JOB_WORKSPACE', True):
        yt_subs = os.path.join(work_path, 'yt_subs')
        report = cleanup_legacy_yt_subs(
            work_path,
            yt_subs,
            os.path.join(config['BASE_PATH'], 'output_new', 'full'),
            os.path.join(config['DATA_ROOT'], 'output_df_new.csv'),
            config.get('OUTPUT_MD_PATH', ''),
            dry_run=True,
        )
        logger.info(
            "Legacy yt_subs dry-run: before=%d files (%.1f MB) deletable=%d quarantine=%d preserve=%d",
            report.before_count,
            report.before_bytes / (1024 * 1024),
            report.deleted_count,
            report.quarantined_count,
            report.preserved_count,
        )


def derive_output_name(txt_file_name: str, llm_suffix: str, video_id: str, ext: str = "") -> str:
    """Name for a file derived from the transcript .txt name (concise txt or final md).

    Adds the LLM suffix (and optionally swaps the extension), then refits to 255 bytes
    so the video ID survives; every suffix/extension change must go through here.
    """
    name = stt.change_filename(txt_file_name, f"_{llm_suffix}")
    if ext:
        name = stt.change_extension(name, ext)
    return fit_filename(name, video_id or "")


def resolve_obsidian_mirror(v_url: str, direct_input_urls, channel_marker_by_url) -> bool:
    """Obsidian mirror decision for one video, by input source.

    A URL the owner put in input_df.csv is a specific video request and always mirrors.
    Channel-crawl videos mirror only when channel_df marks the channel `recording`;
    a missing entry (unknown channel) is off.
    """
    if v_url in direct_input_urls:
        return True
    return bool(channel_marker_by_url.get(v_url, False))


def sanitize_channel_name(name: str) -> str:
    """Sanitize channel name for filename (filesystem-safe chars only, no length limit)."""
    if not name or not str(name).strip():
        return ""
    return re.sub(r'[/\\:*?"<>|]', '_', str(name).strip())


def _is_transient_md_write_errno(exc: BaseException) -> bool:
    """Retry macOS EDEADLK / errno 11; do not retry ENOSPC (28)."""
    n = getattr(exc, "errno", None)
    if n == 28:
        return False
    if n == 11:
        return True
    s = str(exc).lower()
    return "errno 11" in s or "resource deadlock" in s


def atomic_write_text_with_retry(
    final_path: str,
    content: str,
    *,
    encoding: str = "utf-8-sig",
    max_attempts: int = 8,
    log: Optional[logging.Logger] = None,
) -> None:
    """
    Write text via same-directory temp file + os.replace (atomic on same volume).
    Retries on transient I/O (e.g. Errno 11 on iCloud/sync paths).
    """
    lg = log or logging.getLogger(__name__)
    directory = os.path.dirname(os.path.abspath(final_path))
    os.makedirs(directory, exist_ok=True)
    base_name = os.path.basename(final_path)
    # Short temp name: a 255-byte final name must not make the temp name overflow.
    tmp_path = os.path.join(
        directory,
        f".{hashlib.sha1(base_name.encode('utf-8')).hexdigest()[:12]}.{os.getpid()}.tmp",
    )

    last_exc: Optional[Exception] = None
    for attempt in range(max_attempts):
        try:
            with open(tmp_path, "w", encoding=encoding) as f:
                f.write(content)
            os.replace(tmp_path, final_path)
            return
        except OSError as e:
            last_exc = e
            if _is_transient_md_write_errno(e) and attempt < max_attempts - 1:
                wait = 0.45 * (attempt + 1) + random.uniform(0, 0.35)
                lg.warning(
                    "Markdown write transient I/O (attempt %d/%d), retry in %.2fs: %s",
                    attempt + 1,
                    max_attempts,
                    wait,
                    e,
                )
                time.sleep(wait)
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            if not _is_transient_md_write_errno(e) or attempt >= max_attempts - 1:
                raise
        except Exception:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise
    if last_exc:
        raise last_exc


def _is_terminal_video_status(status: str, *, manual_retry_no_auto_caption: bool = False) -> bool:
    terminal = {"passed_shorts", "video_unavailable",
                "skipped_auto_subs_only", "oversized_file", "NO_AUTO_CAPTION"}
    if manual_retry_no_auto_caption:
        terminal.discard("NO_AUTO_CAPTION")
    return status in terminal


def process_single_video(
    v_url: str,
    config: dict,
    openai_client: OpenAI,
    main_llm: MainLlmConfig,
    output_df: pd.DataFrame,
    base_path: str,
    audio_path: str,
    output_full_path: str,
    output_smm_path: str,
    output_md_path: str,
    prompt_log_path: str,
    hf_path: str,
    *,
    run_id: str = "",
    worker_id: str = "w0",
    download_limiter: Optional[DownloadAdmissionLimiter] = None,
    provider_cooldown: Optional[ProviderCooldown] = None,
    preprocessor: Optional[TranscriptPreprocessor] = None,
) -> VideoProcessResult:
    """
    Process a single video: download, transcribe, summarize, and save.
    Does not mutate shared CSV/queue — returns VideoProcessResult for single writer.
    """
    def _vr(
        status: str,
        vid: Optional[str],
        err: Optional[str] = None,
        *,
        stage: str = "complete",
        transcript_source: Optional[str] = None,
        output_md_path_res: Optional[str] = None,
        metadata_updates: Optional[dict] = None,
        catalog_updates: Optional[dict] = None,
        prompt_entries: Optional[list] = None,
        cache_hit: bool = False,
    ) -> VideoProcessResult:
        retryable = status in {
            "download_failed", "api_error", "file_error", "mlx_error", "captions_error", "SOURCE_UNAVAILABLE", "source_unavailable", "error",
        }
        return VideoProcessResult(
            video_id=vid or "unknown",
            source_url=v_url,
            status=status,
            stage=stage,
            retryable=retryable,
            error_message=err,
            output_md_path=output_md_path_res,
            transcript_source=transcript_source,
            transcript_cache_hit=cache_hit,
            metadata_updates=metadata_updates or {},
            catalog_updates=catalog_updates or {},
            prompt_log_entries=prompt_entries or [],
            worker_id=worker_id,
            run_id=run_id,
        )

    v_date = datetime.today().strftime("%Y-%m-%d")
    job_workspace: Optional[VideoJobWorkspace] = None
    subs_path_for_cleanup: Optional[str] = None
    pipeline_success = False
    pending_prompt_entries: list = []
    pending_metadata: dict = {}
    pending_catalog: dict = {}
    subs_path = None
    subs_source = None
    subs_lang = None
    api_sink = None
    set_pipeline_context(run_id=run_id, worker_id=worker_id, video_id="", stage="init")
    try:
        video_id = stt.extract_youtube_id(v_url)
    except (ValueError, TypeError):
        video_id = None
    error_msg = None
    error_category = None
    work_path = config.get('WORK_PATH') or base_path
    transcript_cache = _build_transcript_cache(config)

    # Decide terminal dedupe outcomes before opening any durable transcript. A damaged
    # transcript must not change the historical result for an already completed video.
    durable_full_path: Optional[str] = (
        _find_exact_durable_full_transcript(output_full_path, video_id) if video_id else None
    )
    _retryable_statuses = frozenset({
        "download_failed", "api_error", "file_error", "mlx_error", "captions_error", "SOURCE_UNAVAILABLE", "source_unavailable", "error",
    })
    if 'v_id' in output_df.columns and len(output_df) > 0:
        prior = output_df[output_df['v_id'] == video_id]
        if len(prior) > 0:
            if (prior['status'] == 'success').any():
                logger.info("[STEP 2/5] ✓ Video already processed with status: success")
                clear_video_context()
                return _vr("already_existed", video_id, None, stage="dedupe")
            latest_status = str(prior.iloc[-1]['status'])
            if latest_status in _retryable_statuses:
                logger.info(f"[STEP 2/5] Retrying prior failed video (status: {latest_status})")
            elif latest_status == "already_existed" and (prior['status'] == 'download_failed').any():
                logger.info("[STEP 2/5] Retrying video previously skipped after download_failed")
            elif config.get("caption_recheck") and latest_status in ("NO_AUTO_CAPTION", "already_existed"):
                logger.info("[STEP 2/5] Checking again for a caption track that was missing earlier")
            elif _is_terminal_video_status(latest_status, manual_retry_no_auto_caption=bool(config.get("manual_retry_no_auto_caption"))) or latest_status in (
                "already_existed", "unknown"
            ):
                if (
                    latest_status == "unknown"
                    and _is_requeue_unpublished_video(video_id, config, base_path)
                ):
                    logger.info(
                        "[STEP 2/5] Retrying unknown output status for configured channel with no Drive canonical"
                    )
                elif _should_retry_unknown_with_transcript(
                    latest_status, durable_full_path, video_id, config, base_path
                ):
                    logger.info(
                        "[STEP 2/5] Retrying unknown output status because durable transcript exists and no Drive canonical is recorded"
                    )
                else:
                    logger.info(f"[STEP 2/5] ✓ Video already processed with status: {latest_status}")
                    clear_video_context()
                    return _vr("already_existed", video_id, None, stage="dedupe")
            else:
                logger.info(f"[STEP 2/5] Retrying video with prior status: {latest_status}")

    if video_id and config.get('USE_JOB_WORKSPACE', True):
        job_workspace = VideoJobWorkspace(work_path, video_id)
        job_workspace.ensure()
        job_workspace.write_metadata({"url": v_url})
    
    try:
        # Reuse an existing durable full transcript before attempting any media download.
        reused_transcription: Optional[str] = None
        reused_metadata: dict = {}
        durable_full_path, reused_transcription = _read_durable_full_transcript(output_full_path, video_id or "")
        if durable_full_path and reused_transcription is None:
            return _vr("durable_transcript_unreadable", video_id, "durable full transcript exists but cannot be read as UTF-8", stage="transcript_reuse")
        if os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower() == "api":
            # API dedupe must use current auto-captions, but still fail closed when a durable
            # transcript exists and cannot be read.
            durable_full_path, reused_transcription = None, None
        if reused_transcription is not None:
            try:
                from youtube_api_metadata import fetch_video_metadata_batch, get_api_key
                metadata_key = get_api_key()
                if metadata_key:
                    reused_metadata = fetch_video_metadata_batch(metadata_key, [video_id]).get(video_id, {})
            except Exception as metadata_exc:
                logger.info("YouTube metadata unavailable for reused transcript (%s)", type(metadata_exc).__name__)
            audio_nm = (reused_metadata.get("title") or os.path.basename(durable_full_path or "")).rsplit(".", 1)[0]
            audio_path_file = None
            video_len = 0
            channel_id = ""
            channel_url = ""
            subs_path = None
            subs_source = None
            subs_lang = None
            channel_name_from_dl = reused_metadata.get("channel_title") or config.get("usage_channel", "")
            upload_date = reused_metadata.get("upload_date", "")
            logger.info("TRANSCRIPT_REUSED: video_id=%s path=%s", video_id, durable_full_path)
        else:
            # Step 1: Download YouTube video (or subs only when uploader subs exist and YT_DOWNLOAD_IF_SUBS_Y=False)
            logger.info(f"[STEP 1/5] Downloading video: {v_url}")
            set_pipeline_context(video_id=video_id or "", stage="download")
            stt.clear_last_ytdlp_failure()
            if download_limiter:
                download_limiter.wait_for_admission()
            try:
                download_config = dict(config)
                if job_workspace is not None:
                    download_config['JOB_SUBS_DIR'] = job_workspace.subs_dir
                download_result = stt.yt_downloader(
                    URL=v_url,
                    DOWNLOAD_PATH=audio_path,
                    config=download_config,
                )
            
                if download_result is None:
                    error_category = "DOWNLOAD_FAILED"
                    detail = stt.get_last_ytdlp_failure_reason().strip()
                    error_msg = detail if detail else "Download failed after all retry attempts"
                    if any(word in error_msg.lower() for word in ("sign in", "private", "forbidden", "http error 403", "source unavailable")):
                        refusal = re.sub(r"[\r\n\t]+", " ", error_msg)[:240]
                        return _vr("SOURCE_UNAVAILABLE", video_id, f"YouTube refused caption access ({refusal}); retry on a later run", stage="download")
                    logger.error(f"[ERROR] {error_category} - URL: {v_url}")
                    logger.error(f"  Details: YouTube downloader returned None after retries — {error_msg}")
                    logger.error(f"  Possible causes: Network issue, IP block, video unavailable, or YouTube API change")
                    return _vr("download_failed", video_id, error_msg, stage="download")
            
                if len(download_result) >= 7 and download_result[0] == "__LIVE_SCHEDULED__":
                    logger.info("[STEP 1/5] Skipped (live/scheduled live event, no VOD): %s", v_url)
                    return _vr("live_scheduled", download_result[2], None, stage="download")
                if len(download_result) >= 7 and download_result[0] == "__VIDEO_UNAVAILABLE__":
                    logger.info("[STEP 1/5] Skipped (video unavailable or private): %s", v_url)
                    refusal = re.sub(r"[\r\n\t]+", " ", stt.get_last_ytdlp_failure_reason())[:240]
                    return _vr("video_unavailable", download_result[2], refusal or None, stage="download")
                if len(download_result) >= 7 and download_result[0] == "__SKIP_AUTO_SUBS_ONLY__":
                    logger.info("[STEP 1/5] Skipped (auto_subs_only channel, no subs): %s", v_url)
                    return _vr("skipped_auto_subs_only", download_result[2], None, stage="download")
                if len(download_result) >= 7 and download_result[0] == "__NO_AUTO_CAPTION__":
                    return _vr("NO_AUTO_CAPTION", download_result[2], "No YouTube automatic caption track was available", stage="download")
                if len(download_result) >= 7 and download_result[0] == "__SOURCE_UNAVAILABLE__":
                    refusal = re.sub(r"[\r\n\t]+", " ", stt.get_last_ytdlp_failure_reason())[:240]
                    return _vr("SOURCE_UNAVAILABLE", download_result[2], f"YouTube refused caption access ({refusal}); retry on a later run", stage="download")
            
                audio_path_file, audio_nm, video_id, video_len, channel_id, channel_url, subs_path, subs_source, subs_lang, channel_name_from_dl, upload_date = (
                    (*download_result, None, None, None, "", "")[:11]
                )
                subs_path_for_cleanup = subs_path
                if job_workspace is not None:
                    job_workspace.touch_active()
                download_triggered = audio_path_file is not None
                logger.info("DOWNLOAD_TRIGGERED: %s", download_triggered)
                if subs_path:
                    if subs_source == "auto":
                        logger.info("Using YouTube auto-generated captions (Whisper skipped)")
                    else:
                        logger.info("Using uploader subtitles for transcription (Whisper will be skipped)")
                logger.info(f"[STEP 1/5] ✓ Video downloaded successfully" if download_triggered else "[STEP 1/5] ✓ Subs only (no video download)")
                logger.info(f"  Video ID: {video_id}")
                logger.info(f"  Video Length: {video_len} seconds")
                logger.info(f"  Channel: {channel_id}")
                logger.info(f"  Audio file: {audio_nm}")
            
            except Exception as e:
                error_category = "DOWNLOAD_EXCEPTION"
                error_type = type(e).__name__
                error_msg = f"{error_type}: {str(e)}"
                logger.error(f"[ERROR] {error_category} - URL: {v_url}")
                logger.error(f"  Exception Type: {error_type}")
                logger.error(f"  Error Message: {str(e)}")
                logger.error(f"  Video ID extracted: {video_id if video_id else 'Failed to extract'}")
                logger.error(f"  Stack trace:", exc_info=True)
            
                # Check for specific error types
                if "page needs to be reloaded" in str(e).lower():
                    logger.error("  Cause: YouTube extractor change; yt-dlp likely outdated, update yt-dlp")
                elif "RegexMatchError" in error_type:
                    logger.error("  Cause: YouTube JavaScript structure changed or yt-dlp needs an update")
                elif "VideoUnavailable" in error_type:
                    logger.error(f"  Cause: Video is unavailable or private")
                elif "AgeRestrictedError" in error_type:
                    logger.error(f"  Cause: Age-restricted video")
                elif "Network" in error_type or "Connection" in error_type:
                    logger.error(f"  Cause: Network connectivity issue")
            
                return _vr("download_failed", video_id, error_msg, stage="download")
        
        # Step 3: Transcribe (uploader subs → plain text; else Whisper MLX)
        logger.info(f"[STEP 3/5] Starting transcription for video: {video_id}")
        if reused_transcription is not None:
            transcription = reused_transcription
            transcription_length = len(transcription)
            txt_file_name = os.path.basename(durable_full_path or f"{video_id}_full.txt")
            logger.info("WHISPER_USED: False (durable transcript reused)")
            logger.info("[STEP 3/5] ✓ Durable transcription reused (%d characters)", transcription_length)
        elif subs_path:
            logger.info("WHISPER_USED: False")
            try:
                transcription = stt.subtitle_file_to_plain_text(subs_path)
                if not (transcription or "").strip():
                    raise ValueError("Empty subtitle transcription")
                # base_name from title (audio_nm when subs-only); always append video_id so VID is never omitted
                raw_base = (audio_nm or "").rsplit(".", 1)[0] if "." in (audio_nm or "") else (audio_nm or video_id)
                max_len = config.get("FILENAME_MAX_LENGTH", 50) or 0
                base_name = stt.sanitize_filename(raw_base, max_length=max_len if max_len > 0 else 99999)
                if not base_name:
                    base_name = video_id
                elif video_id and video_id not in base_name:
                    base_name = f"{base_name}_{video_id}"
                # Fallback: extract lang from subs_path (e.g. abc123.en.vtt -> en)
                if not subs_lang and subs_path:
                    bn = os.path.basename(subs_path)
                    parts = bn.rsplit(".", 2)
                    if len(parts) >= 3 and len(parts[1]) <= 5:
                        subs_lang = parts[1]
                lang_suffix = f"_{subs_lang}" if subs_lang else ""
                subs_type = "auto_subs" if subs_source == "auto" else "subs"
                txt_file_name = fit_filename(
                    f"{base_name}{lang_suffix}_{subs_type}.txt", video_id or ""
                )
                transcription_length = len(transcription)
                # Save full transcription to output_new/full/ (skip when auto_subs and SAVE_FULL_WHEN_AUTO_SUBS=False)
                do_save_full = (subs_source != "auto") or config.get("SAVE_FULL_WHEN_AUTO_SUBS", False)
                if do_save_full:
                    full_txt_path = os.path.join(output_full_path, txt_file_name)
                    with open(full_txt_path, "w", encoding="utf-8-sig") as f:
                        f.write(transcription)
                    logger.info(f"  Full transcription saved: {full_txt_path}")
                    durable_full_path = full_txt_path
                else:
                    durable_full_path = _find_exact_durable_full_transcript(output_full_path, video_id or "")
                if should_write_transcript_cache(
                    enabled=bool(config.get('TRANSCRIPT_CACHE_ENABLED', True)),
                    durable_full_path=durable_full_path,
                    subs_source=subs_source,
                    save_full_when_auto_subs=bool(config.get('SAVE_FULL_WHEN_AUTO_SUBS', False)),
                ):
                    transcript_cache.put(
                        video_id or "",
                        transcription,
                        transcript_source=subs_source or "subs",
                    )
                    logger.info("  Transcript cache written for %s", video_id)
                logger.info(f"[STEP 3/5] ✓ Transcription from subtitles completed")
                logger.info(f"  Subtitle file: {subs_path}")
                logger.info(f"  Transcription length: {transcription_length} characters")
            except Exception as e:
                error_category = "SUBTITLE_READ_ERROR"
                error_msg = f"{type(e).__name__}: {str(e)}"
                logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
                logger.error(f"  Subtitle path: {subs_path}")
                if config.get('USE_JOB_WORKSPACE', True) and subs_path and video_id:
                    paths = job_workspace.list_subtitle_files() if job_workspace else [subs_path]
                    quarantine_job_subtitles(work_path, video_id, paths, reason=str(e)[:200])
                return _vr("captions_error", video_id, error_msg, stage="transcribe")
        else:
            logger.error("Captions-only policy refused audio/ASR fallback for %s", video_id)
            return _vr("NO_AUTO_CAPTION", video_id, "No automatic captions; audio/ASR fallback is disabled", stage="transcribe")

        if (video_id and os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower() == "api"):
            from drive_api_sink import DriveApiSink
            api_sink = config.get("DRIVE_API_SINK") or DriveApiSink()
            caption_revision_bytes = (transcription.strip() + "\n").encode("utf-8")
            if api_sink.already_uploaded(video_id=video_id, transcript=caption_revision_bytes):
                logger.info("Verified Drive output already exists for current auto-caption revision: %s", video_id)
                if subs_path:
                    delete_subtitle_file(subs_path)
                if job_workspace is not None:
                    job_workspace.remove_subtitle_files()
                pipeline_success = True
                return _vr("already_existed", video_id, None, stage="drive_dedupe", transcript_source="auto")

        direct_mode = config.get("LLM_PIPELINE_MODE", "legacy_two_stage") == "direct_luna"
        selected_model = (config.get("DIRECT_LLM_MODEL") or "gpt-6-luna") if direct_mode else main_llm.primary_model
        prompt_material = (str(config.get("DIRECT_PROMPT_SHA256", "") or globals().get("DIRECT_PROMPT_SHA256", "")) + "\n" + str(INPUT_PROMPT))
        generation_prompt_sha = hashlib.sha256(prompt_material.encode("utf-8")).hexdigest()
        caption_revision = hashlib.sha256((transcription.strip() + "\n").encode("utf-8")).hexdigest()
        cached_response = (job_workspace.load_generation_result(input_revision=caption_revision,
            model=str(selected_model), prompt_sha256=generation_prompt_sha) if job_workspace is not None else None)
        actual_models = [str(selected_model)]
        if cached_response is not None and job_workspace is not None:
            actual_models[0] = job_workspace.load_generation_model(
                input_revision=caption_revision, model=str(selected_model),
                prompt_sha256=generation_prompt_sha, default=str(selected_model))
        model_used_callback = lambda used_model: actual_models.__setitem__(0, str(used_model))
        # The cached-summary path skips legacy preprocessing, but the shared upload
        # path still needs the deterministic output name for its prompt metadata.
        output_file = derive_output_name(
            txt_file_name, config.get('MAIN_LLM_OUTPUT_SUFFIX', '5-mini'), video_id
        )
        if cached_response is not None:
            concise_transcription = transcription
            concise_length = len(concise_transcription)
        elif direct_mode:
            concise_transcription = transcription
            concise_length = len(concise_transcription)
        else:
            # Step 4: Token minimization (Option B: chunked when input exceeds limit)
            logger.info(f"[STEP 4/5] Starting token minimization with %s", config.get("PREPROCESS_LLM_MODEL"))
            logger.info(f"  Input length: {transcription_length} characters")
            n_tokens = stt.count_tokens(transcription)
            if n_tokens > stt.INPUT_TOKEN_LIMIT:
                logger.info(f"  Input tokens ({n_tokens}) exceed limit; using 2-step chunked minimization")
            try:
                default_ret = config.get("NANO_RETENTION_DEFAULT") or (80, 95)
                auto_ret = config.get("NANO_RETENTION_AUTO_SUBS") or (60, 80)
                if isinstance(default_ret, (list, tuple)) and len(default_ret) >= 2:
                    d_min, d_max = int(default_ret[0]), int(default_ret[1])
                else:
                    d_min, d_max = 80, 95
                if isinstance(auto_ret, (list, tuple)) and len(auto_ret) >= 2:
                    a_min, a_max = int(auto_ret[0]), int(auto_ret[1])
                else:
                    a_min, a_max = 60, 80
                is_auto_subs = subs_source == "auto"
                r_min, r_max = (a_min, a_max) if is_auto_subs else (d_min, d_max)
                token_query = build_token_query(r_min, r_max, auto_subs=is_auto_subs)
                skip_merge = bool(config.get("SKIP_MERGE_REMINIMIZE", True))
                if is_auto_subs:
                    logger.info("  Nano retention: %d~%d%% (auto_subs)", r_min, r_max)
                pre = preprocessor or create_transcript_preprocessor(
                    config.get("PREPROCESS_BACKEND", "cloud_api"),
                    openai_client,
                )
                set_pipeline_context(stage="preprocess", backend=config.get("PREPROCESS_BACKEND", "cloud_api"))
                concise_transcription = pre.minimize(
                    TOKEN_INPUT_ROLE,
                    token_query,
                    transcription,
                    model=config.get('PREPROCESS_LLM_MODEL', 'gpt-5-nano-2025-08-07'),
                    skip_merge_reminimize=skip_merge,
                )
                concise_length = len(concise_transcription)
                reduction_rate = (1 - concise_length / transcription_length) * 100 if transcription_length > 0 else 0
                logger.info(f"[STEP 4/5] ✓ Token minimization completed")
                logger.info(f"  Output length: {concise_length} characters")
                logger.info(f"  Reduction rate: {reduction_rate:.1f}%")

            except Exception as e:
                error_category = "TOKEN_MINIMIZATION_ERROR"
                error_type = type(e).__name__
                error_msg = f"{error_type}: {str(e)}"
                logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
                logger.error(f"  Exception Type: {error_type}")
                logger.error(f"  Error Message: {str(e)}")

                # Check for API-specific errors
                if "APIError" in error_type or "RateLimitError" in error_type:
                    logger.error(f"  Cause: OpenAI API error - check API key and rate limits")
                elif "AuthenticationError" in error_type:
                    logger.error(f"  Cause: Invalid API key")
                elif "Timeout" in error_type:
                    logger.error(f"  Cause: Request timeout - network issue")

                logger.error(f"  Stack trace:", exc_info=True)
                return _vr("api_error", video_id, error_msg, stage="preprocess")

            # Step 5: Save concise transcription
            logger.info(f"[STEP 5/5] Saving concise transcription")
            try:
                concise_file_path = os.path.join(output_smm_path, output_file)

                with open(concise_file_path, 'w', encoding='utf-8-sig') as f:
                    f.write(concise_transcription)

                file_size = os.path.getsize(concise_file_path)
                logger.info(f"[STEP 5/5] ✓ Concise transcription saved")
                logger.info(f"  File: {output_file}")
                logger.info(f"  File size: {file_size} bytes")

            except PermissionError as e:
                error_category = "FILE_PERMISSION_ERROR"
                error_msg = f"PermissionError: {str(e)}"
                logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
                logger.error(f"  File path: {concise_file_path}")
                logger.error(f"  Cause: Insufficient permissions to write file")
                logger.error(f"  Solution: Check directory permissions")
                return _vr("file_error", video_id, error_msg, stage="save")
            except OSError as e:
                error_category = "FILE_SYSTEM_ERROR"
                error_msg = f"OSError: {str(e)}"
                logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
                logger.error(f"  File path: {concise_file_path}")
                logger.error(f"  Cause: File system error (disk full, path too long, etc.)")
                return _vr("file_error", video_id, error_msg, stage="save")
            except Exception as e:
                error_category = "FILE_SAVE_ERROR"
                error_type = type(e).__name__
                error_msg = f"{error_type}: {str(e)}"
                logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
                logger.error(f"  Exception Type: {error_type}")
                logger.error(f"  File path: {concise_file_path}")
                logger.error(f"  Stack trace:", exc_info=True)
                return _vr("file_error", video_id, error_msg, stage="save")

        # Step 6: defer prompt log to single writer
        if not direct_mode:
            pending_prompt_entries.append({
                "prompt": f'{TOKEN_QUERY}_{output_file}',
                "task": PRE_TASK_TYPE,
            })
        
        # Step 7: Generate full summary (Option B: chunked when concise exceeds limit)
        logger.info(
            "[STEP 6/7] Generating full summary with %s (%s)",
            config.get("DIRECT_LLM_MODEL", "gpt-6-luna") if direct_mode else main_llm.primary_model,
            "openai_responses" if direct_mode else main_llm.primary_provider,
        )
        if not direct_mode and main_llm.has_fallback:
            logger.info(
                "  Fallback configured: %s (%s)",
                main_llm.fallback_model,
                main_llm.fallback_provider,
            )
        logger.info(f"  Input length: {concise_length} characters")
        concise_tokens = stt.count_tokens(concise_transcription)
        if concise_tokens > stt.INPUT_TOKEN_LIMIT:
            logger.info(f"  Concise tokens ({concise_tokens}) exceed limit; using 2-step chunked summarization")
        set_pipeline_context(stage="summarize", backend="openai_responses" if direct_mode else main_llm.primary_provider)
        if provider_cooldown:
            provider_cooldown.wait_if_needed()
        try:
            if cached_response is not None:
                response = cached_response
                logger.info("Resuming upload from revision-bound generated summary for %s", video_id)
            elif direct_mode:
                try:
                    response, usage = summarize_with_pipeline(
                        "direct_luna", direct_client=openai_client, main_llm=main_llm,
                        direct_transcription=transcription, legacy_transcription=concise_transcription,
                        filename=audio_nm, video_id=video_id, config=config, prompt=INPUT_PROMPT,
                    )
                except ResponsesCallError as exc:
                    if exc.usage is None:
                        return _vr("manual_review", video_id, f"{exc.category}: {exc}", stage="summarize")
                    _append_llm_usage(config.get("DATA_ROOT", base_path), exc.usage.to_dict(), video_id)
                    raise
                _append_llm_usage(config.get("DATA_ROOT", base_path), usage.to_dict(), video_id)
            else:
                response, _unused_usage = summarize_with_pipeline(
                    "legacy_two_stage", direct_client=openai_client, main_llm=main_llm,
                    direct_transcription=transcription, legacy_transcription=concise_transcription,
                    filename=audio_nm, video_id=video_id, config=config, prompt=INPUT_PROMPT,
                    model_used_callback=model_used_callback,
                )
            if cached_response is None and job_workspace is not None:
                job_workspace.save_generation_result(input_revision=caption_revision,
                    model=str(selected_model), prompt_sha256=generation_prompt_sha, summary=response,
                    generated_model=actual_models[0])
            response_length = len(response)
            logger.info(f"[STEP 6/7] ✓ Full summary generated")
            logger.info(f"  Response length: {response_length} characters")
            
        except Exception as e:
            error_category = "SUMMARY_GENERATION_ERROR"
            error_type = type(e).__name__
            error_msg = f"{getattr(e, 'category', error_type)}: {str(e)}"
            if provider_cooldown and ("429" in str(e) or "RateLimit" in error_type):
                provider_cooldown.note_rate_limit()
            logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
            logger.error(f"  Exception Type: {error_type}")
            logger.error(f"  Error Message: {str(e)}")
            
            if "APIError" in error_type:
                logger.error(f"  Cause: OpenAI API error")
                logger.error(f"  Check: API key validity, rate limits, token limits")
            elif "RateLimitError" in error_type:
                logger.error(f"  Cause: Rate limit exceeded")
                logger.error(f"  Solution: Wait and retry, or upgrade API plan")
            elif "Timeout" in error_type:
                logger.error(f"  Cause: Request timeout")
                logger.error(f"  Solution: Check network connection")
            
            logger.error(f"  Stack trace:", exc_info=True)
            return _vr("api_error", video_id, error_msg, stage="summarize" if direct_mode else "preprocess")
        
        # Step 8: Save markdown (YYYY_MM_DD/채널명_파일명.md, usage_channel from channel_df)
        logger.info(f"[STEP 7/7] Saving markdown file")
        md_file_path = ""
        try:
            output_file = derive_output_name(
                txt_file_name, config.get('MAIN_LLM_OUTPUT_SUFFIX', '5-mini'), video_id, "md"
            )
            # Resolve channel: usage_channel (meta) > download > fromInput|unknown
            ch_raw = config.get("usage_channel") or (channel_name_from_dl if channel_name_from_dl else "")
            if ch_raw:
                channel_prefix = sanitize_channel_name(ch_raw)
            elif config.get("from_input"):
                channel_prefix = "fromInput"
            else:
                channel_prefix = "unknown"
            if channel_prefix:
                output_file = f"{channel_prefix}_{output_file}"
            # Filesystems cap names at 255 UTF-8 bytes: shrink only the title so the
            # video ID and suffix/extension survive (SUE-1298 follow-up).
            output_file = fit_filename(
                output_file,
                video_id or "",
                protect_prefix=f"{channel_prefix}_" if channel_prefix else "",
            )
            date_folder = v_date.replace("-", "_")  # 2026-01-28 -> 2026_01_28
            existing_canonical = _drive_canonical_relative_path(video_id or "", config, base_path)
            if existing_canonical:
                existing_parts = Path(existing_canonical).parts
                if len(existing_parts) > 1:
                    date_folder = existing_parts[0]
                output_file = Path(existing_canonical).name
            date_dir = os.path.join(output_md_path, date_folder)
            md_file_path = os.path.join(date_dir, output_file)  # vault path (mirror target only)

            # Mobile MD: YAML frontmatter + v2 body (Phase 1b)
            from scripts.md_mobile_utils import (
                assemble_mobile_md,
                build_save_entry,
                prepare_mobile_body,
            )

            body, tags, title, tldr = prepare_mobile_body(response)
            if not title:
                title = (audio_nm or "")[:120]
            suffix = config.get("MAIN_LLM_OUTPUT_SUFFIX", "5-mini")
            lang = (subs_lang or "ko").lower() if subs_lang else "ko"
            if lang == "jp":
                lang = "ja"
            ud = (upload_date[:10] if upload_date and len(upload_date) >= 10 else "")
            source_url = v_url if v_url else (f"https://www.youtube.com/watch?v={video_id}" if video_id else "")
            save_entry = build_save_entry(
                md_abs_path=md_file_path,
                md_root=output_md_path,
                vid=video_id or "",
                channel=channel_prefix,
                upload_date=ud,
                transcript_date=v_date,
                lang=lang,
                suffix=suffix,
                source_url=source_url,
                tags=_tags_with_channel_extras(tags, ch_raw),
                title=title,
                tldr=tldr,
            )
            content_to_write = assemble_mobile_md(save_entry, body)

            # Final MD is staged locally (work/retry cache), then published: Drive Desktop
            # (canonical, all channels) + optional Obsidian mirror into OUTPUT_MD_PATH
            # (obsidian-marked channels only). Failures of the two are isolated.
            from scripts.drive_yt_summary.publish import publish_final_md, staging_root

            work_path_cfg = (config.get("WORK_PATH") or "").strip()
            rel_md = f"{date_folder}/{output_file}"
            staging_file = os.path.join(
                str(staging_root(work_path_cfg, base_path)), date_folder, output_file
            )
            atomic_write_text_with_retry(
                staging_file, content_to_write, encoding="utf-8-sig", log=logger
            )
            api_verified = False
            if (os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower() == "api"):
                transcript_bytes = (transcription.strip() + "\n").encode("utf-8")
                summary_bytes = content_to_write.encode("utf-8-sig")
                transcript_staging = staging_file + ".transcript.md"
                atomic_write_text_with_retry(transcript_staging, transcript_bytes.decode("utf-8"), encoding="utf-8", log=logger)
                profile_revision = config.get("DIRECT_PROMPT_SHA256", "") or globals().get("DIRECT_PROMPT_SHA256", "")
                repo_commit = os.getenv("P03_REPO_COMMIT", "").strip()
                if not repo_commit:
                    try:
                        commit_result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=_PROJECT_ROOT,
                            capture_output=True, text=True, timeout=3, check=True)
                        repo_commit = commit_result.stdout.strip()
                    except Exception:
                        repo_commit = "unavailable"
                metadata = {
                    "url": source_url, "channel": ch_raw or channel_name_from_dl or "",
                    "published_at": upload_date or "", "caption_track": {"lang": subs_lang or "", "kind": subs_source or "auto"},
                    "model": actual_models[0],
                    "provider": config.get("MAIN_LLM_PROVIDER", "openai"),
                    "effort": config.get("DIRECT_LLM_REASONING_EFFORT", "") if direct_mode else "",
                    "prompt_profile_revision": profile_revision, "repo_commit": repo_commit,
                    "run_id": run_id, "host_label": os.getenv("P03_HOST_LABEL", os.uname().nodename if hasattr(os, "uname") else ""),
                    "transcript_date": v_date, "created_at": datetime.now().astimezone().isoformat(),
                }
                sink = api_sink or config.get("DRIVE_API_SINK") or DriveApiSink()
                upload_receipt = sink.upload_video(summary_name=output_file, summary=summary_bytes,
                                                   transcript=transcript_bytes, metadata=metadata, video_id=video_id or "")
                _record_jev_drive_upload(config, upload_receipt, output_file, summary_bytes)
                api_verified = True
                if subs_path:
                    delete_subtitle_file(subs_path)
                    subs_path_for_cleanup = None
                Path(staging_file).unlink(missing_ok=True)
                Path(transcript_staging).unlink(missing_ok=True)
                effective_md_path = "drive-api:" + output_file
            else:
                pub = publish_final_md(
                    rel_path=rel_md,
                    content=content_to_write,
                    staging_path=staging_file,
                    md_root=output_md_path,
                    mirror=bool(config.get("obsidian_mirror", False)),
                    base_path=base_path,
                    work_path=work_path_cfg,
                    video_id=video_id or "",
                    title=title,
                    never_mirror=(str(ch_raw).strip().casefold() == "bromath"),
                    retain_staging=bool(config.get("from_input")),
                )
                if (config.get("from_input") and pub.drive_action == "unchanged"
                        and not manual_video_input.verified_file_readback(pub.drive_path, content_to_write)):
                    pub = publish_final_md(
                        rel_path=rel_md, content=content_to_write, staging_path=staging_file,
                        md_root=output_md_path, mirror=bool(config.get("obsidian_mirror", False)),
                        base_path=base_path, work_path=work_path_cfg, video_id=video_id or "",
                        title=title, never_mirror=(str(ch_raw).strip().casefold() == "bromath"),
                        retain_staging=True, force_rewrite=True,
                    )
                if (config.get("from_input") and pub.drive_ok
                        and manual_video_input.verified_file_readback(pub.drive_path, content_to_write)):
                    Path(staging_file).unlink(missing_ok=True)
                for err in pub.errors:
                    logger.error("Final markdown publish issue (%s): %s", rel_md, err)
                if pub.mirror_action in ("mirrored", "unchanged"):
                    effective_md_path = pub.mirror_path
                elif pub.drive_ok:
                    effective_md_path = pub.drive_path
                elif os.path.isfile(staging_file):
                    logger.warning("Markdown kept in local staging only (Drive failed): %s", staging_file)
                    effective_md_path = staging_file
                else:
                    raise RuntimeError("final markdown publish failed: " + "; ".join(pub.errors))

            assert effective_md_path is not None
            md_file_size = len(summary_bytes) if api_verified else os.path.getsize(effective_md_path)
            logger.info(f"[STEP 7/7] ✓ Markdown saved")
            logger.info(f"  File: {effective_md_path}")
            logger.info(f"  File size: {md_file_size} bytes")
            result_md_path = effective_md_path
            if (config.get("from_input") and os.path.isfile(staging_file)
                    and (not manual_video_input.verified_file_readback(effective_md_path, content_to_write)
                         or (not api_verified and not manual_video_input.verified_file_readback(
                             pub.drive_path, content_to_write)))):
                # Keep the exact generated bytes available for a later Drive retry
                # when a path-level publish result fails content readback.
                result_md_path = staging_file
            if (config.get("from_input") and not api_verified and not pub.drive_ok
                    and os.path.isfile(staging_file)):
                result_md_path = staging_file

            # Defer metadata/catalog to single writer
            method = ("transcript_reuse" if reused_transcription is not None else
                      ("whisper" if not subs_path else ("subs" if subs_source == "uploader" else "auto_subs")))
            jsonl_path = os.path.join(config.get("DATA_ROOT", base_path), "video_metadata_live.jsonl")
            pending_metadata = {
                "jsonl": {
                    "path": jsonl_path,
                    "upload_date": upload_date or "",
                    "video_id": video_id,
                    "transcript_date": v_date,
                    "method": method,
                    "md_path": effective_md_path,
                    "has_yid": True,
                }
            }
            wp = (config.get("WORK_PATH") or "").strip()
            dr = config.get("DATA_ROOT") or resolve_data_root(base_path, wp or None)
            # Catalog indexes the vault; only mirrored notes exist there.
            if not api_verified and pub.mirror_action in ("mirrored", "unchanged"):
                pending_catalog = {
                    "work_path": wp,
                    "data_root": dr,
                    "entry": save_entry,
                }

        except Exception as e:
            error_category = "MARKDOWN_SAVE_ERROR"
            error_type = type(e).__name__
            error_msg = f"{error_type}: {str(e)}"
            logger.error(f"[ERROR] {error_category} - Video ID: {video_id}")
            logger.error(f"  Exception Type: {error_type}")
            logger.error(f"  File path: {md_file_path or '(unknown)'}")
            logger.error(f"  Stack trace:", exc_info=True)
            return _vr("file_error", video_id, error_msg, stage="save")
        
        pending_prompt_entries.append({
            "prompt": INPUT_PROMPT,
            "task": MAIN_TASK_TYPE,
        })
        
        logger.info(f"[SUCCESS] All processes completed for video: {video_id}")
        logger.info("  Summary: Downloaded → Transcribed → %s → Saved",
                    "Summarized (Luna single-pass)" if direct_mode else "Minimized → Summarized")
        pipeline_success = True
        ts = "whisper" if not subs_path else (subs_source or "subs")
        return _vr(
            "success",
            video_id,
            None,
            stage="complete",
            transcript_source=ts,
            output_md_path_res=result_md_path,
            catalog_updates=pending_catalog,
            prompt_entries=pending_prompt_entries,
            metadata_updates={**pending_metadata, "model": actual_models[0],
                              "drive_verified": bool(api_verified or (not api_verified and pub.drive_ok and
                                  manual_video_input.verified_file_readback(pub.drive_path, content_to_write)))},
        )
        
    except KeyboardInterrupt:
        logger.warning(f"[INTERRUPTED] Process interrupted by user for video: {v_url}")
        logger.warning(f"  Video ID: {video_id if video_id else 'Unknown'}")
        raise  # Re-raise to be handled by main()
        
    except Exception as e:
        error_category = error_category or "UNKNOWN_ERROR"
        error_type = type(e).__name__
        error_msg = f"{error_type}: {str(e)}"
        logger.error(f"[ERROR] {error_category} - Video URL: {v_url}")
        logger.error(f"  Exception Type: {error_type}")
        logger.error(f"  Error Message: {str(e)}")
        logger.error(f"  Video ID: {video_id if video_id else 'Failed to extract'}")
        logger.error(f"  Context: Unexpected error in process_single_video")
        logger.error(f"  Stack trace:", exc_info=True)
        return _vr("error", video_id or "unknown", error_msg, stage="error")
    finally:
        clear_video_context()
        if job_workspace is not None:
            if pipeline_success:
                job_workspace.cleanup(force=True)
            else:
                job_workspace.touch_active()

def process_videos(config: dict):
    """Main function to process all videos."""
    run_started_monotonic = time.monotonic()
    run_budget_seconds = float(os.getenv("P03_RUN_BUDGET_MIN", "100")) * 60
    logger.info("=" * 60)
    logger.info(f"Speech-to-Text v{APP_VERSION} - Starting video processing")
    logger.info("=" * 60)
    
    # Load configuration
    base_path = config['BASE_PATH']
    data_root = config['DATA_ROOT']
    run_record = config.get("_RUN_RECORD") or RunRecord()
    run_id = run_record.run_id
    inventory_coverage_ledger = channel_crawl.BatchCoverageLedger()
    run_started_at = utc_now_iso()
    api_backend = os.getenv(
        "P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop"
    ).strip().lower() == "api"
    inventory_sink = None
    inventory_start_written = False
    inventory_cutoff = None
    inventory_counts = {"unresolved": 0}
    inventory_incomplete_reasons = set()

    def _mark_inventory_incomplete(reason):
        reason = str(reason or "").strip()
        if reason and reason not in inventory_incomplete_reasons:
            inventory_incomplete_reasons.add(reason)
            inventory_counts["unresolved"] += 1

    def _mark_discovery_state_failure(reason):
        _mark_inventory_incomplete(reason)
        inventory_discovery["complete"] = False
        inventory_discovery["discovery_complete"] = False

    # Missing files are not empty-state evidence. Continue where possible so
    # the run can recover, but preserve the missing source as an incomplete
    # coverage reason. Existing files are validated by their typed readers.
    state_paths = {
        "input_df": os.path.join(data_root, "input_df.csv"),
        "output_df": os.path.join(data_root, "output_df_new.csv"),
        "manual_ledger": os.path.join(data_root, "manual_input_status.csv"),
    }
    if config.get("CHANNEL_CRAWL"):
        state_paths.update({
            "channel_df": os.path.join(data_root, channel_crawl.CHANNEL_DF_FILENAME),
            "crawl_queue": os.path.join(data_root, channel_crawl.CRAWL_QUEUE_FILENAME),
        })
    for state_name, state_path in state_paths.items():
        if not os.path.isfile(state_path):
            _mark_inventory_incomplete(f"{state_name}_missing")

    if api_backend:
        try:
            inventory_cutoff = (channel_crawl.inventory_cutoff_snapshot(data_root, config)
                                if config.get("CHANNEL_CRAWL") else {
                                    "mode": "manual_selection",
                                    "manual_since": (os.getenv("P03_MANUAL_SINCE") or "").strip() or None,
                                    "sheet_import_since": (os.getenv("P03_SHEET_IMPORT_SINCE") or "").strip() or None,
                                    "selected_max": config.get("MAX_VIDEOS"),
                                })
        except Exception as exc:
            inventory_cutoff = {"mode": "unavailable"}
            logger.warning("Could not snapshot the inventory discovery cutoff: %s: %s",
                           type(exc).__name__, exc)
            _mark_inventory_incomplete("discovery_cutoff_read_failed")
        try:
            inventory_sink = config.get("DRIVE_API_SINK")
            if inventory_sink is None:
                from drive_api_sink import DriveApiSink
                inventory_sink = DriveApiSink()
                config["DRIVE_API_SINK"] = inventory_sink
            if callable(getattr(inventory_sink, "write_inventory", None)):
                provisional_inventory = build_inventory_record(
                    producer_run_id=run_id,
                    coverage_started_at=run_started_at,
                    cutoff=inventory_cutoff,
                    discovery_complete=False,
                    completed=False,
                    manifest_readback_verified=False,
                    all_successes_present=False,
                )
                stored = inventory_sink.write_inventory(provisional_inventory, start=True)
                inventory_start_written = True
                logger.info("Started incomplete canonical manifest inventory run %s (revision=%s)",
                            run_id, stored.get("inventory_revision"))
        except Exception as exc:
            logger.error("Could not start canonical manifest inventory coverage: %s: %s",
                         type(exc).__name__, exc)
            _mark_inventory_incomplete("inventory_start_write_failed")

    def _finish_manifest_inventory(*, completed, counts, discovery_report):
        run_record.warn(*(inventory_incomplete_reasons - {"run_budget_reached"}))
        if not discovery_report.get("discovery_complete", discovery_report.get("complete")):
            run_record.warn("channel_discovery_incomplete")
        coverage_ledger = (discovery_report or {}).get("coverage_ledger")
        if isinstance(coverage_ledger, channel_crawl.BatchCoverageLedger):
            coverage_ledger.classify_pending_as_unresolved()
            channel_crawl._sync_coverage_report(discovery_report)
            discovery_complete = bool(discovery_report.get(
                "discovery_complete", discovery_report.get("complete"),
            ))
            discovery_report["complete"] = bool(
                discovery_complete and coverage_ledger.is_complete()
            )
        else:
            discovery_complete = bool(discovery_report and discovery_report.get("complete"))
        if not api_backend or inventory_sink is None or not callable(getattr(inventory_sink, "write_inventory", None)):
            return
        cutoff = (discovery_report.get("cutoff") if discovery_report else None)
        scope_ids = set(inventory_scope_video_ids)
        outcomes = dict((discovery_report or {}).get("queue_scope_outcomes") or {})
        outcomes.update(inventory_outcomes)
        if discovery_report:
            scope_ids.update(discovery_report.get("queue_scope_video_ids") or ())
            for video_id in discovery_report.get("retry_exhausted_video_ids") or ():
                outcomes.setdefault(str(video_id), "retry_exhausted")
        reconciled = reconcile_inventory_scope(
            scope_ids,
            outcomes,
            extra_unresolved=(
                int(counts.get("unresolved", 0)) +
                int((discovery_report or {}).get("channel_unresolved", 0)) +
                int((discovery_report or {}).get("queue_scope_unresolved", 0))
            ),
        )
        final_counts = {key: reconciled[key] for key in ("succeeded", "failed", "unresolved")}
        incomplete_reasons = set(inventory_incomplete_reasons)
        if not reconciled.get("count_partition_verified"):
            incomplete_reasons.add("inventory_count_partition_failed")
        if not discovery_complete:
            incomplete_reasons.add("channel_discovery_incomplete")
        if final_counts["failed"]:
            incomplete_reasons.add("source_processing_failed")
        if final_counts["unresolved"] and not incomplete_reasons:
            incomplete_reasons.add("unresolved_source_coverage")
        record = build_inventory_record(
            producer_run_id=run_id,
            coverage_started_at=run_started_at,
            cutoff=cutoff,
            succeeded=final_counts["succeeded"],
            failed=final_counts["failed"],
            unresolved=final_counts["unresolved"],
            scope_count=reconciled["scope_count"],
            manifest_succeeded=reconciled["manifest_succeeded"],
            coverage_state_valid=(
                not inventory_incomplete_reasons and
                (not isinstance(coverage_ledger, channel_crawl.BatchCoverageLedger)
                 or coverage_ledger.is_complete())
            ),
            count_partition_verified=reconciled.get("count_partition_verified", False),
            discovery_complete=discovery_complete,
            all_successes_present=False,
            manifest_readback_verified=False,
            completed=completed,
            now=utc_now_iso() if completed else None,
        )
        record["incomplete_reason"] = "; ".join(sorted(incomplete_reasons)) or None
        record["source_counts"]["terminal_skipped"] = reconciled["terminal_skipped"]
        try:
            stored = inventory_sink.write_inventory(
                record,
                start=not inventory_start_written,
                success_video_ids=reconciled["success_video_ids"],
            )
            logger.info("Canonical manifest inventory coverage: complete=%s discovery_complete=%s "
                        "succeeded=%s failed=%s unresolved=%s revision=%s",
                        stored.get("inventory_complete"), stored.get("discovery_complete"),
                        (stored.get("source_counts") or {}).get("succeeded"),
                        (stored.get("source_counts") or {}).get("failed"),
                        (stored.get("source_counts") or {}).get("unresolved"),
                        stored.get("inventory_revision"))
        except Exception as exc:
            logger.error("Canonical manifest inventory coverage write failed: %s: %s",
                         type(exc).__name__, exc)

    inventory_discovery = {
        "enabled": bool(config.get("CHANNEL_CRAWL")),
        # No channel discovery is required for a manual-only selected scope.
        "complete": not bool(config.get("CHANNEL_CRAWL")),
        "discovery_complete": not bool(config.get("CHANNEL_CRAWL")),
        "unresolved": 0,
        "cutoff": inventory_cutoff,
        "queue_scope_video_ids": [],
        "queue_scope_outcomes": {},
        "retry_exhausted_video_ids": [],
        "queue_scope_unresolved": 0,
        "coverage_ledger": inventory_coverage_ledger,
        "_coverage_ledger_created_at_batch": True,
    }
    inventory_scope_video_ids = set()
    inventory_outcomes = {}
    if os.getenv("P03_SHEET_IMPORT_ENABLED", "0").strip() == "1":
        since = (os.getenv("P03_SHEET_IMPORT_SINCE") or "").strip()
        if not import_manual_urls_from_sheet._valid_date(since):
            logger.warning("Manual Google Sheet import skipped: P03_SHEET_IMPORT_SINCE must be a valid YYYY-MM-DD date")
            _mark_inventory_incomplete("sheet_import_cutoff_invalid")
        else:
            sa_key = (os.getenv("P03_GOOGLE_SA_JSON") or "").strip()
            if not sa_key or not os.path.isfile(sa_key):
                logger.warning("Manual Google Sheet import skipped: P03_GOOGLE_SA_JSON key file is missing")
                _mark_inventory_incomplete("sheet_import_credentials_unavailable")
            else:
                try:
                    imported = import_manual_urls_from_sheet.import_from_sheet(data_root, since=since) or {}
                    run_record.manual_rows("sheet", imported.get("skipped") or {})
                    run_record.left_over("sheet_import_cap", imported.get("deferred") or 0)
                    run_record.warn(imported.get("error"))
                except Exception as exc:
                    logger.warning("Manual Google Sheet import failed; continuing batch: %s: %s", type(exc).__name__, exc)
                    _mark_inventory_incomplete("sheet_import_failed")
    work_path = config.get('WORK_PATH') or base_path
    if work_path != base_path:
        logger.info("WORK_PATH set: audio, yt_subs, and prompt/logs use local path (iCloud sync avoided): %s", work_path)
    if data_root != base_path:
        logger.info("DATA_ROOT set: hot CSV / crawl queue / video_metadata_live.jsonl: %s", data_root)
    hf_path = config['HF_HOME']
    logger.info(
        "Channel crawl options: FILTERING_SHORTS_MINUTES=%s, CRAWL_QUEUE_MAX_RETRIES=%s",
        config.get("FILTERING_SHORTS_MINUTES", 3),
        config.get("CRAWL_QUEUE_MAX_RETRIES", 3),
    )
    
    # Setup paths (audio + yt_subs + prompt logs on work_path when set, to avoid iCloud Errno 11 on writes)
    audio_path = os.path.join(work_path, 'audio')
    prompt_path = (
        os.path.join(work_path, 'prompt')
        if work_path != base_path
        else os.path.join(base_path, 'prompt')
    )
    output_full_path = os.path.join(base_path, 'output_new', 'full')
    output_smm_path = os.path.join(base_path, 'output_new', 'summary')
    output_md_path = config['OUTPUT_MD_PATH']
    prompt_log_path = os.path.join(prompt_path, 'logs')
    output_df_path = os.path.join(data_root, 'output_df_new.csv')
    
    # Create directories
    yt_subs_path = os.path.join(work_path, 'yt_subs')
    directories_to_create = [audio_path, output_full_path, output_smm_path, output_md_path, prompt_log_path, yt_subs_path]
    
    # Add optional OUTPUT_MD_GIT if configured
    if config.get('OUTPUT_MD_GIT'):
        directories_to_create.append(config['OUTPUT_MD_GIT'])
    
    for path in directories_to_create:
        try:
            os.makedirs(path, exist_ok=True)
            logger.debug(f"Directory ready: {path}")
        except Exception as e:
            logger.error(f"Failed to create directory {path}: {str(e)}")
            raise
    
    # Initialize clients
    openai_client, xai_client, main_llm = initialize_clients(config)
    
    run_record.stage("discovery")
    url_list = []
    retry_urls = set()  # spaced retries and caption rechecks; processed after everything else
    meta_for_channel_crawl = []
    url_from_input_set = set()
    direct_input_set = set()  # every URL read from input_df.csv (even if also in a channel)
    crawl_queue_df = None
    shorts_recorded_count = 0
    if config.get('CHANNEL_CRAWL'):
        try:
            output_df = load_output_df_only(data_root)
        except Exception as exc:
            logger.warning("Could not read output_df state for channel coverage: %s", exc)
            _mark_discovery_state_failure("output_df_read_failed")
            _finish_manifest_inventory(completed=False, counts=inventory_counts,
                                       discovery_report=inventory_discovery)
            raise
        logger.info("Channel crawl: building persistent queue from channel_df.csv...")
        try:
            crawl_queue_df, candidate_df, shorts_rows = channel_crawl.build_queue_and_get_candidates(
                data_root,
                config,
                output_df,
                has_drive_canonical=lambda vid: _has_drive_canonical_for_video(vid, config, base_path),
                discovery_report=inventory_discovery,
            )
            if shorts_rows:
                shorts_df = pd.DataFrame(shorts_rows)
                if len(shorts_df) > 0:
                    # Avoid duplicate append for the same video_id already in output_df.
                    existing_v_ids = set(output_df["v_id"].astype(str).str.strip()) if "v_id" in output_df.columns else set()
                    shorts_df["v_id"] = shorts_df["v_id"].astype(str).str.strip()
                    shorts_df = shorts_df[~shorts_df["v_id"].isin(existing_v_ids)]
                    if len(shorts_df) > 0:
                        shorts_recorded_count = len(shorts_df)
                        output_df = pd.concat([output_df, shorts_df], ignore_index=True)
                        _save_output_df_with_retry(output_df, output_df_path)
                        for video_id in shorts_df["v_id"].astype(str).str.strip():
                            if not video_id:
                                continue
                            inventory_scope_video_ids.add(video_id)
                            inventory_outcomes[video_id] = channel_crawl.SHORTS_STATUS
                            inventory_coverage_ledger.classify_video_id(
                                video_id, "success-verified", reason="shorts_output_persisted",
                                status=channel_crawl.SHORTS_STATUS,
                            )
                        logger.info(
                            "Channel crawl: recorded %d shorts as status=%s to output_df",
                            len(shorts_df),
                            channel_crawl.SHORTS_STATUS,
                        )
            if candidate_df is not None and len(candidate_df) > 0:
                url_list = candidate_df["url"].astype(str).tolist()
                if "is_retry" in candidate_df.columns:
                    retry_urls = set(candidate_df.loc[candidate_df["is_retry"].astype(bool), "url"].astype(str))
                meta_for_channel_crawl = []
                url_from_input_set = set()
                for _, r in candidate_df.iterrows():
                    meta_for_channel_crawl.append({
                        "url": str(r.get("url", "")),
                        "published_at": str(r.get("published_at", "")),
                        "channel_id": str(r.get("channel_id", "")),
                        "usage_channel": str(r.get("usage_channel", "")).strip(),
                        "video_id": str(r.get("video_id", "")),
                        "default_audio_lang": str(r.get("default_audio_lang", "")),
                        "auto_subs_only": bool((str(r.get("auto_sub_only", "")).strip())),
                        "obsidian_mirror": channel_crawl.is_obsidian_on(r.get("obsidian")),
                        "caption_recheck": str(r.get("last_error", "")).strip() == channel_crawl.NO_AUTO_CAPTION_STATUS,
                    })
            else:
                url_list = []
                meta_for_channel_crawl = []
        except ValueError as e:
            # ValueError/UnicodeError 계열 메시지 출력
            error_msg = str(e) if e else "Configuration error"
            logger.error("[ERROR] Channel crawl config: %s", error_msg)
            _finish_manifest_inventory(
                completed=False,
                counts=inventory_counts,
                discovery_report=inventory_discovery,
            )
            run_record.fail(error_msg)
            return
        except Exception as e:
            state_name = getattr(e, "state_name", "channel_discovery")
            reason = f"{state_name}_read_failed" if state_name.endswith("df") or state_name in {
                "crawl_queue", "input_df"
            } else "channel_discovery_failed"
            logger.error("Channel crawl state/discovery failed: %s: %s", type(e).__name__, e)
            _mark_discovery_state_failure(reason)
            _finish_manifest_inventory(
                completed=False,
                counts=inventory_counts,
                discovery_report=inventory_discovery,
            )
            run_record.fail(f"{reason}: {type(e).__name__}: {e}")
            return
        logger.info(f"Channel crawl: queue selection completed. {len(url_list)} candidate videos")
        if url_list:
            preview_n = min(10, len(url_list))
            logger.info("Channel crawl: URL queue preview (first %d)", preview_n)
            for i in range(preview_n):
                logger.info("  [%d] %s", i + 1, url_list[i])
    else:
        try:
            input_df, output_df = load_dataframes(data_root)
        except Exception:
            _mark_inventory_incomplete("manual_input_read_failed")
            _finish_manifest_inventory(
                completed=False,
                counts=inventory_counts,
                discovery_report=inventory_discovery,
            )
            raise
        url_list = []

    # Manual input_df URLs are canonicalized and merged by video ID in both run modes.
    # Channel candidates win so their discovered metadata and policies are retained.
    manual_ledger_path = os.path.join(data_root, "manual_input_status.csv")
    try:
        manual_ledger = manual_video_input.read_ledger(manual_ledger_path, require_schema=True)
    except Exception:
        _mark_inventory_incomplete("manual_ledger_read_failed")
        _finish_manifest_inventory(
            completed=False,
            counts=inventory_counts,
            discovery_report=inventory_discovery,
        )
        raise
    unknown_ledger_statuses = {
        str(status or "").strip().casefold()
        for status in manual_ledger.status
        if str(status or "").strip().casefold() not in
        {value.casefold() for value in manual_video_input.LEDGER_STATUSES}
    }
    if unknown_ledger_statuses:
        logger.warning("Manual ledger contains unknown statuses: %s", sorted(unknown_ledger_statuses))
        _mark_inventory_incomplete("manual_ledger_unknown_status")

    def _writeback_manual_sheet() -> None:
        current = None
        try:
            current = manual_video_input.read_ledger(manual_ledger_path)
            pending = current[(current.status == "success") &
                              (current.drive_verified.astype(str) == "verified") &
                              (current.sheet_synced.astype(str).str.lower() != "true") &
                              (current.needs_manual_check.astype(str).str.lower() != "true")]
            if pending.empty:
                return
            service = manual_video_input.build_sheets_service()
            current = manual_video_input.writeback_success_rows(
                current, service,
                spreadsheet_id=os.getenv("P03_GOOGLE_SHEET_ID", manual_video_input.SHEET_ID),
                tab=os.getenv("P03_GOOGLE_SHEET_TAB", manual_video_input.SHEET_TAB),
            )
        except Exception as sheet_exc:
            logger.warning("Manual Google Sheet writeback skipped; ledger remains pending: %s", sheet_exc)
        finally:
            if current is not None:
                try:
                    manual_video_input.save_ledger(current, manual_ledger_path)
                except Exception as save_exc:
                    logger.error("Manual Google Sheet ledger persistence failed: %s", save_exc)
    # A manual final Markdown retained in staging has already completed generation.
    # Retry only its Drive publish before putting that ID back on the LLM queue.
    try:
        manual_ledger = manual_video_input.retry_pending_drive(
            manual_ledger, base_path=base_path, work_path=config.get("WORK_PATH"),
            md_root=config["OUTPUT_MD_PATH"])
        manual_video_input.save_ledger(manual_ledger, manual_ledger_path)
    except Exception as retry_setup_exc:
        logger.warning("Manual pending Drive retry unavailable: %s", retry_setup_exc)
        _mark_inventory_incomplete("manual_pending_drive_state_unavailable")
    input_path = os.path.join(data_root, "input_df.csv")
    manual_rows = []
    manual_df = pd.DataFrame(columns=["url", "date"])
    if os.path.exists(input_path):
        try:
            manual_df = read_input_df(
                input_path,
                read_csv=lambda path, **kwargs: _read_csv_with_retry(path, **kwargs),
            )
            _validate_inventory_state_columns(manual_df, {"url", "date"}, "input_df", input_path)
        except Exception as exc:
            logger.warning("Could not load manual input URLs: %s", exc)
            _mark_inventory_incomplete("manual_input_read_failed")
    cutoff = (os.getenv("P03_MANUAL_SINCE") or "").strip()
    if not cutoff or not import_manual_urls_from_sheet._valid_date(cutoff):
        logger.warning("P03_MANUAL_SINCE is unset or invalid; manual queue admits only sheet-imported rows marked %s", manual_video_input.IMPORTER_MARKER_COLUMN)
    try:
        manual_max = int(os.getenv("P03_MANUAL_MAX", "5"))
        if manual_max < 0:
            raise ValueError
    except ValueError:
        logger.warning("Invalid P03_MANUAL_MAX; using default 5")
        manual_max = 5
    inventory_cutoff = {**(inventory_cutoff or {}), "manual_max": manual_max}
    inventory_discovery["cutoff"] = inventory_cutoff
    manual_ledger = manual_video_input.skip_historical_processing(
        manual_ledger, manual_df, cutoff)
    terminal_manual_ids = manual_video_input.terminal_manual_ids(
        manual_ledger, int(config.get("MANUAL_MAX_RETRIES", config.get("CRAWL_QUEUE_MAX_RETRIES", 3)) or 3))
    skipped_manual = manual_video_input.SkippedRows("input_df")
    manual_rows, processed_video_ids = select_batch_manual_rows(
        data_root, manual_df, cutoff, manual_max, output_df, manual_ledger,
        exclude_ids=terminal_manual_ids, return_processed=True, skipped=skipped_manual)
    skipped_manual.log_summary()
    run_record.manual_rows("input_df", skipped_manual.counts)
    run_record.left_over("manual_run_cap", skipped_manual.counts.get("over_run_cap", 0))
    if processed_video_ids is None:
        # The admission scope is unknown. Preserve the failure in inventory
        # coverage instead of turning an unreadable source set into an empty set.
        _mark_inventory_incomplete("manual_processed_state_read_failed")
        processed_video_ids = set()
    historical_records = [
        (str(row.get("video_id", "")), "skipped_historical", "skipped_historical", str(row.get("model", "")),
         str(row.get("first_seen_at", "")))
        for _, row in manual_ledger.iterrows()
        if str(row.get("status", "")) == "skipped_historical"
    ]
    if historical_records:
        try:
            processed_video_registry.merge_records(
                os.path.join(data_root, processed_video_registry.REGISTRY_NAME), historical_records)
        except Exception as registry_exc:
            logger.warning(
                "Historical manual registry persistence failed; manual admission is disabled for this run: %s",
                registry_exc,
            )
            manual_rows = []
            _mark_inventory_incomplete("manual_historical_state_persist_failed")
    max_manual_retries = int(config.get("MANUAL_MAX_RETRIES", config.get("CRAWL_QUEUE_MAX_RETRIES", 3)) or 3)
    manual_duration_map = {}
    manual_video_channel_ids = {}
    manual_channel_auto_sub_only = {}
    try:
        registered_channels = channel_crawl.load_channel_df(data_root)
        manual_channel_auto_sub_only = {
            str(row.get("channel_id", "")).strip(): str(row.get("auto_sub_only", "")).strip().casefold() in {"1", "true", "yes", "y"}
            for row in registered_channels if str(row.get("channel_id", "")).strip()
        }
        manual_ids = [manual_video_input.normalize_youtube_url(u)["video_id"] for u in manual_rows
                      if manual_video_input.normalize_youtube_url(u)["kind"] == "video"]
        api_key = str(config.get("YOUTUBE_API_KEY") or "").strip()
        if api_key and manual_ids:
            details = channel_crawl._api_request(api_key, "videos", {
                "part": "contentDetails,snippet", "id": ",".join(sorted(set(manual_ids))), "maxResults": "50"}) or {}
            for video in details.get("items", []):
                vid = str(video.get("id", ""))
                detail = video.get("contentDetails") or {}
                snippet = video.get("snippet") or {}
                if detail.get("duration"):
                    manual_duration_map[vid] = str(detail["duration"])
                if snippet.get("channelId"):
                    manual_video_channel_ids[vid] = str(snippet["channelId"])
    except Exception as policy_exc:
        logger.warning("Manual video policy metadata unavailable; applying available metadata only: %s", policy_exc)
        _mark_inventory_incomplete("manual_policy_metadata_read_failed")
    shorts_threshold = int(float(config.get("FILTERING_SHORTS_MINUTES", 3) or 0) * 60)
    manual_urls, manual_ledger = manual_video_input.prepare_manual_queue(
        manual_rows, url_list, output_df, manual_ledger, max_manual_retries,
        duration_map=manual_duration_map, shorts_threshold_seconds=shorts_threshold,
        channel_auto_sub_only=manual_channel_auto_sub_only,
        video_channel_ids=manual_video_channel_ids,
        processed_video_ids=processed_video_ids)
    url_list = manual_video_input.exclude_skipped_historical_urls(url_list, manual_ledger)
    manual_auto_subs_only_ids = {
        vid for vid, channel_id in manual_video_channel_ids.items()
        if manual_channel_auto_sub_only.get(str(channel_id).strip(), False)
    }
    # Persist the ledger before processing so failed writes cannot start duplicate work.
    manual_video_input.save_ledger(manual_ledger, manual_ledger_path)
    if manual_urls:
        channel_video_ids = {manual_video_input.normalize_youtube_url(u)["video_id"]
                             for u in url_list if manual_video_input.normalize_youtube_url(u)["kind"] == "video"}
        url_list.extend(url for vid, url, _ in manual_urls if vid not in channel_video_ids)
        direct_input_set = {url for _, url, _ in manual_urls}
        url_from_input_set = set(direct_input_set)
        logger.info("Added %d canonical manual video URL(s) by video ID", len(manual_urls))

    # New channel videos, then manual requests, then retries.
    url_list = [u for u in url_list if u not in retry_urls] + [u for u in url_list if u in retry_urls]

    # Declare the whole discovered/manual pending scope before VIDEO_ID_FILTER or
    # MAX_VIDEOS can defer some work. Deferred items stay unresolved at finalization.
    declared_batch_ids = set()
    for row_index, url in enumerate(url_list):
        try:
            video_id = str(stt.extract_youtube_id(url) or "").strip()
        except (ValueError, TypeError):
            video_id = ""
        if video_id:
            inventory_scope_video_ids.add(video_id)
        duplicate = bool(video_id and video_id in declared_batch_ids)
        if video_id:
            declared_batch_ids.add(video_id)
        inventory_coverage_ledger.declare(
            "batch_url", video_id, row_index=row_index,
            anomaly=("duplicate_batch_video_id" if duplicate else ""),
            anomaly_is_extra_unresolved=duplicate,
        )
    inventory_scope_video_ids.update(str(vid).strip() for vid, _, _ in manual_urls if str(vid).strip())
    
    wanted_video_id = config.get("VIDEO_ID_FILTER")
    inventory_cutoff = {**(inventory_cutoff or {}), "video_id_filter": wanted_video_id or None}
    inventory_discovery["cutoff"] = inventory_cutoff
    if wanted_video_id:
        url_list = [u for u in url_list if stt.extract_youtube_id(u) == wanted_video_id]
        if not url_list:
            raise VideoNotQueuedError(f"Requested --video-id {wanted_video_id} is not queued")
    run_record.admit(url_list, retry_urls)
    retry_schedule = inventory_discovery.get("retry_schedule") or {}
    run_record.waiting(retry_schedule.get("waiting", 0))
    if not wanted_video_id:
        run_record.left_over("retry_run_cap", max(0, retry_schedule.get("due", 0) - len(retry_urls)))
    run_record.skipped(channel_crawl.SHORTS_STATUS, shorts_recorded_count)
    max_videos = config.get("MAX_VIDEOS")
    if max_videos is not None:
        run_record.left_over_urls(url_list[int(max_videos):], "max_videos")
        url_list = url_list[:int(max_videos)]
    run_record.stage("videos" if url_list else "finish")
    if not url_list:
        logger.info("No videos to process. All videos have been processed.")
        _writeback_manual_sheet()
        _finish_manifest_inventory(
            completed=True,
            counts=inventory_counts,
            discovery_report=inventory_discovery,
        )
        return

    _run_batch_cleanup(config, dry_run_legacy=True)
    
    logger.info(f"Total videos to process: {len(url_list)}")
    
    # Process videos with progress bar
    counter = 0
    failed_urls = []
    consecutive_failures = 0
    last_success_time = time.time()
    
    min_wait = config['MIN_WAIT_BETWEEN_VIDEOS']
    max_wait = config['MAX_WAIT_BETWEEN_VIDEOS']
    extended_interval = config['EXTENDED_WAIT_INTERVAL']
    extended_duration = config['EXTENDED_WAIT_DURATION']
    max_consecutive_failures = config['MAX_CONSECUTIVE_FAILURES']
    failure_multiplier = config['FAILURE_WAIT_MULTIPLIER']
    queue_url_to_video_id = {}
    url_to_default_audio_lang = {}
    url_to_auto_subs_only = {}
    url_to_usage_channel = {}
    url_to_channel_id = {}
    url_to_obsidian_mirror = {}
    caption_recheck_urls = {m["url"] for m in meta_for_channel_crawl if m.get("caption_recheck")}
    if config.get('CHANNEL_CRAWL') and meta_for_channel_crawl:
        url_to_obsidian_mirror = {
            str(m.get("url", "")): bool(m.get("obsidian_mirror", False))
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip()
        }
        queue_url_to_video_id = {
            str(m.get("url", "")): str(m.get("video_id", ""))
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip()
        }
        url_to_default_audio_lang = {
            str(m.get("url", "")): str(m.get("default_audio_lang", "")).strip()
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip() and str(m.get("default_audio_lang", "")).strip()
        }
        url_to_auto_subs_only = {
            str(m.get("url", "")): bool(m.get("auto_subs_only", False))
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip() and m.get("auto_subs_only")
        }
        url_to_usage_channel = {
            str(m.get("url", "")): str(m.get("usage_channel", "")).strip()
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip()
        }
        url_to_channel_id = {
            str(m.get("url", "")): str(m.get("channel_id", "")).strip()
            for m in meta_for_channel_crawl
            if str(m.get("url", "")).strip()
        }
    
    # When stdout is not a real TTY (launchd/cron redirect, or e.g. python main.py >> log),
    # tqdm may call flush() on that stream and raise OSError [Errno 11] on some macOS setups.
    # In scheduled/non-interactive runs, disable tqdm rendering entirely and never write to stdout.
    scheduled = bool(os.environ.get("LAUNCHD_SCHEDULED") or os.environ.get("CRON_SCHEDULED") or os.environ.get("SYSTEMD_SCHEDULED"))
    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    disable_tqdm = scheduled or (not is_tty)
    tqdm_file = None
    if disable_tqdm:
        try:
            tqdm_file = open(os.devnull, "w")
        except OSError:
            tqdm_file = None
    tqdm_kw = {}
    if tqdm_file is not None:
        tqdm_kw["file"] = tqdm_file
    if disable_tqdm:
        tqdm_kw["disable"] = True

    set_pipeline_context(run_id=run_id, worker_id="w0")
    work_path_for_claim = config.get('WORK_PATH') or base_path
    claim_mgr = ClaimManager(work_path_for_claim)
    recovered = claim_mgr.recover_all_stale()
    if recovered:
        logger.info("Recovered %d stale claim(s): %s", len(recovered), recovered[:5])

    download_limiter = DownloadAdmissionLimiter(min_wait, max_wait)
    provider_cooldown = ProviderCooldown(base_wait=min_wait)

    def _append_catalog(wp: str, dr: str, entry: dict) -> None:
        from scripts.note_catalog_utils import append_catalog_entry
        append_catalog_entry(wp, dr, entry)

    state_writer = SharedStateWriter(
        data_root=data_root,
        output_df=output_df,
        output_df_path=output_df_path,
        save_output_df=_save_output_df_with_retry,
        crawl_queue_df=crawl_queue_df,
        save_crawl_queue=channel_crawl.save_crawl_queue_df,
        channel_crawl_enabled=bool(config.get('CHANNEL_CRAWL')),
        queue_url_to_video_id=queue_url_to_video_id,
        append_metadata_jsonl=stt.append_video_metadata_jsonl,
        append_catalog=_append_catalog,
        append_prompt_log=stt.prompt_log,
        prompt_log_path=prompt_log_path,
    )

    video_workers = 1 if os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower() == "api" else int(config.get('VIDEO_WORKERS', 2))
    logger.info("Video workers: %d (device concurrency=%s)", video_workers, config.get('DEVICE_COMPUTE_CONCURRENCY', 1))

    worker_openai_clients: List[OpenAI] = [openai_client]
    worker_preprocessors: List[TranscriptPreprocessor] = [
        create_transcript_preprocessor(config.get("PREPROCESS_BACKEND", "cloud_api"), openai_client)
    ]
    if video_workers > 1:
        worker_openai_clients = [
            OpenAI(api_key=config['OPENAI_API_KEY']) for _ in range(video_workers)
        ]
        worker_preprocessors = [
            create_transcript_preprocessor(config.get("PREPROCESS_BACKEND", "cloud_api"), worker_openai_clients[i])
            for i in range(video_workers)
        ]

    def _video_config_for_url(v_url: str) -> dict:
        video_config = _copy_video_config(config)
        video_config["caption_recheck"] = v_url in caption_recheck_urls
        # Channel-crawl videos mirror only when channel_df marks the channel `recording`
        # (unknown channel => off). Direct input_df.csv URLs are specific videos the owner
        # asked for, so they always mirror to Obsidian (Drive is written for every video).
        # Decided by input source, never by channel lookup.
        return _apply_channel_video_metadata(
            video_config, v_url, direct_input_set, url_to_obsidian_mirror,
            url_to_default_audio_lang, url_to_auto_subs_only,
            url_to_usage_channel, url_to_channel_id,
            {vid for vid, _, _ in manual_urls}, manual_auto_subs_only_ids,
        )

    def _claim_vid_for_url(v_url: str) -> str:
        claim_vid = queue_url_to_video_id.get(v_url, "")
        if not claim_vid:
            try:
                claim_vid = stt.extract_youtube_id(v_url) or ""
            except (ValueError, TypeError):
                claim_vid = ""
        return claim_vid

    api_storage_failure = False
    def _record_inventory_result(result: VideoProcessResult) -> None:
        status = str(result.status or "").strip()
        video_id = str(result.video_id or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            inventory_scope_video_ids.add(video_id)
            inventory_outcomes[video_id] = status
            classification = channel_crawl._coverage_classification_for_status(
                status, already_processed=(status.casefold() == "already_existed"),
            )
            inventory_coverage_ledger.classify_video_id(
                video_id, classification, reason="processing_result_persisted", status=status,
            )
        else:
            inventory_counts["unresolved"] += 1

    def _remaining_run_budget():
        return max(0.0, run_budget_seconds - (time.monotonic() - run_started_monotonic))

    def _pause_between_videos(seconds):
        remaining = _remaining_run_budget()
        if remaining > 0 and seconds > 0:
            time.sleep(min(seconds, remaining))

    def _finalize_result(result: VideoProcessResult, v_url: str, claim_vid: str, i: int, pbar) -> None:
        nonlocal output_df, crawl_queue_df, consecutive_failures, counter, last_success_time, api_storage_failure
        if result.video_id in {vid for vid, _, _ in manual_urls} and result.status == "success" and not result.metadata_updates.get("drive_verified"):
            result.status = "file_error"
            result.retryable = True
            result.error_message = "pending_drive: final Markdown is staged but Drive verification is pending"
        state_writer.apply(result)
        output_df = state_writer.get_output_df()
        crawl_queue_df = state_writer.get_crawl_queue_df()
        _record_inventory_result(result)
        run_record.handled(v_url, result.video_id, result.status)
        if result.video_id in {vid for vid, _, _ in manual_urls}:
            ledger_status = ""
            ledger_drive_state = ""
            ledger_model = str(result.metadata_updates.get("model", ""))
            try:
                md_path = result.output_md_path or ""
                md_exists = md_path.startswith("drive-api:") or os.path.isfile(md_path)
                status, reason, md_path, drive_state = manual_video_input.ledger_outcome(
                    result.status, result.error_message or "", md_path,
                    md_exists=md_exists,
                    drive_disabled=os.getenv("P03_DRIVE_SYNC_ENABLED", "1").strip() == "0",
                    drive_verified=bool(result.metadata_updates.get("drive_verified")))
                ledger_status, ledger_drive_state = status, drive_state
                manual_ledger = manual_video_input.read_ledger(manual_ledger_path)
                manual_ledger = manual_video_input.upsert_ledger(
                    manual_ledger, video_id=result.video_id,
                    canonical_url=next((u for vid, u, _ in manual_urls if vid == result.video_id), v_url),
                    source_url=next((src for vid, _, src in manual_urls if vid == result.video_id), v_url),
                    status=status, reason=reason, md_path=md_path, drive_verified=drive_state,
                    model=str(result.metadata_updates.get("model", "")),
                    md_sha256=(hashlib.sha256(Path(md_path).read_text(encoding="utf-8-sig").encode("utf-8")).hexdigest()
                               if md_path and os.path.isfile(md_path) else ""))
                manual_video_input.save_ledger(manual_ledger, manual_ledger_path)
            except Exception as ledger_exc:
                # Keep the result visible even if manual-specific persistence fails.
                logger.error("Manual input ledger write failed for %s: %s", result.video_id, ledger_exc)
            if ledger_status == "success" and ledger_drive_state == "verified":
                try:
                    processed_video_registry.record_success(
                        data_root, result.video_id, source="manual_success", status=ledger_status,
                        model=ledger_model)
                except Exception as registry_exc:
                    logger.error("Processed video registry write failed for %s: %s", result.video_id, registry_exc)
        elif result.status == "success" and result.video_id and result.video_id != "unknown":
            try:
                processed_video_registry.record_success(
                    data_root, result.video_id, source="channel_success", status="success",
                    model=str(result.metadata_updates.get("model", "")))
            except Exception as registry_exc:
                logger.error("Processed video registry write failed for %s: %s", result.video_id, registry_exc)
        if claim_vid:
            claim_mgr.release(claim_vid)
        elif result.video_id and result.video_id != "unknown":
            claim_mgr.release(result.video_id)
        status = result.status
        error_msg = result.error_message
        if "DriveUploadError" in (error_msg or ""):
            api_storage_failure = True
        if status in ["error", "download_failed", "mlx_error", "captions_error", "SOURCE_UNAVAILABLE", "source_unavailable", "api_error", "file_error"]:
            failed_urls.append((v_url, error_msg))
            consecutive_failures += 1
            download_limiter.record_failure(
                extended_duration=extended_duration * failure_multiplier,
                max_consecutive=max_consecutive_failures,
            )
        else:
            consecutive_failures = 0
            download_limiter.record_success()
            last_success_time = time.time()
        pbar.update(1)
        pbar.set_postfix({
            'Status': status,
            'Remaining': len(url_list) - i - 1,
            'Failures': consecutive_failures,
        })
        if video_workers <= 1:
            if status in ("success", "oversized_file"):
                sleep_time = random.uniform(min_wait, max_wait)
                if consecutive_failures > 0:
                    sleep_time *= failure_multiplier
                _pause_between_videos(sleep_time)
                if counter % extended_interval == 0:
                    _pause_between_videos(extended_duration)
            elif status in ("already_existed", "live_scheduled", "video_unavailable", "skipped_auto_subs_only"):
                _pause_between_videos(random.uniform(min_wait, max_wait))
            elif failure_needs_long_cooldown(status, error_msg):
                _pause_between_videos(random.uniform(min_wait * failure_multiplier, max_wait * failure_multiplier))
            else:
                _pause_between_videos(random.uniform(min_wait, max_wait))

    def _worker_run(worker_idx: int, v_url: str, video_config: dict, claim_vid: str) -> VideoProcessResult:
        wid = f"w{worker_idx}"
        set_pipeline_context(run_id=run_id, worker_id=wid)
        try:
            return process_single_video(
                v_url=v_url,
                config=video_config,
                openai_client=worker_openai_clients[worker_idx],
                main_llm=main_llm,
                output_df=state_writer.get_output_df(),
                base_path=base_path,
                audio_path=audio_path,
                output_full_path=output_full_path,
                output_smm_path=output_smm_path,
                output_md_path=output_md_path,
                prompt_log_path=prompt_log_path,
                hf_path=hf_path,
                run_id=run_id,
                worker_id=wid,
                download_limiter=download_limiter,
                provider_cooldown=provider_cooldown,
                preprocessor=worker_preprocessors[worker_idx],
            )
        finally:
            clear_video_context()

    worker_rr = 0
    picked_videos = 0
    budget_stopped = False

    def _stop_for_run_budget(remaining, *, cooldown=0.0):
        nonlocal budget_stopped
        if not budget_stopped and cooldown >= _remaining_run_budget():
            budget_stopped = True
            inventory_incomplete_reasons.add("run_budget_reached")
            run_record.stopped("run_budget")
            logger.info("budget reached: processed %d, remaining %d", picked_videos, remaining)
        return budget_stopped

    retry_reserve_seconds = float(config.get("RETRY_BUDGET_RESERVE_MIN", 30)) * 60

    def _retries_deferred(position: int) -> bool:
        """Retries come last: leave them for the next run when time is short or YouTube keeps refusing."""
        if position >= len(url_list) or url_list[position] not in retry_urls:
            return False
        reason = ("consecutive_failures" if consecutive_failures >= max_consecutive_failures
                  else "retry_time_reserve" if _remaining_run_budget() < retry_reserve_seconds else "")
        if reason:
            logger.info("Retries deferred to a later run (%s): remaining %d", reason, len(url_list) - position)
            run_record.stopped(reason)
        return bool(reason)

    with tqdm(total=len(url_list), desc="Processing videos", unit="video", **tqdm_kw) as pbar:
        if video_workers <= 1:
            next_pos = 0
            while next_pos < len(url_list):
                if _retries_deferred(next_pos):
                    break
                if consecutive_failures >= max_consecutive_failures:
                    download_limiter.set_extended_block(extended_duration * failure_multiplier)
                    consecutive_failures = 0
                if _stop_for_run_budget(len(url_list) - next_pos,
                                        cooldown=download_limiter.remaining_extended_block()):
                    break
                i, v_url = next_pos, url_list[next_pos]
                next_pos += 1
                picked_videos += 1
                counter += 1
                pbar.set_description(f"Processing: {v_url[:50]}...")
                video_config = _video_config_for_url(v_url)
                claim_vid = _claim_vid_for_url(v_url)
                if claim_vid and not claim_mgr.try_claim(
                    claim_vid, run_id, "w0",
                    source_queue="crawl" if config.get('CHANNEL_CRAWL') else "input",
                ):
                    logger.info("Skipping URL (active claim): %s vid=%s", v_url, claim_vid)
                    run_record.left_over_urls([v_url], "claim_held")
                    pbar.update(1)
                    continue
                result = _worker_run(0, v_url, video_config, claim_vid)
                _finalize_result(result, v_url, claim_vid, i, pbar)
                if api_storage_failure:
                    logger.error("Pausing batch after persistent Drive API failure; local staged result was retained")
                    run_record.stopped("drive_storage_failure")
                    break
        else:
            from concurrent.futures import wait, FIRST_COMPLETED
            with ThreadPoolExecutor(max_workers=video_workers) as executor:
                url_iter2 = iter(enumerate(url_list))
                in_flight = {}
                submitted = 0
                completed = 0
                retries_deferred = False
                while completed < len(url_list):
                    retries_deferred = retries_deferred or _retries_deferred(picked_videos)
                    if consecutive_failures >= max_consecutive_failures:
                        download_limiter.set_extended_block(extended_duration * failure_multiplier)
                        consecutive_failures = 0
                    while (submitted < len(url_list) and len(in_flight) < video_workers
                           and not api_storage_failure and not budget_stopped and not retries_deferred):
                        if _stop_for_run_budget(len(url_list) - picked_videos):
                            break
                        try:
                            i, v_url = next(url_iter2)
                        except StopIteration:
                            break
                        picked_videos += 1
                        counter += 1
                        video_config = _video_config_for_url(v_url)
                        claim_vid = _claim_vid_for_url(v_url)
                        widx = worker_rr % video_workers
                        worker_rr += 1
                        if claim_vid and not claim_mgr.try_claim(
                            claim_vid, run_id, f"w{widx}",
                            source_queue="crawl" if config.get('CHANNEL_CRAWL') else "input",
                        ):
                            logger.info("Skipping URL (active claim): %s vid=%s", v_url, claim_vid)
                            run_record.left_over_urls([v_url], "claim_held")
                            pbar.update(1)
                            completed += 1
                            continue
                        fut = executor.submit(_worker_run, widx, v_url, video_config, claim_vid)
                        in_flight[fut] = (i, v_url, claim_vid)
                        submitted += 1
                    if not in_flight:
                        break
                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done:
                        i, v_url, claim_vid = in_flight.pop(fut)
                        result = fut.result()
                        pbar.set_description(f"Processing: {v_url[:50]}...")
                        _finalize_result(result, v_url, claim_vid, i, pbar)
                        completed += 1
    if tqdm_file is not None:
        tqdm_file.close()
    if api_storage_failure:
        run_record.stopped("drive_storage_failure")
    run_record.stage("after_videos")
    
    # Summary with detailed statistics
    logger.info("=" * 60)
    logger.info("Processing completed!")
    logger.info("=" * 60)
    
    # Calculate statistics
    recent_df = output_df.tail(len(url_list)) if len(output_df) >= len(url_list) else output_df
    status_counts = recent_df['status'].value_counts().to_dict()
    
    total_processed = len(url_list)
    successful = status_counts.get('success', 0)
    already_existed = status_counts.get('already_existed', 0)
    oversized_file = status_counts.get('oversized_file', 0)
    passed_shorts = status_counts.get(channel_crawl.SHORTS_STATUS, 0)
    live_scheduled = status_counts.get('live_scheduled', 0)
    video_unavailable = status_counts.get('video_unavailable', 0)
    skipped_auto_subs_only = status_counts.get(channel_crawl.SKIPPED_AUTO_SUBS_ONLY_STATUS, 0)
    download_failed = status_counts.get('download_failed', 0)
    mlx_error = status_counts.get('mlx_error', 0)
    api_error = status_counts.get('api_error', 0)
    file_error = status_counts.get('file_error', 0)
    other_errors = total_processed - successful - already_existed - oversized_file - passed_shorts - live_scheduled - video_unavailable - skipped_auto_subs_only - download_failed - mlx_error - api_error - file_error
    
    logger.info(f"📊 Processing Statistics:")
    logger.info(f"  Total videos processed: {total_processed}")
    logger.info(f"  ✓ Successful: {successful} ({successful/total_processed*100:.1f}%)")
    logger.info(f"  ⊘ Already existed: {already_existed}")
    logger.info(f"  ⊘ Skipped (oversized file): {oversized_file}")
    logger.info(f"  ⊘ Skipped (shorts): {passed_shorts}")
    logger.info(f"  ⊘ Skipped (live/scheduled live): {live_scheduled}")
    logger.info(f"  ⊘ Skipped (video unavailable/private): {video_unavailable}")
    logger.info(f"  ⊘ Skipped (auto_subs_only, no subs): {skipped_auto_subs_only}")
    logger.info(f"  ✗ Download failed: {download_failed}")
    logger.info(f"  ✗ Transcription error: {mlx_error}")
    logger.info(f"  ✗ API error: {api_error}")
    logger.info(f"  ✗ File error: {file_error}")
    if other_errors > 0:
        logger.info(f"  ✗ Other errors: {other_errors}")
    if shorts_recorded_count > 0:
        logger.info(f"  Queue discovery-time shorts recorded: {shorts_recorded_count}")
    
    logger.info(f"")
    logger.info(f"Success rate: {successful/(total_processed-already_existed)*100:.1f}%" if (total_processed-already_existed) > 0 else "N/A")

    if config.get('CHANNEL_CRAWL'):
        try:
            channel_crawl.update_channel_last_processed_from_queue(
                data_root, crawl_queue_df,
                exclude_channel_ids=inventory_discovery.get("cursor_blocked_channels", []),
            )
            logger.info("Updated channel_df.csv last_processed_published_at from crawl queue(done).")
        except Exception as e:
            logger.warning(f"Failed to update channel_df: {e}")

    if successful > 0:
        # SUE-2706: local digest retired (owner decision 12-03); consumer reads Drive sources.
        try:
            from scripts.drive_yt_summary.publish import flush_staging
            from scripts.drive_yt_summary.sync import run_sync_safe

            before_flush_ledger = manual_video_input.read_ledger(manual_ledger_path)
            expected_staged_contents = {}
            manual_staging_hashes = {}
            for _, item in before_flush_ledger.iterrows():
                staged_path = str(item.md_path or "")
                expected_hash = str(item.get("md_sha256", "") or "")
                if staged_path:
                    manual_staging_hashes[staged_path] = expected_hash
            pending_staged = before_flush_ledger[(before_flush_ledger.status == "retryable_failed") &
                before_flush_ledger.reason.astype(str).str.startswith("pending_drive:")]
            quarantine_staged = before_flush_ledger[before_flush_ledger.status == "pending_quarantine"]
            for _, pending_item in pending_staged.iterrows():
                staged_path = str(pending_item.md_path or "")
                try:
                    staged_content = Path(staged_path).read_text(encoding="utf-8-sig")
                    staged_hash = hashlib.sha256(staged_content.encode("utf-8")).hexdigest()
                    if staged_hash == str(pending_item.get("md_sha256", "") or ""):
                        expected_staged_contents[os.path.basename(staged_path)] = staged_content
                except (OSError, UnicodeError):
                    pass
            retried = flush_staging(
                md_root=config["OUTPUT_MD_PATH"],
                base_path=base_path,
                work_path=(config.get("WORK_PATH") or "").strip(),
                retain_staging_paths={str(item.md_path) for _, item in pending_staged.iterrows()},
                manual_expected_hashes=manual_staging_hashes,
                blocked_staging_paths={str(item.md_path) for _, item in quarantine_staged.iterrows()},
            )
            if retried:
                before_flush_ledger = manual_video_input.reconcile_staging_flush(
                    before_flush_ledger, retried, expected_staged_contents)
                manual_video_input.save_ledger(before_flush_ledger, manual_ledger_path)
                logger.info(
                    "Drive staging retry: %s/%s published",
                    sum(1 for r in retried if r.drive_ok),
                    len(retried),
                )
            from scripts.drive_yt_summary.api_sync import run_post_batch_drive_sync

            def _new_drive_api_sink():
                from drive_api_sink import DriveApiSink
                return DriveApiSink()

            run_post_batch_drive_sync(
                os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower(),
                config.get("_JEV_DRIVE_UPLOADS", []),
                lambda: config.get("DRIVE_API_SINK") or _new_drive_api_sink(),
                run_sync_safe,
                logger,
            )
        except Exception as ds:
            logger.warning("Drive YT_summary sync failed (non-fatal): %s", ds)

        # SUE-1799: classify this run's Drive API uploads and retry prior errors.
        try:
            if os.getenv("P03_DRIVE_BACKEND", "api" if sys.platform.startswith("linux") else "desktop").strip().lower() == "api":
                from scripts.jev_classify.drive import classify_batch
                classify_batch(config.get("_JEV_DRIVE_UPLOADS", []))
            else:
                from scripts.jev_classify.classify import classify_enabled, retry_errors
                if classify_enabled():
                    from scripts.drive_yt_summary.config import discover_yt_summary_root
                    yt_root = discover_yt_summary_root()
                    if yt_root is not None:
                        retry = retry_errors(yt_root / "classification-index.json", yt_root / "source")
                        if retry.outcomes:
                            logger.info("JEV classify retry: %s", retry.as_dict())
        except Exception as ce:
            logger.warning("JEV classify retry failed (non-fatal): %s", type(ce).__name__)

    _writeback_manual_sheet()
    _run_batch_cleanup(config, dry_run_legacy=False)
    
    if failed_urls:
        logger.warning("")
        logger.warning("=" * 60)
        logger.warning("Failed URLs Summary:")
        logger.warning("=" * 60)
        
        # Group errors by type
        error_groups = {}
        for url, error in failed_urls:
            error_type = error.split(':')[0] if ':' in error else "Unknown"
            if error_type not in error_groups:
                error_groups[error_type] = []
            error_groups[error_type].append((url, error))
        
        for error_type, errors in error_groups.items():
            logger.warning(f"\n{error_type} ({len(errors)} occurrences):")
            for url, error in errors[:5]:  # Show first 5 of each type
                logger.warning(f"  - {url}")
                logger.warning(f"    Error: {error}")
            if len(errors) > 5:
                logger.warning(f"  ... and {len(errors) - 5} more")
        
        # Save failed URLs to file
        failed_urls_file = os.path.join(data_root, 'failed_urls.txt')
        try:
            with open(failed_urls_file, 'w', encoding='utf-8') as f:
                f.write(f"Failed URLs - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("=" * 60 + "\n\n")
                for url, error in failed_urls:
                    f.write(f"URL: {url}\n")
                    f.write(f"Error: {error}\n")
                    f.write("-" * 60 + "\n")
            logger.info(f"\nFailed URLs saved to: {failed_urls_file}")
        except Exception as e:
            logger.warning(f"Failed to save failed URLs file: {str(e)}")

    _finish_manifest_inventory(
        completed=True,
        counts=inventory_counts,
        discovery_report=inventory_discovery,
    )

def main(argv=None):
    """Main entry point."""
    parser = argparse.ArgumentParser(description="P03 YouTube captions batch")
    parser.add_argument("--max-videos", type=int, default=None, help="Process at most N videos")
    parser.add_argument("--video-id", default=None, help="Process only the specified YouTube video ID")
    args = parser.parse_args(argv)
    if args.max_videos is not None and args.max_videos < 1:
        parser.error("--max-videos must be positive")
    if args.video_id and not re.fullmatch(r"[A-Za-z0-9_-]{11}", args.video_id):
        parser.error("--video-id must be an 11-character YouTube ID")
    start_time = time.time()
    lock_handle = None
    run_record = RunRecord(os.getenv("DATA_ROOT"))
    
    try:
        config = load_config()
        apply_work_path_scratch_env()
        if __name__ == "__main__":
            attach_pipeline_context_filter(setup_logging())
        logger.info("=" * 60)
        logger.info(f"Speech-to-Text v{APP_VERSION} - Starting Application")
        logger.info(f"Start time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 60)
        
        config["MAX_VIDEOS"] = args.max_videos
        config["VIDEO_ID_FILTER"] = args.video_id
        logger.info("Configuration loaded successfully")

        run_source = "scheduled" if (os.environ.get("LAUNCHD_SCHEDULED") or os.environ.get("CRON_SCHEDULED") or os.environ.get("SYSTEMD_SCHEDULED")) else "manual"
        acquired, lock_handle, lock_message = run_lock.acquire_run_lock(
            config.get("BASE_PATH", "."),
            run_source,
            bool(config.get("CHANNEL_CRAWL")),
        )
        run_record = config["_RUN_RECORD"] = RunRecord(config.get("DATA_ROOT"))
        if not acquired:
            logger.error(lock_message)
            run_record.skip("another batch holds the run lock")
            return
        run_record.start()
        logger.info("Run lock acquired (source=%s, channel_crawl=%s)", run_source, bool(config.get("CHANNEL_CRAWL")))
        
        scheduled_env = bool(os.environ.get("LAUNCHD_SCHEDULED") or os.environ.get("CRON_SCHEDULED") or os.environ.get("SYSTEMD_SCHEDULED"))

        # 스케줄로 실행된 경우: CHANNEL_CRAWL=false면 실행하지 않고 종료 (input_df 모드는 수동 실행만)
        if scheduled_env and not config.get("CHANNEL_CRAWL"):
            logger.info("CHANNEL_CRAWL=false and launched by schedule; skipping run. Use manual run for input_df mode.")
            run_record.skip("CHANNEL_CRAWL is off for scheduled runs")
            return
        
        # 수동 실행인데 launchd가 로드돼 있으면 경고 후 종료 (이중 프로세스 방지; 수동 실행은 launchd unload 후에만)
        if not scheduled_env and sys.platform == "darwin":
            try:
                r = subprocess.run(
                    ["launchctl", "list"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    cwd=config.get("BASE_PATH", "."),
                )
                if r.returncode == 0 and "com.user.p03-speech2text" in (r.stdout or ""):
                    logger.warning(
                        "launchd job 'com.user.p03-speech2text' is loaded. Exiting to avoid two processes. "
                        "To run main.py manually (input_df or channel crawl), unload launchd first (see docs/SCHEDULING.md)."
                    )
                    run_record.skip("launchd job is loaded")
                    sys.exit(0)
            except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
                pass
        
        process_videos(config)
        try:
            from p03_processed_video_backup import backup_processed_registry
            backup_processed_registry(config.get("DATA_ROOT", config.get("BASE_PATH", ".")))
        except Exception as exc:
            logger.warning("P03_PROCESSED_REGISTRY_BACKUP_FAILED: %s: %s", type(exc).__name__, exc)
        backup_enabled = os.getenv("P03_STATE_BACKUP", "1" if (sys.platform.startswith("linux") and
                                    os.getenv("P03_DRIVE_BACKEND", "api").strip().lower() == "api") else "0").strip().lower()
        if backup_enabled in {"1", "true", "yes", "on"}:
            try:
                from drive_api_sink import DriveApiSink
                backup_id = backup_state(DriveApiSink(), config.get("DATA_ROOT", config.get("BASE_PATH", ".")),
                                         config.get("BASE_PATH", "."))
                logger.info("P03 state backup verified in Drive (id=%s)", backup_id)
            except Exception as exc:
                logger.warning("P03_STATE_BACKUP_FAILED: %s: %s", type(exc).__name__, exc)
        
        run_record.finish()
        elapsed_time = time.time() - start_time
        logger.info("=" * 60)
        logger.info("Application completed successfully")
        logger.info(f"Total execution time: {elapsed_time/3600:.2f} hours ({elapsed_time/60:.1f} minutes)")
        logger.info(f"End time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        logger.info("=" * 60)
        
    except KeyboardInterrupt:
        run_record.fail("interrupted")
        elapsed_time = time.time() - start_time
        logger.warning("")
        logger.warning("=" * 60)
        logger.warning("Process interrupted by user (Ctrl+C)")
        logger.warning(f"Execution time before interrupt: {elapsed_time/3600:.2f} hours ({elapsed_time/60:.1f} minutes)")
        logger.warning("=" * 60)
        logger.warning("Progress has been saved. You can resume by running the script again.")
        sys.exit(1)
        
    except FileNotFoundError as e:
        run_record.fail(f"{type(e).__name__}: {e}")
        logger.error("")
        logger.error("=" * 60)
        logger.error("[FATAL ERROR] FileNotFoundError")
        logger.error(f"  Error: {str(e)}")
        logger.error("  Solution: Check file paths in .env and ensure all required files exist")
        logger.error("=" * 60)
        sys.exit(1)
        
    except VideoNotQueuedError as e:
        run_record.fail(f"VIDEO_NOT_QUEUED: {e}")
        logger.error("VIDEO_NOT_QUEUED %s: %s", args.video_id or "unknown", e)
        print(f"VIDEO_NOT_QUEUED {args.video_id or 'unknown'}: already done or unknown", file=sys.stderr, flush=True)
        sys.exit(2)

    except ValueError as e:
        run_record.fail(f"{type(e).__name__}: {e}")
        logger.error("")
        logger.error("=" * 60)
        logger.error("[FATAL ERROR] ValueError - Configuration Error")
        logger.error(f"  Error: {str(e)}")
        logger.error("  Solution: Check .env file and ensure all required settings are correct")
        logger.error("=" * 60)
        sys.exit(1)
        
    except Exception as e:
        elapsed_time = time.time() - start_time
        error_type = type(e).__name__
        run_record.fail(f"{error_type}: {e}")
        logger.error("")
        logger.error("=" * 60)
        logger.error(f"[FATAL ERROR] {error_type}")
        logger.error(f"  Error: {str(e)}")
        logger.error(f"  Execution time before error: {elapsed_time/3600:.2f} hours ({elapsed_time/60:.1f} minutes)")
        logger.error("  Stack trace:")
        logger.error("=" * 60)
        logger.error("", exc_info=True)
        logger.error("=" * 60)
        logger.error("Please check the logs for detailed error information.")
        sys.exit(1)
    finally:
        run_record.close()
        if lock_handle is not None:
            try:
                lock_handle.release()
                logger.info("Run lock released.")
            except Exception:
                pass

if __name__ == "__main__":
    main()
