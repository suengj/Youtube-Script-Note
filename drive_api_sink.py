"""Verified Google Drive API sink for P03 per-video artifacts."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from scripts.drive_yt_summary.manifest import (
    inventory_completion_decision,
    merge_manifest_source,
    parse_manifest_yaml,
    restore_missing_manifest_fields,
    serialize_manifest_yaml,
    set_manifest_inventory,
    verify_inventory_evidence,
)

SOURCE_FOLDER_ID = "1777fpf3nO2-4ISKAt_3D1ipiwgJddYY-"
SUMMARY_FOLDER_ID = "1S-sGDHvkSC1tTKWPYWiSgxmGN2Fz7Clu"
MANIFEST_FILE_ID = "1NUIcUNlEyYwjHVngghwNlmh4VKiIk7oW"
INVENTORY_FILE_NAME = "manifest.inventory.json"
TOKEN_ENV = "P03_DRIVE_TOKEN_FILE"
MANIFEST_FILE_ID_ENV = "P03_MANIFEST_FILE_ID"
INVENTORY_FILE_ID_ENV = "P03_INVENTORY_FILE_ID"
_MANIFEST_THREAD_LOCKS = {}
_MANIFEST_THREAD_LOCKS_GUARD = threading.Lock()


class DriveUploadError(RuntimeError):
    pass


def _valid_listing_page(response):
    return (isinstance(response, dict) and isinstance(response.get("files"), list) and
            ("incompleteSearch" not in response or response["incompleteSearch"] is False) and
            ("nextPageToken" not in response or
             (isinstance(response["nextPageToken"], str) and bool(response["nextPageToken"]))))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_item_tokens(item):
    return {
        (key, str(item.get(key) or "").strip())
        for key in ("drive_file_id", "video_id", "file")
        if str(item.get(key) or "").strip()
    }


def _manifest_retains_items(before_doc, after_doc):
    after_tokens = [_manifest_item_tokens(item) for item in after_doc.get("items", [])]
    return all(
        any(_manifest_item_tokens(item) & tokens for tokens in after_tokens)
        for item in before_doc.get("items", [])
    )


@contextmanager
def _creation_journal(parent, video_id, kind):
    """Durably fence one artifact creation across cooperating local processes."""
    import fcntl
    configured = (os.getenv("P03_CREATE_JOURNAL_DIR") or "").strip()
    if "P03_CREATE_JOURNAL_DIR" in os.environ and not configured:
        raise DriveUploadError("creation journal path must not be blank")
    root = Path(configured).expanduser() if configured else Path.home() / ".local/state/p03-create-journal"
    if not root.is_absolute():
        raise DriveUploadError("creation journal path must be absolute")
    try:
        for part in (root, *root.parents):
            if part.is_symlink():
                raise DriveUploadError("creation journal path contains a symlink")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = _sha(json.dumps([parent, video_id, kind], separators=(",", ":")).encode())
        record_path = root / (key + ".json")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(root / (key + ".lock"), flags, 0o600)
        with os.fdopen(fd, "r+b", buffering=0) as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise DriveUploadError("invalid creation journal lock")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                record_fd = os.open(record_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError:
                record = None
            else:
                with os.fdopen(record_fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise DriveUploadError("invalid creation journal file")
                    payload = stream.read(4097)
                def unique(pairs):
                    result = {}
                    for name, value in pairs:
                        if name in result:
                            raise ValueError("duplicate journal key")
                        result[name] = value
                    return result
                try:
                    if not payload or len(payload) > 4096:
                        raise ValueError("empty or oversized journal")
                    record = json.loads(payload, object_pairs_hook=unique)
                    if (not isinstance(record, dict) or set(record) != {"version", "state", "id"} or
                            type(record["version"]) is not int or record["version"] != 1 or
                            record["state"] not in ("pending", "resolved") or not isinstance(record["id"], str) or
                            (record["state"] == "pending" and record["id"] != "") or
                            (record["state"] == "resolved" and not re.fullmatch(r"[A-Za-z0-9_-]+", record["id"]))):
                        raise ValueError("invalid journal fields")
                except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
                    raise DriveUploadError("invalid creation journal record; operator reconciliation required") from exc
            class Journal:
                value = record
                def save(self, state, file_id=""):
                    data = json.dumps({"version": 1, "state": state, "id": file_id}, sort_keys=True).encode()
                    temp_fd, temp_name = tempfile.mkstemp(prefix=".p03-journal-", dir=root)
                    try:
                        with os.fdopen(temp_fd, "wb") as stream:
                            stream.write(data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temp_name, record_path)
                        dir_fd = os.open(root, os.O_RDONLY)
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
                    finally:
                        try:
                            os.unlink(temp_name)
                        except FileNotFoundError:
                            pass
                    self.value = {"version": 1, "state": state, "id": file_id}
            yield Journal()
    except DriveUploadError:
        raise
    except OSError as exc:
        raise DriveUploadError("creation journal unavailable; operator reconciliation required") from exc


def _load_binding_export(path):
    """Read a bounded private locator without permitting duplicate JSON keys."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    try:
        with open(path, "rb") as stream:
            data = stream.read(16385)
        if len(data) > 16384:
            raise ValueError("locator too large")
        binding = json.loads(data, object_pairs_hook=unique_object)
        if not isinstance(binding, dict):
            raise ValueError("locator is not an object")
        return binding
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: cannot read locator") from exc


class DriveApiSink:
    """Uploads files idempotently and verifies Drive metadata before returning."""

    def __init__(self, service=None, *, source_folder_id=SOURCE_FOLDER_ID, summary_folder_id=SUMMARY_FOLDER_ID,
                 binding=None, root_parent_id=None, binding_reference=None):
        self.source_folder_id = source_folder_id
        self.summary_folder_id = summary_folder_id
        self._transcripts_id = None
        export_present = "P03_BINDING_EXPORT" in os.environ
        parent_present = "P03_BINDING_ROOT_PARENT_ID" in os.environ
        binding_path = (os.getenv("P03_BINDING_EXPORT") or "").strip()
        if (export_present and not binding_path) or (parent_present and not export_present):
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: incomplete locator configuration")
        if binding is not None and (export_present or parent_present):
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: conflicting locator inputs")
        if binding_path:
            binding = _load_binding_export(binding_path)
            root_parent_id = (os.getenv("P03_BINDING_ROOT_PARENT_ID") or "").strip()
        if binding is None and root_parent_id is not None:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: parent without locator")
        reference_present = "P03_BINDING_V1_REFERENCE" in os.environ
        reference_path = (os.getenv("P03_BINDING_V1_REFERENCE") or "").strip()
        if reference_present and (not reference_path or binding_reference is not None):
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: invalid reference input")
        if reference_path:
            binding_reference = _load_binding_export(reference_path)
        self._binding = binding
        if binding is not None:
            self._verify_binding(binding, root_parent_id, service, binding_reference)
        elif binding_reference is not None:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: reference without locator")
        else:
            self._drive = service or self._build_service()

    def _verify_binding(self, binding, root_parent_id, service, binding_reference):
        """Verify an operator-injected locator without expanding existing writer authority."""
        keys = {"version", "binding_id", "root_id", "source_id", "transcripts_id", "manifest_id", "index_id"}
        if not isinstance(binding, dict) or binding.get("binding_id") != "p03-sources":
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: invalid locator")
        if binding.get("version") == "p0-v1" and set(binding) == keys:
            root_name = "YT_summary"
        elif (binding.get("version") == "p0-v2" and set(binding) == keys | {"root_name"} and
              binding.get("root_name") == "01_YouTube"):
            if (not isinstance(binding_reference, dict) or set(binding_reference) != keys or
                    binding_reference.get("version") != "p0-v1" or
                    binding_reference.get("binding_id") != "p03-sources" or
                    any(binding_reference.get(k) != binding.get(k) for k in
                        ("root_id", "source_id", "transcripts_id", "manifest_id", "index_id"))):
                raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: v1 identity reference mismatch")
            root_name = "01_YouTube"
        else:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: invalid locator")
        ids = [binding[k] for k in ("root_id", "source_id", "transcripts_id", "manifest_id", "index_id")]
        if (any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", v) for v in ids) or
                len(set(ids)) != len(ids) or not isinstance(root_parent_id, str) or
                not re.fullmatch(r"[A-Za-z0-9_-]+", root_parent_id) or root_parent_id in ids or
                binding["root_id"] != self.summary_folder_id or binding["source_id"] != self.source_folder_id or
                binding["manifest_id"] != self.manifest_file_id):
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: locator or authorization mismatch")
        self._drive = service or self._build_service()
        folder = "application/vnd.google-apps.folder"
        specs = (("root_id", root_name, root_parent_id, folder),
                 ("source_id", "source", binding["root_id"], folder),
                 ("transcripts_id", "transcripts", binding["root_id"], folder),
                 ("manifest_id", "manifest.yaml", binding["root_id"], None),
                 ("index_id", "classification-index.json", binding["root_id"], None))
        try:
            for key, name, parent, mime in specs:
                item = self._drive.files().get(fileId=binding[key], fields="id,name,parents,mimeType,trashed",
                                               supportsAllDrives=True).execute()
                if (not isinstance(item, dict) or item.get("id") != binding[key] or item.get("name") != name or
                        item.get("parents") != [parent] or item.get("trashed") is True or
                        (mime and item.get("mimeType") != mime)):
                    raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: metadata mismatch")
                escaped = name.replace("'", "\\'")
                matches = self._list_children(parent, f"name='{escaped}'")
                matches = [entry for entry in matches if entry.get("name") == name]
                if len(matches) != 1 or matches[0].get("id") != binding[key]:
                    raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: duplicate or missing name")
        except DriveUploadError:
            raise
        except Exception as exc:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: metadata lookup failed") from exc

    def download_bytes(self, file_id) -> bytes:
        """Download a Drive file by ID."""
        payload = self._drive.files().get_media(fileId=file_id).execute()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        return bytes(payload)

    @property
    def manifest_file_id(self):
        return (os.getenv(MANIFEST_FILE_ID_ENV) or "").strip() or MANIFEST_FILE_ID

    @contextmanager
    def _manifest_lock(self):
        """Serialize all local processes that write the same canonical manifest."""
        import fcntl

        import hashlib

        lock_hash = hashlib.sha256(self.manifest_file_id.encode("utf-8")).hexdigest()[:20]
        lock_path = (os.getenv("P03_MANIFEST_LOCK_PATH") or
                     os.path.join(tempfile.gettempdir(), f"p03-manifest-{lock_hash}.lock"))
        Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        with _MANIFEST_THREAD_LOCKS_GUARD:
            thread_lock = _MANIFEST_THREAD_LOCKS.setdefault(lock_path, threading.RLock())
        with thread_lock:
            with open(lock_path, "a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _manifest_metadata(self):
        try:
            meta = self._drive.files().get(
                fileId=self.manifest_file_id,
                fields="id,name,mimeType,parents,headRevisionId,md5Checksum",
                supportsAllDrives=True,
            ).execute()
        except Exception as exc:
            raise DriveUploadError(f"canonical manifest lookup failed: {type(exc).__name__}") from exc
        if (meta.get("id") != self.manifest_file_id or
                meta.get("name") != "manifest.yaml" or
                self.summary_folder_id not in meta.get("parents", [])):
            raise DriveUploadError("canonical manifest identity or parent verification failed")
        if not re.fullmatch(r"[0-9a-f]{32}", str(meta.get("md5Checksum", ""))):
            raise DriveUploadError("canonical manifest metadata has no valid MD5 checksum")
        return meta

    def _download_manifest(self, meta=None):
        meta = meta or self._manifest_metadata()
        try:
            payload = self._drive.files().get_media(fileId=self.manifest_file_id).execute()
            if isinstance(payload, str):
                payload = payload.encode("utf-8")
            payload = bytes(payload)
        except Exception as exc:
            raise DriveUploadError(f"canonical manifest download failed: {type(exc).__name__}") from exc
        if hashlib.md5(payload).hexdigest() != meta.get("md5Checksum"):
            raise DriveUploadError("canonical manifest download checksum does not match Drive metadata")
        try:
            doc = parse_manifest_yaml(payload)
        except Exception as exc:
            raise DriveUploadError(f"canonical manifest YAML is invalid: {type(exc).__name__}") from exc
        return payload, doc

    def read_manifest(self):
        """Read the fixed canonical manifest and validate its Drive checksum."""
        _, doc = self._download_manifest()
        return doc

    @staticmethod
    def _manifest_signature(meta):
        return (str(meta.get("headRevisionId") or ""), str(meta.get("md5Checksum") or ""))

    def _modify_manifest(self, mutator, *, max_attempts=5, after_verified=None):
        """Locked read/merge/update with a last-moment revision/checksum check."""
        from googleapiclient.http import MediaIoBaseUpload

        with self._manifest_lock():
            last_conflict = False
            preserved_docs = []
            for attempt in range(max_attempts):
                meta = self._manifest_metadata()
                try:
                    current_payload, doc = self._download_manifest(meta)
                except DriveUploadError as exc:
                    if "checksum does not match Drive metadata" in str(exc):
                        last_conflict = True
                        continue
                    raise
                # Keep every valid document observation, including when a
                # later revision check forces this attempt to retry.
                preserved_docs.append(doc)
                try:
                    doc, restored_missing = restore_missing_manifest_fields(doc, preserved_docs)
                except ValueError as exc:
                    raise DriveUploadError(str(exc)) from exc
                try:
                    updated_doc, result, changed = mutator(doc)
                except DriveUploadError:
                    raise
                except Exception as exc:
                    raise DriveUploadError(f"canonical manifest merge failed: {type(exc).__name__}: {exc}") from exc
                if not changed and not restored_missing:
                    if after_verified:
                        return after_verified(current_payload, doc, result)
                    return result
                payload = serialize_manifest_yaml(updated_doc)

                # Drive has no atomic compare-and-swap here. Recheck its current
                # head/checksum immediately before update; conflicts restart the
                # merge from the newly observed document.
                latest_meta = self._manifest_metadata()
                if self._manifest_signature(meta) != self._manifest_signature(latest_meta):
                    last_conflict = True
                    continue
                try:
                    media = MediaIoBaseUpload(io.BytesIO(payload), mimetype="application/yaml", resumable=False)
                    self._drive.files().update(
                        fileId=self.manifest_file_id,
                        body={"name": "manifest.yaml"},
                        media_body=media,
                        fields="id,headRevisionId,md5Checksum",
                        supportsAllDrives=True,
                    ).execute()
                    readback_meta = self._manifest_metadata()
                    readback = self._drive.files().get_media(fileId=self.manifest_file_id).execute()
                    if isinstance(readback, str):
                        readback = readback.encode("utf-8")
                    readback = bytes(readback)
                    readback_md5_valid = hashlib.md5(readback).hexdigest() == readback_meta.get("md5Checksum")
                    if not readback_md5_valid:
                        raise DriveUploadError("canonical manifest SHA-256 readback verification failed")
                    try:
                        readback_doc = parse_manifest_yaml(readback)
                    except Exception as exc:
                        raise DriveUploadError("canonical manifest readback YAML is invalid") from exc
                    preserved_docs.append(readback_doc)
                    expected_revision = str(latest_meta.get("headRevisionId") or "")
                    observed_revision = str(readback_meta.get("headRevisionId") or "")
                    revision_jump = bool(
                        expected_revision.isdigit() and observed_revision.isdigit() and
                        int(observed_revision) != int(expected_revision) + 1
                    )
                    if (revision_jump or not _manifest_retains_items(doc, readback_doc) or
                            _sha(readback) != _sha(payload)):
                        # A valid but unexpected readback indicates an external
                        # writer raced the unconditional Drive update. Preserve all
                        # observed rows and re-merge from the new head, bounded.
                        last_conflict = True
                        continue
                    if after_verified:
                        return after_verified(readback, updated_doc, result)
                    return result
                except DriveUploadError:
                    raise
                except Exception as exc:
                    raise DriveUploadError(f"canonical manifest update/readback failed: {type(exc).__name__}") from exc
            reason = "changed during every update attempt" if last_conflict else "update attempts exhausted"
            raise DriveUploadError(f"canonical manifest lost-update guard failed: {reason}")

    @staticmethod
    def _summary_title(summary: bytes, summary_name: str) -> str:
        fallback = Path(summary_name).stem
        try:
            from scripts.note_catalog_utils import strip_leading_frontmatter
            from scripts.md_mobile_utils import extract_title

            content = summary.decode("utf-8-sig")
            return extract_title(strip_leading_frontmatter(content), fallback=fallback) or fallback
        except Exception:
            return fallback

    def _merge_manifest_summary(self, *, summary_name, summary, video_id, drive_file_id, recovered=False):
        digest = _sha(summary)
        title = self._summary_title(summary, summary_name)

        def merge(doc):
            return merge_manifest_source(
                doc,
                file=summary_name,
                title=title,
                content_hash=digest,
                video_id=video_id,
                drive_file_id=drive_file_id,
                recovered=recovered,
            )

        change = self._modify_manifest(merge)
        return {**change, "drive_file_id": drive_file_id}

    def write_inventory(self, inventory: dict, *, start=False, success_video_ids=()):
        """Write provisional inventory to the manifest and verified completion beside it.

        The manifest never advertises completion. A separate JSON evidence file is
        published only after exact manifest readback, and the caller receives a
        complete record only after that evidence file also passes readback.
        """
        incoming = dict(inventory)
        success_ids = {str(value).strip() for value in success_video_ids if str(value).strip()}
        source_counts = incoming.get("source_counts") or {}
        expected_success_count = int(source_counts.get("manifest_succeeded", source_counts.get("succeeded", 0)))

        def merge(doc):
            current_inventory = doc.get("inventory") or {}
            if not start and current_inventory.get("producer_run_id") != incoming.get("producer_run_id"):
                raise DriveUploadError("inventory run was superseded before completion")
            present = {
                str(item.get("video_id") or "")
                for item in doc.get("items", [])
                if item.get("file") and re.fullmatch(r"[0-9a-f]{64}", str(item.get("hash") or ""))
            }
            all_successes_present = (len(success_ids) == expected_success_count and success_ids.issubset(present))
            record = dict(incoming)
            record["all_successes_present"] = all_successes_present
            # A manifest cannot prove that its own bytes were read back. Keep its
            # completion flags false in every state; completion lives in the
            # separately checksummed evidence file below.
            record["manifest_readback_verified"] = False
            record["inventory_complete"] = False
            updated, stored_record = set_manifest_inventory(doc, record, start=start)
            return updated, stored_record, updated.get("inventory") != doc.get("inventory")

        def publish_verified_evidence(manifest_payload, _doc, stored_record):
            all_successes_present = bool(
                stored_record.get("all_successes_present") and
                len(success_ids) == expected_success_count
            )
            ready = inventory_completion_decision(
                stored_record,
                manifest_readback_verified=True,
                inventory_file_readback_verified=False,
                all_successes_present=all_successes_present,
            )
            if not ready["ready_for_inventory_file_verification"]:
                return stored_record
            staged_record = dict(stored_record)
            staged_record.update({
                "manifest_readback_verified": True,
                "inventory_file_readback_verified": False,
                "inventory_complete": False,
            })
            staged_evidence = {
                "schema_version": 1,
                "manifest_file_id": self.manifest_file_id,
                "manifest_sha256": _sha(manifest_payload),
                "inventory": staged_record,
            }
            # First persist and read back a provisional artifact. Only that
            # positive Drive readback lets the central gate authorize true.
            self._upsert_inventory_evidence(staged_evidence)
            decision = inventory_completion_decision(
                staged_record,
                manifest_readback_verified=True,
                inventory_file_readback_verified=True,
                all_successes_present=all_successes_present,
            )
            if not decision["inventory_complete"]:
                return stored_record
            completed_record = dict(staged_record)
            completed_record["inventory_file_readback_verified"] = True
            completed_record["inventory_complete"] = decision["inventory_complete"]
            evidence = {**staged_evidence, "inventory": completed_record}
            self._upsert_inventory_evidence(evidence)
            # This value is a return receipt, not a self-assertion stored in the
            # artifact. Consumers independently verify the downloaded MD5/SHA and
            # that manifest_sha256 names the current canonical bytes.
            return {**completed_record, "inventory_file_readback_verified": True}

        try:
            return self._modify_manifest(merge, after_verified=publish_verified_evidence)
        except DriveUploadError:
            # Best-effort clearing of the provisional state. If this corrective
            # write fails, the separate evidence still fails its manifest hash
            # match whenever the attempted manifest update changed the bytes.
            if not start:
                failed_record = dict(incoming)
                failed_record.update({
                    "manifest_readback_verified": False,
                    "all_successes_present": False,
                    "inventory_complete": False,
                })
                try:
                    def mark_incomplete(doc):
                        updated, stored_record = set_manifest_inventory(doc, failed_record, start=False)
                        return updated, stored_record, updated.get("inventory") != doc.get("inventory")
                    self._modify_manifest(mark_incomplete)
                except Exception:
                    pass
            raise

    def _inventory_metadata(self):
        configured_id = (os.getenv(INVENTORY_FILE_ID_ENV) or "").strip()
        try:
            files = self._drive.files()
            matches = []
            page_token = None
            seen_tokens = set()
            while True:
                kwargs = {
                    "q": f"'{self.summary_folder_id}' in parents and name='{INVENTORY_FILE_NAME}' and trashed=false",
                    "spaces": "drive", "pageSize": 1000,
                    "fields": "incompleteSearch,nextPageToken,files(id,name,mimeType,parents,md5Checksum,headRevisionId)",
                    "supportsAllDrives": True, "includeItemsFromAllDrives": True,
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                response = files.list(**kwargs).execute()
                if not _valid_listing_page(response):
                    raise DriveUploadError("invalid inventory evidence search")
                for item in response["files"]:
                    if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] or
                            item.get("name") != INVENTORY_FILE_NAME or item.get("parents") != [self.summary_folder_id]):
                        raise DriveUploadError("invalid inventory evidence identity")
                    matches.append(item)
                page_token = response.get("nextPageToken")
                if not page_token:
                    break
                if not isinstance(page_token, str) or page_token in seen_tokens:
                    raise DriveUploadError("invalid inventory evidence page")
                seen_tokens.add(page_token)
        except Exception as exc:
            raise DriveUploadError(f"inventory evidence search failed: {type(exc).__name__}") from exc
        if len(matches) > 1:
            raise DriveUploadError("multiple manifest inventory evidence files exist; refusing ambiguous completion")
        if configured_id and (not matches or matches[0].get("id") != configured_id):
            raise DriveUploadError("configured inventory evidence file ID does not match the unique sibling file")
        if not matches:
            return None
        meta = matches[0]
        if (meta.get("name") != INVENTORY_FILE_NAME or
                meta.get("mimeType") != "application/json" or
                self.summary_folder_id not in meta.get("parents", [])):
            raise DriveUploadError("inventory evidence identity or parent verification failed")
        return meta

    def _upsert_inventory_evidence(self, evidence: dict):
        """Create the sibling evidence once, then update its fixed Drive ID in place."""
        from googleapiclient.http import MediaIoBaseUpload

        payload = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        meta = self._inventory_metadata()
        file_id = meta.get("id") if meta else ""
        if (os.getenv(INVENTORY_FILE_ID_ENV) or "").strip() and not meta:
            raise DriveUploadError("configured inventory evidence file ID is not present under the canonical parent")
        if meta and (os.getenv(INVENTORY_FILE_ID_ENV) or "").strip() and file_id != os.getenv(INVENTORY_FILE_ID_ENV).strip():
            raise DriveUploadError("configured inventory evidence file ID does not match Drive metadata")
        try:
            media = MediaIoBaseUpload(io.BytesIO(payload), mimetype="application/json", resumable=False)
            if file_id:
                self._drive.files().update(
                    fileId=file_id,
                    body={"name": INVENTORY_FILE_NAME},
                    media_body=media,
                    fields="id,md5Checksum,headRevisionId",
                    supportsAllDrives=True,
                ).execute()
            else:
                file_id = self._drive.files().create(
                    body={
                        "name": INVENTORY_FILE_NAME,
                        "mimeType": "application/json",
                        "parents": [self.summary_folder_id],
                        "appProperties": {"p03_kind": "manifest_inventory", "manifest_file_id": self.manifest_file_id},
                    },
                    media_body=media,
                    fields="id",
                    supportsAllDrives=True,
                ).execute()["id"]
            read_meta = self._drive.files().get(
                fileId=file_id,
                fields="id,name,mimeType,parents,md5Checksum,headRevisionId",
                supportsAllDrives=True,
            ).execute()
            readback = self._drive.files().get_media(fileId=file_id).execute()
            if isinstance(readback, str):
                readback = readback.encode("utf-8")
            readback = bytes(readback)
            if (read_meta.get("id") != file_id or read_meta.get("name") != INVENTORY_FILE_NAME or
                    read_meta.get("mimeType") != "application/json" or
                    self.summary_folder_id not in read_meta.get("parents", []) or
                    hashlib.md5(readback).hexdigest() != read_meta.get("md5Checksum") or
                    _sha(readback) != _sha(payload) or json.loads(readback.decode("utf-8")) != evidence):
                raise DriveUploadError("inventory evidence SHA-256 readback verification failed")
            # Catch duplicate creation by a non-cooperating first-time writer.
            current = self._inventory_metadata()
            if not current or current.get("id") != file_id:
                raise DriveUploadError("inventory evidence file identity changed after write")
            return file_id
        except DriveUploadError:
            raise
        except Exception as exc:
            raise DriveUploadError(f"inventory evidence update/readback failed: {type(exc).__name__}") from exc

    def read_inventory_evidence(self):
        """Read and verify the sibling evidence against the current manifest bytes."""
        manifest_meta = self._manifest_metadata()
        manifest_payload = self._drive.files().get_media(fileId=self.manifest_file_id).execute()
        if isinstance(manifest_payload, str):
            manifest_payload = manifest_payload.encode("utf-8")
        manifest_payload = bytes(manifest_payload)
        if hashlib.md5(manifest_payload).hexdigest() != manifest_meta.get("md5Checksum"):
            raise DriveUploadError("canonical manifest download checksum does not match Drive metadata")
        evidence_meta = self._inventory_metadata()
        if not evidence_meta:
            return None
        evidence_payload = self._drive.files().get_media(fileId=evidence_meta["id"]).execute()
        if isinstance(evidence_payload, str):
            evidence_payload = evidence_payload.encode("utf-8")
        try:
            return verify_inventory_evidence(
                manifest_payload, bytes(evidence_payload),
                evidence_md5=evidence_meta.get("md5Checksum", ""),
                expected_manifest_file_id=self.manifest_file_id,
            )
        except Exception as exc:
            raise DriveUploadError(f"inventory evidence verification failed: {exc}") from exc

    @staticmethod
    def _build_service():
        token_path = (os.getenv(TOKEN_ENV) or "").strip()
        if not token_path:
            raise DriveUploadError(f"{TOKEN_ENV} must point to the authorized_user token file")
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        creds = Credentials.from_authorized_user_file(str(Path(token_path).expanduser()), ["https://www.googleapis.com/auth/drive"])
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())  # in-memory refresh; never persist token changes
        if not creds.valid:
            raise DriveUploadError("Drive OAuth credentials are invalid")
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _list_children(self, parent: str, predicate: str):
        """Read every direct child; an incomplete/ambiguous listing is not safe to write."""
        items, token, seen_tokens = [], None, set()
        while True:
            args = dict(q=f"'{parent}' in parents and {predicate} and trashed=false", spaces="drive", pageSize=1000,
                        fields="incompleteSearch,nextPageToken,files(id,name,mimeType,parents,appProperties)",
                        supportsAllDrives=True, includeItemsFromAllDrives=True)
            if token:
                args["pageToken"] = token
            response = self._drive.files().list(**args).execute()
            if not _valid_listing_page(response):
                raise DriveUploadError("invalid or incomplete Drive child listing")
            for item in response["files"]:
                if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] or
                        not isinstance(item.get("name"), str) or not isinstance(item.get("mimeType"), str) or
                        not isinstance(item.get("parents"), list) or
                        parent not in item["parents"] or
                        ("appProperties" in item and not isinstance(item["appProperties"], dict))):
                    raise DriveUploadError("invalid Drive child identity or parent")
                items.append(item)
            token = response.get("nextPageToken")
            if not token:
                return items
            if not isinstance(token, str) or token in seen_tokens:
                raise DriveUploadError("invalid or repeated Drive page token")
            seen_tokens.add(token)

    def _find(self, parent: str, name: str, video_id: str, kind: str, input_revision: str = ""):
        escaped_name = name.replace("\\", "\\\\").replace("'", "\\'")
        by_identity = self._list_children(parent, f"appProperties has {{ key='p03_video_id' and value='{video_id}' }}")
        by_name = self._list_children(parent, f"name='{escaped_name}'")
        identity = [f for f in by_identity if f.get("appProperties", {}).get("p03_video_id") == video_id
                    and f.get("appProperties", {}).get("p03_kind") == kind]
        named = [f for f in by_name if f.get("name") == name]
        # A same-name object with another identity must never be overwritten or shadowed.
        if len(identity) > 1 or len(named) > 1:
            raise DriveUploadError("ambiguous Drive artifact identity or name")
        if identity:
            expected_mime = {"summary": "text/markdown", "transcript": "text/markdown", "metadata": "application/json"}.get(kind)
            if (not expected_mime or identity[0].get("mimeType") != expected_mime or
                    identity[0].get("parents") != [parent]):
                raise DriveUploadError("existing artifact MIME or parent mismatch")
            if named and named[0].get("id") != identity[0].get("id"):
                raise DriveUploadError("Drive artifact name collides with another identity")
            return identity[0]
        if named:
            raise DriveUploadError("unverified same-name legacy artifact requires reconciliation")
        return None

    def _plan_artifact(self, parent, name, video_id, kind):
        existing = self._find(parent, name, video_id, kind)
        with _creation_journal(parent, video_id, kind) as journal:
            if journal.value and journal.value["state"] == "pending":
                raise DriveUploadError("unresolved create; operator reconciliation required")
            if journal.value:
                known_id = journal.value["id"]
                if existing and existing.get("id") != known_id:
                    raise DriveUploadError("creation journal conflicts with Drive identity")
                if not existing:
                    try:
                        existing = self._drive.files().get(fileId=known_id,
                            fields="id,name,mimeType,parents,appProperties,trashed", supportsAllDrives=True).execute()
                    except Exception as exc:
                        raise DriveUploadError("creation journal ID lookup failed; operator reconciliation required") from exc
                    expected_mime = {"summary": "text/markdown", "transcript": "text/markdown", "metadata": "application/json"}[kind]
                    props = existing.get("appProperties") if isinstance(existing, dict) else None
                    if (not isinstance(existing, dict) or existing.get("id") != known_id or
                            existing.get("parents") != [parent] or existing.get("mimeType") != expected_mime or
                            existing.get("trashed") is True or
                            not isinstance(existing.get("name"), str) or not isinstance(props, dict) or
                            props.get("p03_video_id") != video_id or props.get("p03_kind") != kind):
                        raise DriveUploadError("creation journal identity verification failed")
            return existing

    def _upload(self, parent: str, name: str, data: bytes, video_id: str, kind: str, mime: str, input_revision: str):
        with _creation_journal(parent, video_id, kind) as journal:
            if journal.value and journal.value["state"] == "pending":
                raise DriveUploadError("unresolved create; operator reconciliation required")
            return self._upload_with_journal(parent, name, data, video_id, kind, mime, input_revision, journal)

    def _upload_with_journal(self, parent, name, data, video_id, kind, mime, input_revision, journal):
        from googleapiclient.http import MediaIoBaseUpload
        body = {"name": name, "appProperties": {"p03_video_id": video_id, "p03_kind": kind, "p03_input_revision": input_revision}}
        files = self._drive.files()
        last_error = None
        uncertain_create = False
        for attempt in range(3):
            # Re-query each attempt so an uncertain create response becomes an update.
            # Identity ambiguity must fail immediately, before any write.
            existing = self._find(parent, name, video_id, kind)
            if uncertain_create:
                if not existing:
                    raise DriveUploadError("uncertain create not rediscovered; operator reconciliation required")
                candidate_id = existing["id"]
                candidate = files.get(fileId=candidate_id, fields="id,name,mimeType,parents,size,md5Checksum,appProperties,trashed",
                                      supportsAllDrives=True).execute()
                payload = files.get_media(fileId=candidate_id).execute()
                if (candidate.get("id") != candidate_id or candidate.get("name") != name or
                        candidate.get("parents") != [parent] or candidate.get("mimeType") != mime or
                        candidate.get("trashed") is True or
                        candidate.get("appProperties", {}).get("p03_video_id") != video_id or
                        candidate.get("appProperties", {}).get("p03_kind") != kind or
                        candidate.get("appProperties", {}).get("p03_input_revision") != input_revision or
                        not isinstance(payload, bytes) or payload != data or
                        str(candidate.get("size")) != str(len(data)) or
                        candidate.get("md5Checksum") != hashlib.md5(data).hexdigest()):
                    raise DriveUploadError("uncertain create identity mismatch; operator reconciliation required")
                journal.save("resolved", candidate_id)
                uncertain_create = False
            if journal.value and journal.value["state"] == "resolved":
                known_id = journal.value["id"]
                if existing and existing.get("id") != known_id:
                    raise DriveUploadError("creation journal conflicts with Drive identity")
                if not existing:
                    try:
                        existing = files.get(fileId=known_id, fields="id,name,mimeType,parents,size,md5Checksum,appProperties,trashed",
                                             supportsAllDrives=True).execute()
                    except Exception as exc:
                        raise DriveUploadError("creation journal ID lookup failed; operator reconciliation required") from exc
                    if not isinstance(existing, dict) or existing.get("id") != known_id:
                        raise DriveUploadError("creation journal returned incorrect ID; operator reconciliation required")
            try:
                if existing:
                    current = files.get(fileId=existing["id"], fields="id,name,mimeType,parents,size,md5Checksum,appProperties,trashed",
                                        supportsAllDrives=True).execute()
                    props = current.get("appProperties") if isinstance(current, dict) else None
                    if (not isinstance(current, dict) or current.get("id") != existing["id"] or
                            current.get("parents") != [parent] or current.get("name") != existing.get("name") or
                            current.get("mimeType") != mime or current.get("trashed") is True or not isinstance(props, dict) or
                            not re.fullmatch(r"[0-9]+", str(current.get("size", ""))) or
                            not re.fullmatch(r"[0-9a-f]{32}", str(current.get("md5Checksum", ""))) or
                            props.get("p03_video_id") != video_id or props.get("p03_kind") != kind):
                        raise DriveUploadError("existing artifact identity verification failed")
                    if not journal.value:
                        journal.save("resolved", existing["id"])
                    if (current.get("name") == name and props.get("p03_input_revision") == input_revision and
                            str(current.get("size")) == str(len(data)) and
                            current.get("md5Checksum") == hashlib.md5(data).hexdigest()):
                        old = files.get_media(fileId=existing["id"]).execute()
                        if isinstance(old, bytes) and old == data:
                            return current
                media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
                if existing:
                    fid = existing["id"]
                    returned = files.update(fileId=fid, body=body, media_body=media, fields="id", supportsAllDrives=True).execute()
                    if not isinstance(returned, dict) or returned.get("id") != fid:
                        raise DriveUploadError("Drive update returned incorrect ID")
                else:
                    create_body = {**body, "parents": [parent]}
                    journal.save("pending")
                    uncertain_create = True
                    result = files.create(body=create_body, media_body=media, fields="id", supportsAllDrives=True).execute()
                    fid = result.get("id") if isinstance(result, dict) else None
                    if not isinstance(fid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", fid):
                        raise DriveUploadError("create returned invalid ID; operator reconciliation required")
                    journal.save("resolved", fid)
                    uncertain_create = False
                meta = files.get(fileId=fid, fields="id,name,mimeType,parents,size,md5Checksum,appProperties,headRevisionId", supportsAllDrives=True).execute()
                expected_md5 = hashlib.md5(data).hexdigest()
                if (fid != meta.get("id") or name != meta.get("name") or meta.get("parents") != [parent] or meta.get("mimeType") != mime or
                        int(meta.get("size", -1)) != len(data) or meta.get("md5Checksum") != expected_md5 or
                        meta.get("appProperties", {}).get("p03_video_id") != video_id or
                        meta.get("appProperties", {}).get("p03_kind") != kind or
                        meta.get("appProperties", {}).get("p03_input_revision") != input_revision):
                    raise DriveUploadError(f"Drive readback verification failed for {kind}")
                readback = files.get_media(fileId=fid).execute()
                if not isinstance(readback, bytes) or readback != data:
                    raise DriveUploadError(f"Drive byte readback verification failed for {kind}")
                return meta
            except DriveUploadError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
        if isinstance(last_error, DriveUploadError):
            raise last_error
        raise DriveUploadError(f"Drive upload/readback failed for {kind}: {type(last_error).__name__}") from last_error

    def _transcripts_folder(self):
        if self._transcripts_id and self._binding is None:
            return self._transcripts_id
        files = self._drive.files()
        resp = files.list(q=f"'{self.summary_folder_id}' in parents and name='transcripts' and trashed=false",
            pageSize=100, fields="incompleteSearch,nextPageToken,files(id,name,mimeType,parents)", supportsAllDrives=True,
            includeItemsFromAllDrives=True).execute()
        if not _valid_listing_page(resp):
            raise DriveUploadError("invalid transcripts folder listing")
        folders = resp["files"]
        if resp.get("nextPageToken") or len(folders) > 1:
            raise DriveUploadError("ambiguous transcripts folders")
        if folders:
            folder = folders[0]
            if (not isinstance(folder, dict) or not isinstance(folder.get("id"), str) or not folder["id"] or folder.get("name") != "transcripts" or
                    folder.get("mimeType") != "application/vnd.google-apps.folder" or
                    folder.get("parents") != [self.summary_folder_id]):
                raise DriveUploadError("transcripts folder identity or parent verification failed")
            if self._binding is not None and folder["id"] != self._binding["transcripts_id"]:
                raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: transcripts ID mismatch")
            self._transcripts_id = folder["id"]
        else:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: bound transcripts missing" if self._binding is not None
                                   else "transcripts folder missing; provision separately before upload")
        return self._transcripts_id

    def _state_backup_folder(self):
        """Resolve legacy backup destination; bound mode lacks an approved backup ID."""
        if self._binding is not None:
            raise DriveUploadError("STORAGE_BINDING_UNVERIFIED: bound backup ID not provided")
        files = self._drive.files()
        resp = files.list(
            q=f"'{self.summary_folder_id}' in parents and name='state-backup' and trashed=false",
            pageSize=100, fields="incompleteSearch,nextPageToken,files(id,name,mimeType,parents)", supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        if (not _valid_listing_page(resp) or any(not isinstance(f, dict) for f in resp["files"])):
            raise DriveUploadError("invalid state-backup folder listing")
        matches = [f for f in resp["files"] if f.get("name") == "state-backup" and
                   f.get("mimeType") == "application/vnd.google-apps.folder" and
                   f.get("parents") == [self.summary_folder_id]]
        if (len(matches) != len(resp.get("files", [])) or len(matches) > 1 or
                any(not isinstance(f.get("id"), str) or not f["id"] for f in matches) or resp.get("nextPageToken") or
                resp.get("incompleteSearch") is True):
            raise DriveUploadError("ambiguous or invalid state-backup folders")
        if matches:
            return matches[0]["id"]
        return files.create(body={"name": "state-backup", "mimeType": "application/vnd.google-apps.folder",
                                 "parents": [self.summary_folder_id]}, fields="id", supportsAllDrives=True).execute()["id"]

    def _upload_state_backup(self, parent: str, name: str, data: bytes):
        from googleapiclient.http import MediaIoBaseUpload
        if not re.fullmatch(r"p03-state-\d{8}T\d{6}Z\.tar\.gz", name) or len(data) > 64 * 1024 * 1024:
            raise DriveUploadError("invalid state archive name or size")
        files = self._drive.files()
        body = {"name": name, "appProperties": {"p03_kind": "state_backup"}}
        result = files.create(body={**body, "parents": [parent]},
            media_body=MediaIoBaseUpload(io.BytesIO(data), mimetype="application/gzip", resumable=False),
            fields="id", supportsAllDrives=True).execute()
        fid = result["id"]
        meta = files.get(fileId=fid, fields="id,name,parents,size,md5Checksum,appProperties", supportsAllDrives=True).execute()
        failures = []
        if meta.get("id") != fid: failures.append("id")
        if meta.get("name") != name: failures.append("name")
        if parent not in meta.get("parents", []): failures.append("parent")
        if int(meta.get("size", -1)) != len(data): failures.append("size")
        if meta.get("md5Checksum") != hashlib.md5(data).hexdigest(): failures.append("md5")
        if meta.get("appProperties", {}).get("p03_kind") != "state_backup": failures.append("kind")
        if failures:
            raise DriveUploadError("Drive readback verification failed for state backup: " + ",".join(failures))
        return meta

    def _prune_state_backups(self, parent: str, *, keep: int, newest_id: str):
        files = self._drive.files()
        listed = []
        page_token = None
        seen_tokens = set()
        while True:
            kwargs = {"q": f"'{parent}' in parents and trashed=false", "pageSize": 1000,
                "fields": "incompleteSearch,nextPageToken,files(id,name,parents,appProperties,createdTime)", "supportsAllDrives": True,
                "includeItemsFromAllDrives": True}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = files.list(**kwargs).execute()
            if not _valid_listing_page(resp):
                raise DriveUploadError("invalid state backup listing")
            for item in resp["files"]:
                if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] or
                        not isinstance(item.get("name"), str) or item.get("parents") != [parent] or
                        ("appProperties" in item and not isinstance(item["appProperties"], dict))):
                    raise DriveUploadError("invalid state backup identity")
                listed.append(item)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
            if page_token in seen_tokens:
                raise DriveUploadError("repeated state backup page")
            seen_tokens.add(page_token)
        owned = [f for f in listed if f.get("appProperties", {}).get("p03_kind") == "state_backup"
                 and parent in f.get("parents", []) and re.fullmatch(r"p03-state-\d{8}T\d{6}Z\.tar\.gz", str(f.get("name", "")))]
        owned.sort(key=lambda f: (f.get("name", ""), f.get("createdTime", "")), reverse=True)
        # Include a just-uploaded file even when the API's list is briefly stale.
        if not any(f.get("id") == newest_id for f in owned):
            return
        for old in owned[keep:]:
            if old.get("id") != newest_id and old.get("appProperties", {}).get("p03_kind") == "state_backup":
                files.delete(fileId=old["id"], supportsAllDrives=True).execute()

    def upload_video(self, *, summary_name: str, summary: bytes, transcript: bytes, metadata: dict, video_id: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id or "")):
            raise DriveUploadError("invalid or missing YouTube video id")
        if (not isinstance(summary_name, str) or not summary_name.endswith(".md") or
                summary_name in {".", ".."} or "/" in summary_name or "\\" in summary_name or
                video_id not in summary_name or len(summary_name.encode("utf-8")) > 240):
            raise DriveUploadError("invalid summary filename or filename/video identity mismatch")
        if not isinstance(summary, bytes) or not isinstance(transcript, bytes):
            raise DriveUploadError("summary and transcript must be bytes")
        if not isinstance(metadata, dict):
            raise DriveUploadError("metadata must be a mapping")
        if len(summary) > 128 * 1024 * 1024 or len(transcript) > 128 * 1024 * 1024:
            raise DriveUploadError("summary or transcript exceeds the 128 MiB upload limit")
        stem = summary_name[:-3] if summary_name.endswith(".md") else summary_name
        metadata = dict(metadata)
        input_revision = _sha(transcript)
        metadata.update({"video_id": video_id, "transcript_sha256": input_revision, "summary_sha256": _sha(summary), "uploaded_at": datetime.now(timezone.utc).isoformat()})
        transcripts_id = self._transcripts_folder()
        transcript_name = stem + ".transcript.md"
        meta_name = stem + ".meta.json"
        # Validate all three destinations before any artifact mutation.
        self._plan_artifact(self.source_folder_id, summary_name, video_id, "summary")
        self._plan_artifact(transcripts_id, transcript_name, video_id, "transcript")
        prior_meta = self._plan_artifact(transcripts_id, meta_name, video_id, "metadata")
        if prior_meta and prior_meta.get("name") == meta_name:
            try:
                old_bytes = self.download_bytes(prior_meta["id"])
                old_doc = json.loads(old_bytes)
                if (isinstance(old_doc, dict) and isinstance(old_doc.get("uploaded_at"), str) and
                        {k: v for k, v in old_doc.items() if k != "uploaded_at"} ==
                        {k: v for k, v in metadata.items() if k != "uploaded_at"}):
                    metadata["uploaded_at"] = old_doc["uploaded_at"]
            except (ValueError, TypeError, UnicodeError):
                pass
        meta_data = json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        summary_meta = self._upload(self.source_folder_id, summary_name, summary, video_id, "summary", "text/markdown", input_revision)
        transcript_meta = self._upload(transcripts_id, transcript_name, transcript, video_id, "transcript", "text/markdown", input_revision)
        meta_meta = self._upload(transcripts_id, meta_name, meta_data, video_id, "metadata", "application/json", input_revision)
        manifest_change = self._merge_manifest_summary(
            summary_name=summary_name, summary=summary, video_id=video_id,
            drive_file_id=summary_meta["id"], recovered=False,
        )
        return {"summary": summary_meta, "transcript": transcript_meta, "metadata": meta_meta,
                "transcripts_folder_id": transcripts_id, "manifest": manifest_change}

    def already_uploaded(self, *, video_id: str, transcript: bytes) -> bool:
        """True only when all three Drive artifacts match this cleaned-caption revision."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id or "")) or not isinstance(transcript, bytes):
            raise DriveUploadError("invalid video identity or caption revision input")
        input_revision = _sha(transcript)
        try:
            # A cache miss must never bypass a prior unresolved creation.
            with _creation_journal(self.source_folder_id, video_id, "summary") as journal:
                if journal.value and journal.value["state"] == "pending":
                    raise DriveUploadError("unresolved create; operator reconciliation required")
            transcript_folder = self._transcripts_folder()
            for kind in ("transcript", "metadata"):
                with _creation_journal(transcript_folder, video_id, kind) as journal:
                    if journal.value and journal.value["state"] == "pending":
                        raise DriveUploadError("unresolved create; operator reconciliation required")
            predicate = f"appProperties has {{ key='p03_video_id' and value='{video_id}' }}"
            summaries = self._list_children(self.source_folder_id, predicate)
            children = self._list_children(transcript_folder, predicate)
        except DriveUploadError:
            raise
        except Exception as exc:
            raise DriveUploadError(f"Drive dedupe lookup failed: {type(exc).__name__}") from exc
        all_files = summaries + children
        matched = {}
        for item in all_files:
            props = item.get("appProperties", {})
            kind = props.get("p03_kind")
            if (kind in {"summary", "transcript", "metadata"} and
                    props.get("p03_video_id") == video_id and
                    props.get("p03_input_revision") == input_revision):
                if kind in matched:
                    raise DriveUploadError("ambiguous existing artifact identity")
                matched[kind] = item
        if set(matched) != {"summary", "transcript", "metadata"}:
            return False
        # Recheck all same-name and all-revision identities before success or manifest repair.
        for kind, item in matched.items():
            parent = self.source_folder_id if kind == "summary" else transcript_folder
            verified = self._plan_artifact(parent, item.get("name", ""), video_id, kind)
            if not verified or verified.get("id") != item.get("id"):
                raise DriveUploadError("ambiguous existing artifact identity")
        expected_transcript_md5 = hashlib.md5(transcript).hexdigest()
        try:
            readbacks = {kind: self._drive.files().get(
                fileId=item["id"], fields="id,name,mimeType,parents,size,md5Checksum,appProperties,trashed",
                supportsAllDrives=True).execute() for kind, item in matched.items()}
            for kind, meta in readbacks.items():
                parent = self.source_folder_id if kind == "summary" else transcript_folder
                props = meta.get("appProperties", {})
                expected_mime = "application/json" if kind == "metadata" else "text/markdown"
                if (meta.get("id") != matched[kind].get("id") or meta.get("trashed") is True or
                        meta.get("parents") != [parent] or meta.get("mimeType") != expected_mime or
                        meta.get("name") != matched[kind].get("name") or
                        int(meta.get("size", -1)) < 0 or
                        not re.fullmatch(r"[0-9a-f]{32}", str(meta.get("md5Checksum", ""))) or
                        props.get("p03_video_id") != video_id or
                        props.get("p03_kind") != kind or
                        props.get("p03_input_revision") != input_revision):
                    return False
            transcript_meta = readbacks["transcript"]
            if (int(transcript_meta["size"]) != len(transcript) or
                    transcript_meta["md5Checksum"] != expected_transcript_md5):
                return False
            # Metadata records the summary and transcript digests, which bind the
            # summary bytes to this exact input revision.
            metadata_content = self._drive.files().get_media(fileId=matched["metadata"]["id"]).execute()
            if isinstance(metadata_content, str):
                metadata_content = metadata_content.encode("utf-8")
            metadata_meta = readbacks["metadata"]
            if (len(metadata_content) != int(metadata_meta["size"]) or
                    hashlib.md5(metadata_content).hexdigest() != metadata_meta["md5Checksum"]):
                return False
            metadata = json.loads(metadata_content.decode("utf-8"))
            summary_meta = readbacks["summary"]
            if (int(summary_meta["size"]) <= 0 or
                    metadata.get("video_id") != video_id or
                    metadata.get("transcript_sha256") != input_revision or
                    not re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("summary_sha256", ""))) or
                    int(summary_meta["size"]) <= 0):
                return False
            # Drive's md5 is an independently read back checksum; metadata stores
            # SHA-256. Fetch the summary bytes to compare both representations.
            summary_content = self._drive.files().get_media(fileId=matched["summary"]["id"]).execute()
            if isinstance(summary_content, str):
                summary_content = summary_content.encode("utf-8")
            verified = (_sha(summary_content) == metadata["summary_sha256"] and
                        hashlib.md5(summary_content).hexdigest() == summary_meta["md5Checksum"] and
                        len(summary_content) == int(summary_meta["size"]))
        except Exception:
            return False
        if not verified:
            return False
        try:
            self._merge_manifest_summary(
                summary_name=str(summary_meta.get("name") or ""),
                summary=summary_content,
                video_id=video_id,
                drive_file_id=str(summary_meta.get("id") or ""),
                recovered=True,
            )
        except Exception as exc:
            if isinstance(exc, DriveUploadError):
                raise
            raise DriveUploadError(f"canonical manifest repair failed: {type(exc).__name__}") from exc
        return True
