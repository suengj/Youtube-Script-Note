"""Post-batch sync for desktop and Drive API backends."""

import hashlib


def run_post_batch_drive_sync(backend, uploads, sink_factory, legacy_sync, log):
    if backend != "api":
        result = legacy_sync()
        if result.errors:
            log.warning(
                "Drive YT_summary sync failed (non-fatal): %s",
                "; ".join(result.error_messages) or result.as_dict(),
            )
        else:
            log.info(
                "Drive YT_summary sync OK: created=%s updated=%s skipped=%s",
                result.created, result.updated, result.skipped,
            )
        return {"status": "legacy", "errors": result.errors}

    log.info("legacy local sync skipped (backend=api)")
    if not uploads:
        log.info("Drive YT_summary api verify: no uploads this run (nothing to verify)")
        return {"status": "api_none", "verified": 0, "mismatched": 0, "errors": 0}

    verified = mismatched = errors = 0
    files = []
    try:
        sink = sink_factory()
    except Exception:
        errors = 1
    else:
        for file_id, _name, local_bytes in uploads:
            try:
                local_hash = hashlib.sha256(local_bytes).hexdigest()
                remote_hash = hashlib.sha256(sink.download_bytes(file_id)).hexdigest()
                if local_hash != remote_hash:
                    mismatched += 1
                else:
                    verified += 1
                    if len(files) < 3:
                        files.append(f"{file_id}:{local_hash[:12]}")
            except Exception:
                errors += 1
    if mismatched or errors:
        log.warning("Drive YT_summary sync UNVERIFIED (non-fatal): mismatched=%s errors=%s",
                    mismatched, errors)
        status = "api_unverified"
    else:
        log.info("Drive YT_summary sync OK: backend=api verified=%s sha256=match files=%s",
                 verified, ",".join(files))
        status = "api_verified"
    return {"status": status, "verified": verified, "mismatched": mismatched, "errors": errors}
