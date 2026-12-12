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
    return {'id': fid, 'name': name, 'mimeType': 'application/json' if kind == 'metadata' else 'text/markdown', 'parents': [parent],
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
        {'id': 'manifest', 'name': 'manifest.yaml', 'mimeType': 'text/yaml', 'parents': ['root']},
        {'id': 'index', 'name': 'classification-index.json', 'mimeType': 'application/json', 'parents': ['root']},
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


@pytest.mark.parametrize('export,parent,contents', [
    (None, 'parent', None), ('', None, None), ('  ', 'parent', None), ('FILE', 'parent', 'null'),
])
def test_incomplete_binding_configuration_refused_before_client(export, parent, contents, tmp_path, monkeypatch):
    monkeypatch.delenv('P03_BINDING_EXPORT', raising=False)
    monkeypatch.delenv('P03_BINDING_ROOT_PARENT_ID', raising=False)
    if export == 'FILE':
        file = tmp_path / 'binding.json'
        file.write_text(contents)
        export = str(file)
    if export is not None:
        monkeypatch.setenv('P03_BINDING_EXPORT', export)
    if parent is not None:
        monkeypatch.setenv('P03_BINDING_ROOT_PARENT_ID', parent)
    monkeypatch.setattr(DriveApiSink, '_build_service', lambda: pytest.fail('client built before validation'))
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
        DriveApiSink()


@pytest.mark.parametrize('response', [{}, {'files': None}, {'files': [None]}, {'files': [], 'incompleteSearch': 'yes'}, {'files': [], 'incompleteSearch': 0}, {'files': [], 'nextPageToken': []}])
def test_folder_list_invalid_never_creates(response):
    for method in ('_transcripts_folder', '_state_backup_folder'):
        sink = DriveApiSink(Drive({None: response}))
        sink._binding = {'transcripts_id': 'expected'}
        with pytest.raises(DriveUploadError):
            getattr(sink, method)()


def test_bound_missing_state_backup_refuses_create():
    sink = DriveApiSink(Drive({None: {'files': []}}))
    sink._binding = {'transcripts_id': 'expected'}
    with pytest.raises(DriveUploadError, match='bound state-backup'):
        sink._state_backup_folder()


def test_same_name_untagged_legacy_refused():
    legacy = child('legacy', 'wanted-abcdefghijk.md')
    legacy.pop('appProperties')
    with pytest.raises(DriveUploadError, match='legacy'):
        DriveApiSink(Drive({None: {'files': [legacy]}}))._find('source', legacy['name'], 'abcdefghijk', 'summary')


def _api_fixture(monkeypatch):
    import sys
    from test_sue1299_captions_drive import _FakeDrive, _install_fake_media
    _install_fake_media(lambda key, value: monkeypatch.setitem(sys.modules, key, value))
    monkeypatch.setattr('drive_api_sink.time.sleep', lambda _: None)
    return _FakeDrive()


def _upload_args():
    return dict(summary_name='title_abcdefghijk.md', summary=b'summary', transcript=b'transcript',
                metadata={'provider': 'fake'}, video_id='abcdefghijk')


def test_identical_video_retry_does_not_update_or_change_metadata(monkeypatch):
    drive = _api_fixture(monkeypatch)
    sink = DriveApiSink(drive)
    first = sink.upload_video(**_upload_args())
    existing = dict(drive.items[first['metadata']['id']])
    calls = []
    orig = drive.update
    def update(**kwargs):
        calls.append(kwargs['fileId'])
        return orig(**kwargs)
    drive.update = update
    second = sink.upload_video(**_upload_args())
    assert not calls
    assert second['summary']['id'] == first['summary']['id']
    assert drive.items[first['metadata']['id']]['data'] == existing['data']


def test_duplicate_transcript_refused_before_any_video_write(monkeypatch):
    drive = _api_fixture(monkeypatch)
    for fid in ('one', 'two'):
        drive.items[fid] = child(fid, fid + '.md', kind='transcript', parent='transcripts-folder')
    with pytest.raises(DriveUploadError, match='ambiguous'):
        DriveApiSink(drive).upload_video(**_upload_args())
    assert not any(x.get('appProperties', {}).get('p03_kind') == 'summary' for x in drive.items.values())


def test_lost_create_with_stale_lookup_never_creates_twice(monkeypatch):
    drive = _api_fixture(monkeypatch)
    created = []
    original_create, original_list = drive.create, drive.list
    def create(**kwargs):
        request = original_create(**kwargs)
        def lost():
            result = request.execute()
            created.append(result['id'])
            raise OSError('lost response')
        return type('R', (), {'execute': lambda self: lost()})()
    def stale(**kwargs):
        if created:
            return Request({'files': []})
        return original_list(**kwargs)
    drive.create, drive.list = create, stale
    with pytest.raises(DriveUploadError, match='uncertain create'):
        DriveApiSink(drive).upload_video(**_upload_args())
    assert len(created) == 1


def test_wrong_mime_and_update_returned_id_refused(monkeypatch):
    drive = _api_fixture(monkeypatch)
    sink = DriveApiSink(drive)
    first = sink.upload_video(**_upload_args())
    fid = first['summary']['id']
    drive.items[fid]['mimeType'] = 'application/octet-stream'
    with pytest.raises(DriveUploadError, match='MIME'):
        sink.upload_video(**_upload_args())
    drive.items[fid]['mimeType'] = 'text/markdown'
    original = drive.update
    def wrong(**kwargs):
        request = original(**kwargs)
        def update():
            request.execute()
            return {'id': 'wrong'}
        return type('R', (), {'execute': lambda self: update()})()
    drive.update = wrong
    args = {**_upload_args(), 'summary': b'changed'}
    with pytest.raises(DriveUploadError, match='incorrect ID'):
        sink.upload_video(**args)


def test_bound_backup_entry_refuses_missing_destination_before_writes(monkeypatch):
    import p03_state_backup as backup
    sink = DriveApiSink(Drive({None: {'files': []}}))
    sink._binding = {'transcripts_id': 'expected'}
    monkeypatch.setattr(backup, 'build_archive', lambda *_: ('unused.tar.gz', b'archive'))
    monkeypatch.setattr(backup, 'validate_archive', lambda *_: None)
    with pytest.raises(DriveUploadError, match='bound state-backup'):
        backup.backup_state(sink, 'unused', 'unused')
