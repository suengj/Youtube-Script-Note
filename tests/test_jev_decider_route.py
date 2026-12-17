"""Offline coverage of the P03 Decider-first route and cache migration."""
import io
import json
import urllib.error

import pytest

from scripts.jev_classify import classify as cl, jev
from scripts.jev_classify.taxonomy import TOPIC_IDS


class Response:
    def __init__(self, model='perplexity/pplx-decider-v1.3-20261217'):
        self.model = model

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        answer = {'type': 'score', 'score': 2, 'confidence': .8,
                  'probabilities': {'0': 0, '1': 0, '2': 1, '3': 0, '4': 0},
                  'legend': {str(i): str(i) for i in range(5)}}
        return json.dumps({'model': self.model, 'answers': {t: answer for t in jev.SCORE_TOPICS}}).encode()


class FakeJev:
    usage = {'requests': 1, 'input_tokens': 0, 'output_tokens': 0}

    def classify_detail(self, text):
        return {t: 0 for t in TOPIC_IDS}, 'reason', {}


def test_quota_restart_day_and_transport(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret')
    monkeypatch.setenv('P03_DECIDER_DAILY_LIMIT', '2')
    now = [1797465600.0]
    sent, slept = [], []
    def opener(request, **kwargs):
        sent.append((request.full_url, json.loads(request.data)))
        return Response()
    def route():
        return jev.DeciderFirstProvider(opener=opener, clock=lambda: now[0], sleep=slept.append, jev_factory=FakeJev)
    p = route()
    index = tmp_path / 'index.json'
    assert p.classify_detail('text', index_path=index)[2]['model'] == jev.DECIDER_MODEL
    assert p.classify_detail('text', index_path=index)[2]['model'] == jev.DECIDER_MODEL
    assert slept == [3.0]
    assert route().classify_detail('text', index_path=index)[2]['model'] == jev.OVER_LIMIT_MODEL
    now[0] += 86400
    assert route().classify_detail('text', index_path=index)[2]['model'] == jev.DECIDER_MODEL
    assert sent[0][0] == jev.OR_URL
    assert sent[0][1]['provider'] == {'allow_fallbacks': False}
    assert 'models' not in sent[0][1]


def test_daily_429_and_other_error(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret')
    calls = []
    def opener(request, **kwargs):
        calls.append(1)
        raise urllib.error.HTTPError(jev.OR_URL, 429, '', {}, io.BytesIO(b'free-models-per-day'))
    p = jev.DeciderFirstProvider(opener=opener, jev_factory=FakeJev)
    path = tmp_path / 'index'
    assert p.classify_detail('x', index_path=path)[2]['fallback_reason'] == 'decider daily free limit (HTTP 429)'
    p.classify_detail('x', index_path=path)
    assert len(calls) == 1
    def other(request, **kwargs):
        raise urllib.error.URLError('unavailable')
    p = jev.DeciderFirstProvider(opener=other, jev_factory=FakeJev)
    assert p.classify_detail('x', index_path=tmp_path / 'other' / 'index')[2]['fallback_reason'].startswith('decider error')


def test_wrong_model_and_missing_key(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret')
    p = jev.DeciderFirstProvider(opener=lambda *a, **k: Response('jev-1.16.0'), jev_factory=FakeJev)
    with pytest.raises(jev.JevModelError):
        p.classify_detail('x', index_path=tmp_path / 'index')
    monkeypatch.delenv('OPENROUTER_API_KEY')
    assert p.classify_detail('x', index_path=tmp_path / 'index')[2]['fallback_reason'] == 'decider not configured'


def test_legacy_cache_and_answering_model(tmp_path, monkeypatch):
    source = tmp_path / 'note.md'
    source.write_text('---\nvid: p8rphwT9g-A\n---\ntext')
    index = tmp_path / 'index.json'
    class Legacy:
        name, model, prompt_version = 'jev', jev.JEV_MODEL, 'jev-rubric-' + jev.rubric_hash()
        def classify_detail(self, text):
            return {t: 0 for t in TOPIC_IDS}, 'reason', {}
    assert cl.classify_if_needed(source, index, provider=Legacy()).action == 'classified'
    p = jev.DeciderFirstProvider(opener=lambda *a, **k: pytest.fail('unexpected call'), jev_factory=FakeJev)
    assert cl.classify_if_needed(source, index, provider=p).action == 'cached'
    monkeypatch.delenv('OPENROUTER_API_KEY', raising=False)
    source.write_text(source.read_text() + ' changed')
    assert cl.classify_if_needed(source, index, provider=p).action == 'classified'
    entry = json.loads(index.read_text())['entries']['p8rphwT9g-A']
    assert (entry['classifier'], entry['model']) == ('jev', jev.OVER_LIMIT_MODEL)
    assert cl.classify_if_needed(source, index, provider=p).action == 'cached'


def test_rollback(monkeypatch, tmp_path):
    key = tmp_path / 'key'
    key.write_text('test')
    monkeypatch.setenv('JEV_API_KEY_FILE', str(key))
    monkeypatch.setenv('P03_CLASSIFY_ROUTE', 'jev-1.13')
    monkeypatch.setattr(cl, '_PROVIDER', None)
    assert cl.get_provider().model == jev.JEV_MODEL


def test_decider_entry_records_answering_model_and_caches(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'secret')
    source = tmp_path / 'note.md'
    source.write_text('---\nvid: p8rphwT9g-A\n---\ntext')
    index = tmp_path / 'index.json'
    calls = []
    def opener(*args, **kwargs):
        calls.append(1)
        return Response()
    p = jev.DeciderFirstProvider(opener=opener, jev_factory=FakeJev)
    assert cl.classify_if_needed(source, index, provider=p).action == 'classified'
    entry = json.loads(index.read_text())['entries']['p8rphwT9g-A']
    assert (entry['classifier'], entry['model']) == ('openrouter', jev.DECIDER_MODEL)
    assert cl.classify_if_needed(source, index, provider=p).action == 'cached'
    assert len(calls) == 1
