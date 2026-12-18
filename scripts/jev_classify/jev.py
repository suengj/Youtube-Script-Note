"""JEV (TypeSafe System One) provider for YouTube source classification.

Canonical owner: suengj/Youtube-Script-Note (SUE-1327). Ported from
intelligence-library source_classify/jev.py @ 2e02d7a (SUE-1296) without semantic change:
the rubric, model pin and score mapping must stay byte-identical so that
prompt_version = jev-rubric-<hash> keeps existing index entries cache-valid.

One POST /v1/systemone per document with one anchored Score question per AES topic.
The API key is read from the file named by JEV_API_KEY_FILE and is only ever placed in the
Authorization header; it is never logged, stored, or included in an error message.
"""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import Future
from datetime import date
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import urlsplit

from .taxonomy import TOPIC_IDS

JEV_MODEL = "jev-1.13.0"
DECIDER_MODEL = "perplexity/pplx-decider-v1.3:free"
OVER_LIMIT_MODEL = "jev-1.16.0"
ROUTE_MODELS = (("jev", JEV_MODEL), ("openrouter", DECIDER_MODEL), ("jev", OVER_LIMIT_MODEL))
OR_URL = "https://openrouter.ai/api/v1/decisions"
DECIDER_DAILY_TOTAL = 1000
DECIDER_INTERVAL = 3.0
DEFAULT_BASE_URL = "https://api.typesafe.ai"
KEY_FILE_ENV = "JEV_API_KEY_FILE"
BASE_URL_ENV = "JEV_BASE_URL"
ALLOWED_HOSTS_ENV = "JEV_ALLOWED_HOSTS"
SCORE_TOPICS = TOPIC_IDS[:-1]
LEVEL_COUNT = 5
TLDR_MIN_CHARS = 200
TLDR_MAX_CHARS = 1500
EXCERPT_CHARS = 2500  # bounded fallback body excerpt
STATE_FORMAT = 2
DEFAULT_TIMEOUT = 60.0
JEV_SCORE_SEMANTICS = (
    "uncalibrated_relevance: ordinal JEV expected-level score rescaled to 0-100 "
    "(half-up level/4*100); not a probability and not comparable across categories or rubrics."
)

# Rubric for owner tuning (docs/JEV_CLASSIFICATION.md). Any change alters prompt_version.
LEVEL_TEXTS = (
    "Not about this topic; no meaningful mention.",
    "Passing mention only; the topic is not discussed in substance.",
    "Secondary theme; part of the document covers it, but the main subject is something else.",
    "Major theme; a substantial part of the document is about this topic.",
    "Central subject; the document is mainly about this topic.",
)
# Stricter anchors for the two broad categories (SUE-1296): a mention, background context or an indirect link
# must stay at level 0-1; levels 3-4 need the topic itself to be analysed substantively.
BROAD_LEVEL_TEXTS = (
    "Not about this topic; no meaningful mention.",
    "Mentioned, used as background or context, or only indirectly related; the topic itself is not analysed.",
    "Secondary theme; one distinct part of the document analyses this topic substantively, but the main subject is something else.",
    "Major theme; this topic is analysed substantively in a large part of the document, alongside or just behind the main subject.",
    "Central subject; the document's main subject is this topic itself and it is analysed substantively throughout.",
)
TOPIC_LEVEL_TEXTS = {"science_technology": BROAD_LEVEL_TEXTS, "humanities_society_philosophy": BROAD_LEVEL_TEXTS}
TOPIC_DEFINITIONS = {
    "ai_tech": "artificial intelligence: machine learning, LLMs, AI agents, AI products, AI tooling and AI industry",
    "science_technology": "science and technology: physics, biology, chemistry, engineering, robotics, energy, space and non-AI technology",
    "investment_real_estate": "investment and real estate: stocks, bonds, funds, portfolios, interest rates, markets, property and personal finance",
    "education": "education: teaching, learning methods, schools, students, curriculum and skill development",
    "humanities_society_philosophy": "humanities, society and philosophy: history, culture, politics, ethics, philosophy, social issues and human behavior",
}


def build_questions() -> dict[str, dict[str, Any]]:
    return {
        topic: {
            "type": "score",
            "instructions": f"How central is the topic of {TOPIC_DEFINITIONS[topic]} to the document in `state`?",
            "criteria": list(TOPIC_LEVEL_TEXTS.get(topic, LEVEL_TEXTS)),
        }
        for topic in SCORE_TOPICS
    }


def rubric_hash(model: str = JEV_MODEL) -> str:
    payload = {"questions": build_questions(), "tldr_min_chars": TLDR_MIN_CHARS,
               "tldr_max_chars": TLDR_MAX_CHARS, "excerpt_chars": EXCERPT_CHARS,
               "state_format": STATE_FORMAT, "model": model}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]


class JevError(RuntimeError):
    """Base class for typed, per-entry JEV failures. Messages never contain the API key."""


class JevConfigError(JevError):
    pass


class JevTimeoutError(JevError):
    pass


class JevHTTPError(JevError):
    pass


class JevInvalidResponseError(JevError):
    pass


class JevModelError(JevInvalidResponseError):
    pass


class JevDeadlineError(JevTimeoutError):
    pass


def _remaining(deadline: float | None) -> float:
    if deadline is None:
        return float("inf")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise JevDeadlineError("JEV classification deadline reached")
    return remaining


def _validate_bearer(key: str, source: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", key):
        raise JevConfigError(f"invalid bearer credential in {source}")


class _NoProviderRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        return None  # Let urllib surface the original status without a second request.

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _open_provider(request, *, timeout):
    return urllib.request.build_opener(_NoProviderRedirect()).open(request, timeout=timeout)


def _read_body(response, deadline):
    _remaining(deadline)
    if not isinstance(response, http.client.HTTPResponse):
        return response.read()
    body = bytearray()
    # Stop a real HTTP body that keeps making progress after its socket timeout was set.
    while chunk := response.read1(65536):
        _remaining(deadline)
        body.extend(chunk)
    if response.length:
        raise http.client.IncompleteRead(b"", response.length)
    return bytes(body)


def _exchange(opener, request, deadline, inspect_429):
    try:
        with opener(request, timeout=_remaining(deadline)) as response:
            return None, _read_body(response, deadline)
    except urllib.error.HTTPError as exc:
        with exc:
            if type(exc.code) is not int:
                raise JevHTTPError("invalid provider HTTP status") from None
            if inspect_429 and exc.code == 429 and exc.fp is not None:
                try:
                    # urllib wraps the original HTTPResponse in the HTTPError.
                    return exc.code, _read_body(exc.fp, deadline)
                except (OSError, http.client.HTTPException, ValueError):
                    pass
            return exc.code, b""


def _before_deadline(operation, deadline):
    if deadline is None:
        return operation()
    result = Future()

    def run():
        try:
            result.set_result(operation())
        except BaseException as exc:
            result.set_exception(exc)

    # The worker owns its transport and cleanup after the caller's wait expires.
    Thread(target=run, name="jev-read", daemon=True).start()
    return result.result(timeout=max(0.0, deadline - time.monotonic()))


def _request_body(opener, request, timeout, deadline, on_request, *, inspect_429=False):
    _remaining(deadline)
    end = min(time.monotonic() + timeout, deadline if deadline is not None else math.inf)
    request.add_unredirected_header("Authorization", request.headers.pop("Authorization"))
    if on_request is not None:
        on_request()
    try:
        reply = _before_deadline(lambda: _exchange(opener, request, end, inspect_429), end)
        _remaining(end)
        return reply
    except Exception as exc:
        _remaining(deadline)
        if (isinstance(exc, (TimeoutError, JevDeadlineError)) or
                isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)):
            raise JevTimeoutError("JEV request timed out") from None
        # Transport exceptions can embed the Authorization header or response body.
        raise JevHTTPError("JEV connection failed") from None


def _decode_response(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise JevInvalidResponseError("JEV response is not valid JSON") from None
    if not isinstance(payload, dict):
        raise JevInvalidResponseError("JEV response is not a JSON object")
    return payload


def classifier_identity(name: str, model: str) -> tuple[str, str, str]:
    return name, model, f"jev-rubric-{rubric_hash(model)}"


def build_state(text: str) -> str:
    """Use a sufficiently detailed front-matter summary, or a bounded body excerpt."""
    title = tldr = ""
    body = text
    if text.startswith("---"):
        match = re.search(r"^---[ \t]*$", text[3:], re.MULTILINE)
        if match:
            front = text[3:3 + match.start()]
            body = text[3 + match.end():]
            t = re.search(r"^title:[ \t]*(.*(?:\n[ \t]+.*)*)", front, re.MULTILINE)
            s = re.search(r"^tldr:[ \t]*(.*(?:\n[ \t]+.*)*)", front, re.MULTILINE)
            title = " ".join((t.group(1) if t else "").split()).strip("\"'")
            tldr = " ".join((s.group(1) if s else "").split()).strip("\"'")
    if len(tldr) >= TLDR_MIN_CHARS:
        return f"Title: {title}\nSummary: {tldr[:TLDR_MAX_CHARS]}"
    return f"Title: {title}\n\nExcerpt:\n{body.strip()[:EXCERPT_CHARS]}"


class JevProvider:
    name = "jev"
    model = JEV_MODEL
    score_semantics = JEV_SCORE_SEMANTICS

    def __init__(self, *, key_file: str | None = None, base_url: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT, opener: Any = None, model: str = JEV_MODEL):
        self.model = model
        self.prompt_version = classifier_identity(self.name, model)[2]
        self.base_url = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
        try:
            parsed = urlsplit(self.base_url)
        except ValueError:
            raise JevConfigError(f"{BASE_URL_ENV} must use HTTPS with an allowed host") from None
        allowed_hosts = {"api.typesafe.ai"}
        allowed_hosts.update(host.strip().lower() for host in os.environ.get(ALLOWED_HOSTS_ENV, "").split(",") if host.strip())
        if (parsed.scheme.lower() != "https" or not parsed.hostname or parsed.hostname.lower() not in allowed_hosts
                or parsed.username or parsed.password):
            raise JevConfigError(f"{BASE_URL_ENV} must use HTTPS with an allowed host")
        self.timeout = timeout
        self.usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        self._opener = opener or _open_provider
        path = key_file or os.environ.get(KEY_FILE_ENV)
        if not path:
            raise JevConfigError(f"{KEY_FILE_ENV} is not set")
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as stream:
                self._key = stream.read().strip()
        except (OSError, ValueError):
            raise JevConfigError(f"cannot read key file named by {KEY_FILE_ENV}") from None
        if not self._key:
            raise JevConfigError("JEV key file is empty")
        _validate_bearer(self._key, KEY_FILE_ENV)

    def __repr__(self) -> str:
        return f"JevProvider(model={self.model!r}, base_url={self.base_url!r})"

    def classify_detail(self, text: str, *, deadline: float | None = None,
                        on_request: Callable[[], None] | None = None) -> tuple[dict[str, int], str, dict[str, Any]]:
        body = {"state": build_state(text), "model": self.model, "questions": build_questions()}
        request = urllib.request.Request(
            f"{self.base_url}/v1/systemone", data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
                     "User-Agent": "youtube-script-note-jev-classify/1"})
        status, raw = _request_body(self._opener, request, self.timeout, deadline, on_request)
        if status is not None:
            raise JevHTTPError(f"JEV HTTP status {status}")
        payload = _decode_response(raw)
        if self.model == OVER_LIMIT_MODEL and payload.get("model") != self.model:
            raise JevModelError("JEV returned an unexpected model")
        return self._parse_response(payload, self._key, self.usage)

    @staticmethod
    def _parse_response(payload, key, usage_totals):
        answers = payload.get("answers")
        if not isinstance(answers, dict) or set(answers) != set(SCORE_TOPICS):
            raise JevInvalidResponseError("JEV answers do not match the requested topics")
        scores: dict[str, int] = {}
        categories: dict[str, Any] = {}
        top_levels: dict[str, int] = {}
        for topic in SCORE_TOPICS:
            answer = answers[topic]
            try:
                level = float(answer["score"])
                confidence = float(answer["confidence"])
                probs = {str(i): float(answer["probabilities"][str(i)]) for i in range(LEVEL_COUNT)}
                legend = answer["legend"]
                if answer.get("type") != "score" or not 0.0 <= level <= LEVEL_COUNT - 1 or not 0.0 <= confidence <= 1.0:
                    raise ValueError
                if any(not 0.0 <= p <= 1.0 for p in probs.values()):
                    raise ValueError
                top_levels[topic] = max(range(LEVEL_COUNT), key=lambda i: (probs[str(i)], -i))
                level_text = str(legend[str(top_levels[topic])]).replace(key, "[redacted]")
            except (KeyError, TypeError, ValueError, OverflowError):
                raise JevInvalidResponseError(f"JEV answer for {topic} is malformed") from None
            scores[topic] = int(level / (LEVEL_COUNT - 1) * 100 + 0.5)  # half-up, deterministic
            categories[topic] = {"level": round(level, 4), "confidence": round(confidence, 4),
                                 "probabilities": {k: round(v, 4) for k, v in probs.items()},
                                 "top_level": top_levels[topic], "top_level_text": level_text}
        # other_unknown: 100 only when the most probable level of every category is level 0.
        scores["other_unknown"] = 100 if all(level == 0 for level in top_levels.values()) else 0
        best = max(SCORE_TOPICS, key=lambda t: (scores[t], -SCORE_TOPICS.index(t)))
        reason = f"{best} L{top_levels[best]}: {categories[best]['top_level_text']}"
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        in_tok, out_tok = usage.get("input_tokens"), usage.get("output_tokens")
        in_tok = in_tok if isinstance(in_tok, int) else 0
        out_tok = out_tok if isinstance(out_tok, int) else 0
        usage_totals["requests"] += 1
        usage_totals["input_tokens"] += in_tok
        usage_totals["output_tokens"] += out_tok
        details = {"model_reported": str(payload.get("model", "")).replace(key, "[redacted]")[:64], "categories": categories,
                   "usage": {"input_tokens": in_tok, "output_tokens": out_tok}}
        return scores, reason.replace(key, "[redacted]")[:240], details

    def classify(self, text: str) -> tuple[dict[str, int], str]:
        scores, reason, _details = self.classify_detail(text)
        return scores, reason


def _read_quota(path: Path, day: str) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"day": day, "used": 0, "p03_used": 0, "exhausted": False, "next_at": 0.0}
    recorded_day = date.fromisoformat(state["day"]).isoformat()
    used, p03_used, next_at = state["used"], state["p03_used"], state["next_at"]
    if (recorded_day != state["day"] or recorded_day > day
            or type(used) is not int or type(p03_used) is not int
            or not 0 <= p03_used <= used <= DECIDER_DAILY_TOTAL
            or type(state["exhausted"]) is not bool or type(next_at) not in (int, float)
            or not math.isfinite(next_at) or next_at < 0):
        raise ValueError("invalid Decider quota state")
    if recorded_day < day:
        state.update(day=day, used=0, p03_used=0, exhausted=False)
    return state


def _save_quota(path: Path, state: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".decider-quota-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


class _DeciderQuota:
    """All consumers of the shared key use DECIDER_QUOTA_PATH and its sibling .lock.

    Under flock, reset used, p03_used and exhausted on UTC rollover and retain next_at
    (Unix seconds). Each consumer charges used at admission, P03 also charges p03_used.
    All honor exhausted, the shared 1000/day ceiling and 3-second spacing. P03 defaults
    to a 300/day allowance within the shared ceiling.
    """

    def __init__(self, clock, sleep):
        self.clock, self.sleep = clock, sleep
        self.path = Path(os.getenv("DECIDER_QUOTA_PATH", "~/.local/state/decider/quota.json")).expanduser()
        if not self.path.is_absolute():
            raise JevConfigError("DECIDER_QUOTA_PATH must be an absolute path")
        try:
            self.limit = int(os.getenv("P03_DECIDER_DAILY_LIMIT", "300"))
        except ValueError:
            self.limit = -1
        if not 0 <= self.limit <= DECIDER_DAILY_TOTAL:
            raise JevConfigError("P03_DECIDER_DAILY_LIMIT must be an integer from 0 to 1000")

    def _wait(self, delay, deadline):
        if delay >= _remaining(deadline):
            raise JevDeadlineError("Decider quota wait exceeds classification deadline")
        self.sleep(delay)

    def _update(self, deadline, exhausted_day=None):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.with_name(self.path.name + ".lock").open("a") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        self._wait(0.05, deadline)
                now = self.clock()
                day = time.strftime("%Y-%m-%d", time.gmtime(now))
                state = _read_quota(self.path, day)
                if exhausted_day == day:
                    state["exhausted"] = True
                    _save_quota(self.path, state)
                if (exhausted_day is not None or state["exhausted"] or state["used"] >= DECIDER_DAILY_TOTAL
                        or state["p03_used"] >= self.limit):
                    return None, 0
                delay = state["next_at"] - now
                if delay > 0:
                    return None, delay
                _remaining(deadline)
                state.update(used=state["used"] + 1, p03_used=state["p03_used"] + 1,
                             next_at=now + DECIDER_INTERVAL)
                _save_quota(self.path, state)
                return day, 0
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            raise JevConfigError("cannot read or persist Decider quota state") from None

    def reserve(self, deadline):
        while self.limit:
            day, delay = self._update(deadline)
            if not delay:
                return day
            self._wait(delay, deadline)
        return None

    def exhaust(self, day, deadline):
        self._update(deadline, exhausted_day=day)


class DeciderFirstProvider:
    name = "openrouter"
    model = DECIDER_MODEL
    score_semantics = JEV_SCORE_SEMANTICS

    def __init__(self, *, opener=None, clock=None, sleep=None):
        self.prompt_version = classifier_identity(self.name, self.model)[2]
        self._opener = opener or _open_provider
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self.usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}

    def classify_detail(self, text: str, *, deadline: float | None = None,
                        on_request: Callable[[], None] | None = None) -> tuple[dict[str, int], str, dict[str, Any]]:
        key = os.getenv("OPENROUTER_API_KEY", "").strip()
        reason = "decider not configured"
        if key:
            _validate_bearer(key, "OPENROUTER_API_KEY")
            quota = _DeciderQuota(self._clock, self._sleep)
            body = {"state": build_state(text), "model": self.model, "questions": build_questions(),
                    "provider": {"allow_fallbacks": False}}
            request = urllib.request.Request(OR_URL, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                             method="POST", headers={"Authorization": f"Bearer {key}",
                                                                     "Content-Type": "application/json"})
            day = quota.reserve(deadline)
            reason = "decider daily free limit reached"
            if day:
                try:
                    status, raw = _request_body(self._opener, request, DEFAULT_TIMEOUT, deadline, on_request,
                                                inspect_429=True)
                    if status is None:
                        payload = _decode_response(raw)
                        reported = payload.get("model")
                        base = self.model.removesuffix(":free")
                        if not isinstance(reported, str) or not (reported in (self.model, base) or
                                re.fullmatch(re.escape(base) + r"-[0-9]{8}", reported)):
                            raise JevModelError("Decider returned an unexpected model")
                        scores, result, details = JevProvider._parse_response(payload, key, self.usage)
                        details.update(classifier=self.name, model=self.model)
                        return scores, result, details
                    if status == 429 and b"per-day" in raw.lower():
                        quota.exhaust(day, deadline)
                        reason = "decider daily free limit (HTTP 429)"
                    else:
                        reason = f"decider error: HTTP {status}"
                except (JevModelError, JevDeadlineError):
                    raise
                except (JevInvalidResponseError, JevHTTPError, JevTimeoutError) as exc:
                    reason = f"decider error: {type(exc).__name__}"
        _remaining(deadline)
        jev = JevProvider(model=OVER_LIMIT_MODEL, opener=self._opener)
        scores, result, details = jev.classify_detail(text, deadline=deadline, on_request=on_request)
        for field in self.usage:
            self.usage[field] += jev.usage[field]
        details.update(classifier=jev.name, model=jev.model, fallback_reason=reason)
        return scores, result, details

    def classify(self, text: str) -> tuple[dict[str, int], str]:
        scores, reason, _ = self.classify_detail(text)
        return scores, reason
