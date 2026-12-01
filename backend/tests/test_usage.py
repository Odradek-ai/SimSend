"""Monthly usage counting and GET /api/usage."""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.config import Config
from app.models.project import ProjectManager
from app.services import usage
from app.services.usage import CapReached
from tests.conftest import as_company

DEC = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def env(data_dirs, monkeypatch):
    monkeypatch.setattr(usage, '_now', lambda: DEC)
    monkeypatch.setattr(Config, 'FREE_RUNS_PER_MONTH', 2)
    monkeypatch.setattr(Config, 'FREE_QUESTIONS_PER_MONTH', 10)
    monkeypatch.setattr(Config, 'ONTOLOGY_PER_HOUR', 5)
    monkeypatch.setattr(usage, '_ontology', {})


def _project(company='co_a'):
    return ProjectManager.create_project('p', company_id=company).project_id


def _used(company='co_a'):
    return usage.snapshot(company)['runs']['used']


def test_first_build_charges_one_run():
    pid = _project()
    c = usage.charge_stage('co_a', pid, 'graph')
    assert c.new_run is True
    assert _used() == 1


def test_rest_of_the_run_is_free():
    pid = _project()
    usage.charge_stage('co_a', pid, 'graph')
    for stage in ('prepare', 'simulate', 'report'):
        assert usage.charge_stage('co_a', pid, stage).new_run is False
    assert _used() == 1


def test_repeating_a_stage_starts_a_new_run():
    pid = _project()
    for stage in ('graph', 'prepare', 'simulate'):
        usage.charge_stage('co_a', pid, stage)
    c = usage.charge_stage('co_a', pid, 'simulate')
    assert c.new_run is True
    assert _used() == 2
    assert ProjectManager.get_project(pid).run_stages == ['simulate']


def test_cap_reached(monkeypatch):
    monkeypatch.setattr(Config, 'FREE_RUNS_PER_MONTH', 1)
    usage.charge_stage('co_a', _project(), 'graph')
    with pytest.raises(CapReached) as e:
        usage.charge_stage('co_a', _project(), 'graph')
    assert e.value.cap == 'runs'
    assert e.value.resets == '2027-01-01'
    assert e.value.message


def test_new_month_resets(monkeypatch):
    monkeypatch.setattr(usage, '_now', lambda: datetime(2026, 11, 30, tzinfo=timezone.utc))
    usage.charge_stage('co_a', _project(), 'graph')
    assert _used() == 1
    monkeypatch.setattr(usage, '_now', lambda: DEC)
    assert _used() == 0


def test_refund_new_run_gives_it_back():
    pid = _project()
    c = usage.charge_stage('co_a', pid, 'graph')
    usage.refund(c)
    assert _used() == 0
    assert ProjectManager.get_project(pid).run_stages == []


def test_refund_is_idempotent():
    pid = _project()
    usage.charge_stage('co_a', pid, 'graph')
    c = usage.charge_stage('co_a', _project(), 'graph')
    usage.refund(c)
    usage.refund(c)
    assert _used() == 1


def test_refund_extra_stage():
    pid = _project()
    usage.charge_stage('co_a', pid, 'graph')
    c = usage.charge_stage('co_a', pid, 'prepare')
    assert c.new_run is False
    usage.refund(c)
    assert ProjectManager.get_project(pid).run_stages == ['graph']
    assert _used() == 1


def test_missing_project_raises_value_error():
    with pytest.raises(ValueError):
        usage.charge_stage('co_a', 'proj_nope', 'graph')
    assert _used() == 0


def test_snapshot_without_record():
    assert usage.snapshot('co_x') == {
        'runs': {'used': 0, 'free': 2},
        'questions': {'used': 0, 'free': 10},
        'resets': '2027-01-01',
    }


def test_questions():
    assert usage.charge_questions('co_a', 7) == 7
    with pytest.raises(CapReached) as e:
        usage.charge_questions('co_a', 4)
    assert e.value.cap == 'questions'
    assert usage.snapshot('co_a')['questions']['used'] == 7
    usage.charge_questions('co_a', 3)
    assert usage.snapshot('co_a')['questions']['used'] == 10
    usage.refund_questions('co_a', 4)
    assert usage.snapshot('co_a')['questions']['used'] == 6
    usage.refund_questions('co_a', 100)
    assert usage.snapshot('co_a')['questions']['used'] == 0


def test_forget():
    usage.charge_questions('co_a', 2)
    usage.forget('co_a')
    usage.forget('co_never')
    assert usage.snapshot('co_a')['questions']['used'] == 0


def test_concurrent_charges_once(monkeypatch):
    monkeypatch.setattr(Config, 'FREE_RUNS_PER_MONTH', 1)
    pid = _project()
    results = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            usage.charge_stage('co_a', pid, 'graph')
            results.append('ok')
        except CapReached:
            results.append('cap')

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count('ok') == 1
    assert results.count('cap') == 7
    assert _used() == 1


def test_ontology_window(monkeypatch):
    for _ in range(5):
        usage.allow_ontology('co_a')
    with pytest.raises(CapReached) as e:
        usage.allow_ontology('co_a')
    assert e.value.cap == 'ontology' and e.value.resets is None
    usage.allow_ontology('co_b')
    monkeypatch.setattr(usage, '_now', lambda: DEC + timedelta(hours=1, seconds=1))
    usage.allow_ontology('co_a')


def test_usage_endpoint_shape(trusted, client):
    r = client.get('/api/usage', headers=as_company('co_a'))
    assert r.status_code == 200
    assert r.headers['Cache-Control'] == 'no-store'
    body = r.get_json()
    assert body['success'] is True
    d = body['data']
    assert set(d) == {'runs', 'questions', 'resets'}
    assert set(d['runs']) == set(d['questions']) == {'used', 'free'}
    assert all(isinstance(v, int) for v in (*d['runs'].values(), *d['questions'].values()))
    assert d['resets'] == '2027-01-01'


def test_usage_endpoint_404_without_trust(client):
    r = client.get('/api/usage')
    assert r.status_code == 404
    assert r.get_json() == {'success': False, 'error': 'Not found'}


def test_usage_file_that_is_not_an_object_is_an_error(data_dirs):
    import os
    path = os.path.join(Config.UPLOAD_FOLDER, 'usage.json')
    for text in ('[1, 2]', '"x"', '{bad'):
        with open(path, 'w') as f:
            f.write(text)
        with pytest.raises(ValueError):
            usage._load()
        with pytest.raises(ValueError):
            usage.charge_questions('co_a', 1)
        with open(path) as f:
            assert f.read() == text  # never overwritten with a fresh count
