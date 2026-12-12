"""Offline collision and rollback fixtures for the P03 API writer."""
import pytest
from drive_api_sink import DriveApiSink, DriveUploadError


class Request:
    def __init__(self, result):
        self.result = result
    def execute(self):
        return self.result


class Drive:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
    def files(self):
        return self
    def list(self, **kwargs):
        self.calls.append(kwargs)
        return Request(self.pages.get(kwargs.get('pageToken'), {'files': []}))


def child(fid, name, video='abcdefghijk', kind='summary', parent='source'):
    return {'id': fid, 'name': name, 'parents': [parent],
            'appProperties': {'p03_video_id': video, 'p03_kind': kind}}


def test_canary_reuses_identity_after_rename_and_paginates():
    old = child('old-id', 'old-abcdefghijk.md')
    drive = Drive({None: {'files': [], 'nextPageToken': 'next'}, 'next': {'files': [old]}})
    assert DriveApiSink(drive)._find('source', 'new-abcdefghijk.md', 'abcdefghijk', 'summary') == old
    assert drive.calls[1]['pageToken'] == 'next'


def test_rollback_reuses_original_id():
    original = child('old-id', 'original-abcdefghijk.md')
    sink = DriveApiSink(Drive({None: {'files': [original]}}))
    assert sink._find('source', original['name'], 'abcdefghijk', 'summary')['id'] == 'old-id'


@pytest.mark.parametrize('entries', [
    [child('one', 'a.md'), child('two', 'b.md')],
    [child('one', 'a.md'), child('two', 'wanted-abcdefghijk.md', video='other')],
    [child('one', 'wanted-abcdefghijk.md', video='other')],
    [child('one', 'wanted-abcdefghijk.md', parent='wrong')],
])
def test_ambiguous_or_wrong_parent_refused(entries):
    sink = DriveApiSink(Drive({None: {'files': entries}}))
    with pytest.raises(DriveUploadError):
        sink._find('source', 'wanted-abcdefghijk.md', 'abcdefghijk', 'summary')


def test_repeated_page_refused():
    sink = DriveApiSink(Drive({None: {'files': [], 'nextPageToken': 'x'},
                               'x': {'files': [], 'nextPageToken': 'x'}}))
    with pytest.raises(DriveUploadError):
        sink._find('source', 'wanted-abcdefghijk.md', 'abcdefghijk', 'summary')


def test_incomplete_search_refused():
    sink = DriveApiSink(Drive({None: {'files': [], 'incompleteSearch': True}}))
    with pytest.raises(DriveUploadError):
        sink._find('source', 'wanted-abcdefghijk.md', 'abcdefghijk', 'summary')


def test_lost_create_response_requeries_and_reuses_id(monkeypatch):
    from test_sue1299_captions_drive import _FakeDrive, _install_fake_media
    import sys
    _install_fake_media(lambda key, value: monkeypatch.setitem(sys.modules, key, value))
    monkeypatch.setattr('drive_api_sink.time.sleep', lambda _: None)
    drive = _FakeDrive()
    original_create = drive.create
    calls = []
    def uncertain_create(**kwargs):
        request = original_create(**kwargs)
        def execute():
            result = request.execute()
            calls.append(result['id'])
            raise OSError('response lost')
        class Uncertain:
            pass
        result = Uncertain()
        result.execute = execute
        return result
    drive.create = uncertain_create
    result = DriveApiSink(drive)._upload('source', 'wanted-abcdefghijk.md', b'data',
                                         'abcdefghijk', 'summary', 'text/markdown', 'rev')
    assert calls == [result['id']]
    assert sum(item.get('name') == 'wanted-abcdefghijk.md' for item in drive.items.values()) == 1


def test_bound_transcripts_missing_refuses_create():
    sink = DriveApiSink(Drive({None: {'files': []}}))
    sink._binding = {'transcripts_id': 'expected'}
    with pytest.raises(DriveUploadError, match='bound transcripts missing'):
        sink._transcripts_folder()


def test_bound_locator_checks_identity_and_parent():
    binding = {'version': 'p0-v1', 'binding_id': 'p03-sources', 'root_id': 'root',
               'source_id': 'source', 'transcripts_id': 'transcripts',
               'manifest_id': 'manifest', 'index_id': 'index'}
    folder = 'application/vnd.google-apps.folder'
    records = [
        {'id': 'root', 'name': 'YT_summary', 'parents': ['pjt'], 'mimeType': folder},
        {'id': 'source', 'name': 'source', 'parents': ['root'], 'mimeType': folder},
        {'id': 'transcripts', 'name': 'transcripts', 'parents': ['root'], 'mimeType': folder},
        {'id': 'manifest', 'name': 'manifest.yaml', 'parents': ['root']},
        {'id': 'index', 'name': 'classification-index.json', 'parents': ['root']},
    ]
    class BoundDrive:
        def files(self): return self
        def get(self, fileId, **kwargs):
            return Request(next(item for item in records if item['id'] == fileId))
        def list(self, q, **kwargs):
            parent = q.split("'", 2)[1]
            name = q.split("name='", 1)[1].split("'", 1)[0]
            return Request({'files': [item for item in records if item['parents'] == [parent] and item['name'] == name]})
    import os
    from unittest.mock import patch
    with patch.dict(os.environ, {'P03_MANIFEST_FILE_ID': 'manifest'}, clear=False):
        DriveApiSink(BoundDrive(), source_folder_id='source', summary_folder_id='root',
                     binding=binding, root_parent_id='pjt')
        records[1]['parents'] = ['wrong']
        with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
            DriveApiSink(BoundDrive(), source_folder_id='source', summary_folder_id='root',
                         binding=binding, root_parent_id='pjt')


def test_mac_root_requires_explicit_unambiguous_path(tmp_path, monkeypatch):
    from scripts.drive_yt_summary.config import discover_yt_summary_root, load_config, DriveSyncConfigError
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    monkeypatch.delenv('P03_DRIVE_SYNC_ROOT', raising=False)
    assert discover_yt_summary_root() is None
    monkeypatch.setenv('P03_DRIVE_SYNC_ROOT', str(a))
    assert discover_yt_summary_root() == a
    with pytest.raises(DriveSyncConfigError):
        load_config(str(tmp_path), str(tmp_path), str(tmp_path), sync_root=str(b))
    monkeypatch.setenv('P03_DRIVE_SYNC_ROOT', 'relative')
    assert discover_yt_summary_root() is None
