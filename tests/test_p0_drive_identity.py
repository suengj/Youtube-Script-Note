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


def test_bound_transcripts_returns_id_without_listing():
    drive = Drive({None: {'files': []}})
    sink = DriveApiSink(drive)
    sink._binding = {'transcripts_id': 'expected'}
    assert sink._transcripts_folder() == 'expected'
    assert drive.calls == []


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
    ('', None, None), ('  ', 'parent', None), ('FILE', 'parent', 'null'),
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
        with pytest.raises(DriveUploadError):
            getattr(sink, method)()


def test_bound_missing_state_backup_refuses_create():
    sink = DriveApiSink(Drive({None: {'files': []}}))
    sink._binding = {'transcripts_id': 'expected'}
    with pytest.raises(DriveUploadError, match='bound backup ID'):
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


def _bound_api_fixture(monkeypatch):
    from drive_api_sink import SOURCE_FOLDER_ID, SUMMARY_FOLDER_ID, MANIFEST_FILE_ID
    drive = _api_fixture(monkeypatch)
    folder = 'application/vnd.google-apps.folder'
    for fid in (SOURCE_FOLDER_ID, SUMMARY_FOLDER_ID):
        drive.items[fid] = {'id': fid, 'mimeType': folder}
    drive.items['index'] = {'id': 'index', 'mimeType': 'application/json'}
    binding = {'version': 'p0-v2', 'binding_id': 'p03-sources', 'root_name': 'YouTube',
               'root_id': SUMMARY_FOLDER_ID, 'source_id': SOURCE_FOLDER_ID,
               'transcripts_id': 'transcripts-folder', 'manifest_id': MANIFEST_FILE_ID, 'index_id': 'index'}
    return drive, binding


def test_binding_snapshot_keeps_original_transcripts_destination(monkeypatch):
    drive, binding = _bound_api_fixture(monkeypatch)
    sink = DriveApiSink(drive, binding=binding)
    binding['transcripts_id'] = 'replacement'
    result = sink.upload_video(**_upload_args())
    assert result['transcripts_folder_id'] == 'transcripts-folder'
    assert drive.items[result['transcript']['id']]['parents'] == ['transcripts-folder']


@pytest.mark.parametrize('failure', ['trashed', 'wrong_id', 'wrong_type', 'missing'])
def test_bound_transcripts_rechecked_before_any_write(failure, monkeypatch):
    drive, binding = _bound_api_fixture(monkeypatch)
    sink = DriveApiSink(drive, binding=binding)
    if failure == 'trashed':
        drive.items['transcripts-folder']['trashed'] = True
    elif failure == 'wrong_id':
        drive.items['transcripts-folder']['id'] = 'wrong'
    elif failure == 'wrong_type':
        drive.items['transcripts-folder']['mimeType'] = 'text/plain'
    else:
        del drive.items['transcripts-folder']
    writes = []
    drive.create = lambda **kwargs: writes.append(('create', kwargs))
    drive.update = lambda **kwargs: writes.append(('update', kwargs))
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED: bound transcripts unavailable'):
        sink.upload_video(**_upload_args())
    assert writes == []


def test_upload_preserves_renamed_manifest(monkeypatch):
    from drive_api_sink import MANIFEST_FILE_ID
    drive = _api_fixture(monkeypatch)
    drive.items[MANIFEST_FILE_ID]['name'] = 'renamed.yaml'
    updates = []
    original_update = drive.update
    def capture(**kwargs):
        if kwargs['fileId'] == MANIFEST_FILE_ID:
            updates.append(kwargs.get('body') or {})
        return original_update(**kwargs)
    drive.update = capture
    DriveApiSink(drive).upload_video(**_upload_args())
    assert updates and all('name' not in body for body in updates)
    assert drive.items[MANIFEST_FILE_ID]['name'] == 'renamed.yaml'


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
    with pytest.raises(DriveUploadError, match='bound backup ID'):
        backup.backup_state(sink, 'unused', 'unused')


def test_lost_create_remains_fenced_across_new_sink_with_stale_list(monkeypatch):
    drive = _api_fixture(monkeypatch)
    original_create, original_list = drive.create, drive.list
    created = []
    def uncertain(**kwargs):
        request = original_create(**kwargs)
        def execute():
            created.append(request.execute()['id'])
            raise OSError('lost create response')
        return type('R', (), {'execute': lambda self: execute()})()
    def stale(**kwargs):
        if created and "name='transcripts'" not in kwargs.get('q', ''):
            return Request({'files': []})
        return original_list(**kwargs)
    drive.create, drive.list = uncertain, stale
    with pytest.raises(DriveUploadError):
        DriveApiSink(drive).upload_video(**_upload_args())
    with pytest.raises(DriveUploadError, match='operator reconciliation'):
        DriveApiSink(drive).upload_video(**_upload_args())
    assert len(created) == 1


@pytest.mark.parametrize('duplicate_kind', ['untagged_name', 'other_revision'])
def test_already_uploaded_refuses_duplicates_before_manifest_repair(duplicate_kind, monkeypatch):
    drive = _api_fixture(monkeypatch)
    sink = DriveApiSink(drive)
    result = sink.upload_video(**_upload_args())
    original = drive.items[result['summary']['id']]
    duplicate = dict(original)
    duplicate['id'] = 'duplicate'
    duplicate['appProperties'] = dict(original['appProperties'])
    if duplicate_kind == 'untagged_name':
        duplicate['appProperties'] = {}
    else:
        duplicate['name'] = 'other_abcdefghijk.md'
        duplicate['appProperties']['p03_input_revision'] = 'different'
    drive.items['duplicate'] = duplicate
    monkeypatch.setattr(sink, '_merge_manifest_summary', lambda **kwargs: pytest.fail('manifest repair on ambiguity'))
    with pytest.raises(DriveUploadError, match='ambiguous'):
        sink.already_uploaded(video_id='abcdefghijk', transcript=b'transcript')


def test_bound_backup_same_name_replacement_refused_at_entry(monkeypatch):
    import p03_state_backup as backup
    replacement = {'id': 'replacement', 'name': 'state-backup', 'parents': ['root'],
                   'mimeType': 'application/vnd.google-apps.folder'}
    sink = DriveApiSink(Drive({None: {'files': [replacement]}}), summary_folder_id='root')
    sink._binding = {'transcripts_id': 'expected'}
    monkeypatch.setattr(backup, 'build_archive', lambda *_: ('unused.tar.gz', b'archive'))
    monkeypatch.setattr(backup, 'validate_archive', lambda *_: None)
    with pytest.raises(DriveUploadError, match='bound backup ID'):
        backup.backup_state(sink, 'unused', 'unused')


@pytest.mark.parametrize('payload', [b'', b'null', b'{', b'{"version":1,"version":1}'])
def test_invalid_existing_journal_refuses(payload, monkeypatch):
    from drive_api_sink import _creation_journal, _sha
    import json, os
    from pathlib import Path
    root = Path(os.environ['P03_CREATE_JOURNAL_DIR'])
    root.mkdir()
    key = _sha(json.dumps(['source', 'abcdefghijk', 'summary'], separators=(',', ':')).encode())
    (root / (key + '.json')).write_bytes(payload)
    with pytest.raises(DriveUploadError, match='invalid creation journal'):
        with _creation_journal('source', 'abcdefghijk', 'summary'):
            pass


def test_failed_atomic_resolution_preserves_pending(monkeypatch):
    import drive_api_sink
    with drive_api_sink._creation_journal('source', 'abcdefghijk', 'summary') as journal:
        journal.save('pending')
        with monkeypatch.context() as patch:
            patch.setattr(drive_api_sink.os, 'replace', lambda *_: (_ for _ in ()).throw(OSError('crash')))
            with pytest.raises(OSError):
                journal.save('resolved', 'one')
    with drive_api_sink._creation_journal('source', 'abcdefghijk', 'summary') as journal:
        assert journal.value == {'version': 1, 'state': 'pending', 'id': ''}


def test_known_id_trashed_refused_even_when_search_stale(monkeypatch):
    drive = _api_fixture(monkeypatch)
    result = DriveApiSink(drive).upload_video(**_upload_args())
    drive.items[result['summary']['id']]['trashed'] = True
    with pytest.raises(DriveUploadError, match='journal identity'):
        DriveApiSink(drive).upload_video(**_upload_args())


def test_pending_journal_visible_to_fresh_process():
    import subprocess, sys
    from drive_api_sink import _creation_journal
    with _creation_journal('source', 'abcdefghijk', 'summary') as journal:
        journal.save('pending')
    code = ("from drive_api_sink import _creation_journal; "
            "c=_creation_journal('source','abcdefghijk','summary'); "
            "j=c.__enter__(); print(j.value['state']); c.__exit__(None,None,None)")
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == 'pending'


def test_fallback_id_mismatch_after_successful_preflight_never_mutates(monkeypatch):
    import hashlib
    from drive_api_sink import SOURCE_FOLDER_ID
    drive = _api_fixture(monkeypatch)
    sink = DriveApiSink(drive)
    first = sink.upload_video(**_upload_args())
    known_id = first['summary']['id']
    original = dict(drive.items[known_id])
    alternate = dict(original)
    alternate.update({'id': 'alternate', 'data': b'untouched', 'size': '9',
                      'md5Checksum': hashlib.md5(b'untouched').hexdigest()})
    drive.items['alternate'] = alternate
    original_get, original_list, original_update = drive.get, drive.list, drive.update
    counts, updates = [], []
    def stale(**kwargs):
        if f"'{SOURCE_FOLDER_ID}' in parents" in kwargs.get('q', ''):
            return Request({'files': []})
        return original_list(**kwargs)
    def changing_get(fileId, **kwargs):
        if fileId == known_id:
            counts.append(fileId)
            if len(counts) == 2:
                return Request(dict(alternate))
        return original_get(fileId=fileId, **kwargs)
    def capture_update(**kwargs):
        updates.append(kwargs['fileId'])
        return original_update(**kwargs)
    drive.list, drive.get, drive.update = stale, changing_get, capture_update
    with pytest.raises(DriveUploadError, match='incorrect ID'):
        sink.upload_video(**{**_upload_args(), 'summary': b'changed'})
    assert len(counts) == 2  # first fallback passed preflight; second returned the wrong ID
    assert not updates
    assert drive.items[known_id]['data'] == original['data']
    assert drive.items['alternate']['data'] == b'untouched'


@pytest.mark.parametrize('kind', ['summary', 'transcript', 'metadata'])
def test_fresh_video_runner_pending_journal_refuses_before_generation(kind, tmp_path, monkeypatch):
    import types
    import pandas as pd
    import main
    from drive_api_sink import SOURCE_FOLDER_ID, _creation_journal
    drive = _api_fixture(monkeypatch)
    sink = DriveApiSink(drive)
    parent = SOURCE_FOLDER_ID if kind == 'summary' else 'transcripts-folder'
    with _creation_journal(parent, 'abcdefghijk', kind) as journal:
        journal.save('pending')
    root = tmp_path / 'fresh'
    root.mkdir()
    for name in ('audio', 'full', 'smm', 'md', 'logs', 'hf'):
        (root / name).mkdir()
    calls = []
    def download(**kwargs):
        subs_dir = __import__('pathlib').Path(kwargs['config']['JOB_SUBS_DIR'])
        subs_dir.mkdir(parents=True, exist_ok=True)
        subs = subs_dir / 'abcdefghijk.en.vtt'
        subs.write_text('WEBVTT\n\n00:00:00.000 --> 00:00:01.000\ncaption text\n')
        return (None, 'title', 'abcdefghijk', 0, '', '', str(subs), 'auto', 'en', 'channel', '20240101')
    monkeypatch.setenv('P03_DRIVE_BACKEND', 'api')
    monkeypatch.setenv('P03_REPO_COMMIT', 'synthetic-test-revision')
    monkeypatch.setattr(main.stt, 'extract_youtube_id', lambda *_: 'abcdefghijk')
    monkeypatch.setattr(main.stt, 'clear_last_ytdlp_failure', lambda: None)
    monkeypatch.setattr(main.stt, 'yt_downloader', download)
    monkeypatch.setattr(main.stt, 'subtitle_file_to_plain_text', lambda *_: 'caption text')
    monkeypatch.setattr(main.stt, 'sanitize_filename', lambda value, **kwargs: value)
    monkeypatch.setattr(main, '_build_transcript_cache', lambda *a, **k: types.SimpleNamespace(put=lambda *a, **k: None))
    monkeypatch.setattr(main, '_find_exact_durable_full_transcript', lambda *a, **k: None)
    monkeypatch.setattr(main, '_read_durable_full_transcript', lambda *a, **k: (None, None))
    monkeypatch.setattr(main, 'summarize_with_pipeline', lambda *a, **k: calls.append('model'))
    config = {'WORK_PATH': str(root), 'DATA_ROOT': str(root), 'USE_JOB_WORKSPACE': True,
              'TRANSCRIPT_CACHE_ENABLED': False, 'SAVE_FULL_WHEN_AUTO_SUBS': False,
              'LLM_PIPELINE_MODE': 'direct_luna', 'DRIVE_API_SINK': sink}
    args = ('https://www.youtube.com/watch?v=abcdefghijk', config, None, None, pd.DataFrame(), str(root),
            *(str(root / name) for name in ('audio', 'full', 'smm', 'md', 'logs', 'hf')))
    result = main.process_single_video(*args)
    assert result.status not in ('success', 'already_existed')
    assert 'operator reconciliation' in result.error_message
    assert not calls
    assert not list(root.glob('tmp/jobs/abcdefghijk/*generation*'))


def _transition_fixture(root_name, *, other_name=None):
    folder = 'application/vnd.google-apps.folder'
    records = [
        {'id': 'root', 'name': root_name, 'parents': ['pjt'], 'mimeType': folder},
        {'id': 'source', 'name': 'source', 'parents': ['root'], 'mimeType': folder},
        {'id': 'transcripts', 'name': 'transcripts', 'parents': ['root'], 'mimeType': folder},
        {'id': 'manifest', 'name': 'manifest.yaml', 'parents': ['root'], 'mimeType': 'text/yaml'},
        {'id': 'index', 'name': 'classification-index.json', 'parents': ['root'], 'mimeType': 'application/json'},
    ]
    if other_name:
        records.append({'id': 'other-root', 'name': other_name, 'parents': ['pjt'], 'mimeType': folder})
    class BoundDrive:
        def files(self): return self
        def get(self, fileId, **kwargs):
            return Request(next(item for item in records if item['id'] == fileId))
        def list(self, q, **kwargs):
            parent = q.split("'", 2)[1]
            name = q.split("name='", 1)[1].split("'", 1)[0]
            return Request({'files': [r for r in records if r['parents'] == [parent] and r['name'] == name]})
    return BoundDrive(), records


def _transition_binding(version):
    result = {'version': version, 'binding_id': 'p03-sources', 'root_id': 'root',
              'source_id': 'source', 'transcripts_id': 'transcripts', 'manifest_id': 'manifest', 'index_id': 'index'}
    if version == 'p0-v2':
        result['root_name'] = '01_YouTube'
    return result


@pytest.mark.parametrize('version', ['p0-v1', 'p0-v2'])
def test_binding_accepts_renamed_and_moved_resources(version, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    drive, records = _transition_fixture('YouTube', other_name='YouTube')
    records[0]['parents'] = ['different-parent']
    for record in records[1:5]:
        record['name'] = 'renamed-' + record['id']
        record['parents'] = ['different-parent']
    binding = _transition_binding(version)
    if version == 'p0-v2':
        binding['root_name'] = 'any display name'
    monkeypatch.setenv('P03_BINDING_ROOT_PARENT_ID', '')
    sink = DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=binding)
    assert sink._transcripts_folder() == 'transcripts'


@pytest.mark.parametrize('field', ['root', 'source', 'transcripts', 'manifest', 'index'])
@pytest.mark.parametrize('failure', ['trashed', 'wrong_id', 'missing'])
def test_binding_rejects_invalid_metadata(field, failure, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    drive, records = _transition_fixture('YouTube')
    record = next(r for r in records if r['id'] == field)
    if failure == 'trashed':
        record['trashed'] = True
    elif failure == 'wrong_id':
        original_get = drive.get
        drive.get = lambda fileId, **kw: Request({**record, 'id': 'wrong'}) if fileId == field else original_get(fileId, **kw)
    else:
        records.remove(record)
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
        DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=_transition_binding('p0-v2'))


@pytest.mark.parametrize('field', ['root', 'source', 'transcripts'])
def test_binding_rejects_wrong_folder_type(field, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    drive, records = _transition_fixture('YouTube')
    next(r for r in records if r['id'] == field)['mimeType'] = 'text/plain'
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
        DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=_transition_binding('p0-v2'))


@pytest.mark.parametrize('mutation', [
    lambda b: b.pop('root_name'),
    lambda b: b.update(root_name=''),
    lambda b: b.update(root_name=['01_YouTube']),
    lambda b: b.update(extra='unexpected'),
    lambda b: b.update(version='p0-v1'),
    lambda b: b.update(version='p0-v3'),
    lambda b: b.update(source_id='other-source'),
    lambda b: b.update(root_id='other-root'),
    lambda b: b.update(manifest_id='other-manifest'),
    lambda b: b.update(transcripts_id='index'),
])
def test_v2_rejects_wrong_schema_name_or_existing_identity(mutation, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    binding = _transition_binding('p0-v2')
    mutation(binding)
    drive, _ = _transition_fixture('01_YouTube')
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
        DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=binding, root_parent_id='pjt',
                     binding_reference=_transition_binding('p0-v1'))


def test_v1_rejects_explicit_root_name_and_v2_export_injection(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    drive, _ = _transition_fixture('YT_summary')
    v1 = _transition_binding('p0-v1')
    v1['root_name'] = 'YT_summary'
    with pytest.raises(DriveUploadError, match='STORAGE_BINDING_UNVERIFIED'):
        DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=v1, root_parent_id='pjt')
    path = tmp_path / 'binding.json'
    path.write_text(json.dumps(_transition_binding('p0-v2')))
    monkeypatch.setenv('P03_BINDING_EXPORT', str(path))
    monkeypatch.setenv('P03_BINDING_ROOT_PARENT_ID', 'pjt')
    reference = tmp_path / 'reference.json'
    reference.write_text(json.dumps(_transition_binding('p0-v1')))
    monkeypatch.setenv('P03_BINDING_V1_REFERENCE', str(reference))
    drive, _ = _transition_fixture('01_YouTube')
    DriveApiSink(drive, source_folder_id='source', summary_folder_id='root')
    drive, _ = _transition_fixture('YT_summary')
    DriveApiSink(drive, source_folder_id='source', summary_folder_id='root')


def test_explicit_desktop_mount_supports_either_name_without_discovery_fallback(tmp_path, monkeypatch):
    from scripts.drive_yt_summary.config import discover_yt_summary_root, load_config, DriveSyncConfigError
    old, future = tmp_path / 'YT_summary', tmp_path / '01_YouTube'
    old.mkdir(); future.mkdir()
    monkeypatch.setenv('P03_DRIVE_SYNC_ROOT', str(future))
    assert discover_yt_summary_root() == future
    assert load_config(str(tmp_path), str(tmp_path), str(tmp_path)).sync_root == future
    with pytest.raises(DriveSyncConfigError):
        load_config(str(tmp_path), str(tmp_path), str(tmp_path), sync_root=str(old))
    future.rmdir()
    assert discover_yt_summary_root() is None


@pytest.mark.parametrize('field', ['root_id', 'source_id', 'transcripts_id', 'manifest_id', 'index_id'])
def test_v2_refuses_resource_id_drift_from_reviewed_v1_reference(field, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    binding = _transition_binding('p0-v2')
    binding[field] = 'replacement'
    drive, records = _transition_fixture('01_YouTube')
    # Even a convincing replacement with the correct name and parent is not the approved old ID.
    for record in records:
        if record['id'] == _transition_binding('p0-v1')[field]:
            record['id'] = 'replacement'
    with pytest.raises(DriveUploadError, match='reference mismatch'):
        DriveApiSink(drive, source_folder_id='source', summary_folder_id='root', binding=binding,
                     root_parent_id='pjt', binding_reference=_transition_binding('p0-v1'))


def test_v2_requires_complete_v1_reference_before_client(monkeypatch):
    monkeypatch.setattr(DriveApiSink, '_build_service', lambda: pytest.fail('client before reference validation'))
    reference = _transition_binding('p0-v1')
    del reference['index_id']
    with pytest.raises(DriveUploadError, match='reference mismatch'):
        DriveApiSink(binding=_transition_binding('p0-v2'), root_parent_id='pjt', binding_reference=reference)


def test_manifest_metadata_uses_id_and_checksum_not_name_or_parent(monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    class ManifestDrive:
        def files(self): return self
        def get(self, **kwargs):
            return Request({'id': 'manifest', 'name': 'renamed', 'parents': ['elsewhere'],
                            'md5Checksum': 'a' * 32})
    sink = DriveApiSink(ManifestDrive())
    assert sink._manifest_metadata()['id'] == 'manifest'


@pytest.mark.parametrize('metadata', [
    {'id': 'wrong', 'md5Checksum': 'a' * 32},
    {'id': 'manifest', 'md5Checksum': 'invalid'},
])
def test_manifest_metadata_rejects_wrong_id_or_checksum(metadata, monkeypatch):
    monkeypatch.setenv('P03_MANIFEST_FILE_ID', 'manifest')
    class ManifestDrive:
        def files(self): return self
        def get(self, **kwargs): return Request(metadata)
    with pytest.raises(DriveUploadError):
        DriveApiSink(ManifestDrive())._manifest_metadata()
