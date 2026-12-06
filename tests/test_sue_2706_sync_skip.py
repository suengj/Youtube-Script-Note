import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def run_sync(*args):
    from scripts.drive_yt_summary.api_sync import run_post_batch_drive_sync
    return run_post_batch_drive_sync(*args)


def test_api_skips_legacy_and_verifies(caplog):
    payload = b'summary'
    legacy = Mock()
    sink = SimpleNamespace(download_bytes=Mock(return_value=payload))
    logger = logging.getLogger('sue2706')
    with caplog.at_level(logging.INFO, logger=logger.name):
        uploads = [(f'file-{i}', 'summary.md', payload) for i in range(1, 5)]
        result = run_sync('api', uploads, lambda: sink, legacy, logger)
    digest = hashlib.sha256(payload).hexdigest()[:12]
    assert result['status'] == 'api_verified'
    legacy.assert_not_called()
    assert [call.args[0] for call in sink.download_bytes.call_args_list] == [
        'file-1', 'file-2', 'file-3', 'file-4']
    assert [r.message for r in caplog.records] == [
        'legacy local sync skipped (backend=api)',
        f'Drive YT_summary sync OK: backend=api verified=4 sha256=match files='
        f'file-1:{digest},file-2:{digest},file-3:{digest}',
    ]
    assert 'sync failed' not in caplog.text


@pytest.mark.parametrize('errors', [0, 1])
def test_legacy_logging(errors, caplog):
    result = SimpleNamespace(errors=errors, error_messages=['broken'], created=2, updated=3, skipped=4,
                             as_dict=lambda: {'errors': errors})
    legacy = Mock(return_value=result)
    logger = logging.getLogger('sue2706')
    with caplog.at_level(logging.INFO, logger=logger.name):
        outcome = run_sync('desktop', [], Mock(), legacy, logger)
    assert outcome['status'] == 'legacy'
    legacy.assert_called_once_with()
    expected = ('Drive YT_summary sync failed (non-fatal): broken' if errors else
                'Drive YT_summary sync OK: created=2 updated=3 skipped=4')
    assert [r.message for r in caplog.records] == [expected]


def test_mismatch_is_unverified(caplog):
    logger = logging.getLogger('sue2706')
    with caplog.at_level(logging.INFO, logger=logger.name):
        result = run_sync('api', [('id', 'name', b'local')],
                          lambda: SimpleNamespace(download_bytes=lambda _: b'different'), Mock(), logger)
    assert result['status'] == 'api_unverified'
    assert 'Drive YT_summary sync UNVERIFIED (non-fatal): mismatched=1 errors=0' in caplog.text
    assert caplog.records[-1].levelno == logging.WARNING
    assert 'sync OK' not in caplog.text


def test_empty_uploads_does_not_construct_sink(caplog):
    factory = Mock()
    logger = logging.getLogger('sue2706')
    with caplog.at_level(logging.INFO, logger=logger.name):
        result = run_sync('api', [], factory, Mock(), logger)
    assert result['status'] == 'api_none'
    factory.assert_not_called()
    assert 'Drive YT_summary api verify: no uploads this run (nothing to verify)' in caplog.text
    assert 'sync OK' not in caplog.text


@pytest.mark.parametrize('construction', [False, True])
def test_download_or_factory_error_is_unverified(construction, caplog):
    factory = Mock(side_effect=RuntimeError('failure')) if construction else Mock(
        return_value=SimpleNamespace(download_bytes=Mock(side_effect=RuntimeError('failure'))))
    logger = logging.getLogger('sue2706')
    with caplog.at_level(logging.INFO, logger=logger.name):
        result = run_sync('api', [('id', 'name', b'local')], factory, Mock(), logger)
    assert result['status'] == 'api_unverified'
    assert 'Drive YT_summary sync UNVERIFIED (non-fatal): mismatched=0 errors=1' in caplog.text
    assert caplog.records[-1].levelno == logging.WARNING
    assert 'sync OK' not in caplog.text


def test_main_uses_helper_without_direct_legacy_call():
    source = (Path(__file__).resolve().parents[1] / 'main.py').read_text(encoding='utf-8')
    assert 'run_post_batch_drive_sync(' in source
    assert 'run_sync_safe()' not in source


@pytest.mark.parametrize('payload,expected', [(b'bytes', b'bytes'), ('text', b'text')])
def test_sink_download_bytes(payload, expected):
    from drive_api_sink import DriveApiSink
    request = SimpleNamespace(execute=Mock(return_value=payload))
    files = SimpleNamespace(get_media=Mock(return_value=request))
    sink = object.__new__(DriveApiSink)
    sink._drive = SimpleNamespace(files=lambda: files)
    assert sink.download_bytes('file-id') == expected
    files.get_media.assert_called_once_with(fileId='file-id')
