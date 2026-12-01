"""Identity headers, the admin rule and the settings that go with them."""

import pytest
from flask import g

from app.config import Config
from tests.conftest import CLIENT_HEADERS, KEY, as_company

def _seen_identity(app):
    """Run one request and capture g.identity from a teardown."""
    seen = {}

    @app.teardown_request
    def grab(exc):
        seen['identity'] = g.get('identity')

    return seen


def test_trust_off_ignores_identity_headers(app, client):
    seen = _seen_identity(app)
    r = client.get('/api/simulation/list', headers=as_company())
    assert r.status_code == 200
    assert seen['identity'] is None


def test_trust_on_without_identity_is_401(trusted, client):
    r = client.get('/api/simulation/list', headers=CLIENT_HEADERS)
    assert r.status_code == 401
    assert r.get_json() == {'success': False, 'error': 'Not signed in'}


def test_trust_on_with_identity_passes(trusted, client):
    r = client.get('/api/simulation/list', headers=as_company('co_a'))
    assert r.status_code == 200


def test_half_identity_is_401(trusted, client):
    r = client.get('/api/simulation/list',
                   headers={**CLIENT_HEADERS, 'X-SimSend-Company': 'co_a'})
    assert r.status_code == 401


def test_bad_company_id_is_401(trusted, client):
    r = client.get('/api/simulation/list', headers=as_company('../x'))
    assert r.status_code == 401


def test_admin_from_loopback_without_identity(trusted, app, client):
    seen = _seen_identity(app)
    r = client.get('/api/simulation/list',
                   headers={**CLIENT_HEADERS, 'X-Admin-Key': KEY},
                   environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert r.status_code == 200
    assert seen['identity'].admin is True


def test_admin_key_from_elsewhere_is_401(trusted, client):
    r = client.get('/api/simulation/list',
                   headers={**CLIENT_HEADERS, 'X-Admin-Key': KEY},
                   environ_base={'REMOTE_ADDR': '172.17.0.1'})
    assert r.status_code == 401


def test_admin_key_with_identity_is_a_user(trusted, app, client):
    seen = _seen_identity(app)
    r = client.get('/api/simulation/list',
                   headers={**as_company('co_a'), 'X-Admin-Key': KEY},
                   environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert r.status_code == 200
    assert seen['identity'].admin is False
    assert seen['identity'].company == 'co_a'


def test_health_is_open(trusted, client):
    assert client.get('/health').status_code == 200


def test_user_scoped(trusted, app):
    from app.utils.identity import user_scoped
    with app.test_request_context('/api/x', headers=as_company()):
        g.identity = None
        assert user_scoped() is False
        from app.utils.identity import Identity
        g.identity = Identity('u', 'co_a', False)
        assert user_scoped() is True
        g.identity = Identity(None, None, True)
        assert user_scoped() is False


def test_project_round_trips_company_and_stages(data_dirs):
    from app.models.project import ProjectManager
    p = ProjectManager.create_project('n', company_id='co_a')
    again = ProjectManager.get_project(p.project_id)
    assert again.company_id == 'co_a'
    assert again.run_stages == []


def test_task_is_stamped_with_company(trusted, app, data_dirs):
    from app.models.task import TaskManager
    from app.utils.identity import Identity
    tm = TaskManager()
    with app.test_request_context('/api/x'):
        g.identity = Identity('u', 'co_a', False)
        tid = tm.create_task('x')
    assert tm.get_task(tid).metadata['company_id'] == 'co_a'
    tid2 = tm.create_task('x')
    assert tm.get_task(tid2).metadata['company_id'] is None


def test_short_internal_secret_is_a_config_error(monkeypatch):
    monkeypatch.setattr(Config, 'INTERNAL_SECRET', 'short')
    assert 'SIMSEND_INTERNAL_SECRET must be at least 32 characters' in Config.validate()
    monkeypatch.setattr(Config, 'INTERNAL_SECRET', '')
    assert not any('INTERNAL_SECRET' in e for e in Config.validate())


def test_trust_on_options_without_identity_is_401(trusted, client):
    r = client.options('/api/simulation/list')
    assert r.status_code == 401


def test_id_with_trailing_newline_is_invalid():
    from app.utils.identity import _valid_id
    assert _valid_id('co_a') is True
    assert _valid_id('co_a\n') is False


def test_company_with_trailing_newline_is_401(trusted, app):
    with app.test_request_context('/api/simulation/list', method='GET',
                                  headers={'X-SimSend-User': 'u_1', 'X-SimSend-Company': 'co_a'}):
        from flask import request
        request.environ['HTTP_X_SIMSEND_COMPANY'] = 'co_a\n'
        from app.utils.identity import resolve_identity
        resp = resolve_identity()
    assert resp[1] == 401


def test_wrong_admin_key_from_loopback_is_401(trusted, client):
    r = client.get('/api/simulation/list',
                   headers={**CLIENT_HEADERS, 'X-Admin-Key': 'x' * 32},
                   environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert r.status_code == 401
    assert r.get_json() == {'success': False, 'error': 'Not signed in'}


def test_safe_id_rejects_trailing_newline():
    from app.utils.validation import is_safe_id
    assert is_safe_id('sim_abc') is True
    assert is_safe_id('sim_abc\n') is False
