"""A company can reach only its own records, through every id a request carries."""

import pytest

from app.config import Config
from tests.conftest import CLIENT_HEADERS, KEY, as_company

BODY_ID_ROUTES = {
    '/api/simulation/create', '/api/simulation/prepare',
    '/api/simulation/prepare/status', '/api/simulation/generate-profiles',
    '/api/simulation/start', '/api/simulation/stop',
    '/api/simulation/interview', '/api/simulation/interview/batch',
    '/api/simulation/interview/all', '/api/simulation/interview/history',
    '/api/simulation/env-status', '/api/simulation/close-env',
    '/api/graph/build',
    '/api/report/generate', '/api/report/generate/status', '/api/report/chat',
    '/api/report/tools/search', '/api/report/tools/statistics',
}

NO_ID_ROUTES = {
    '/api/graph/ontology/generate', '/api/graph/project/list', '/api/graph/tasks',
    '/api/simulation/list', '/api/simulation/history', '/api/report/list',
    '/api/simulation/script/<script_name>/download',
    '/api/usage',
    # Removed in a later task.
    '/api/signup', '/api/signup/list', '/api/site-config',
}

ID_ARGS = {'project_id', 'simulation_id', 'report_id', 'graph_id', 'task_id'}


@pytest.fixture
def world(data_dirs):
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager

    proj = ProjectManager.create_project('A', company_id='co_a')
    proj.graph_id = 'g_a'
    ProjectManager.save_project(proj)
    old = ProjectManager.create_project('Old')
    old.graph_id = 'g_old'
    ProjectManager.save_project(old)

    sim = SimulationManager().create_simulation(project_id=proj.project_id, graph_id='g_a')
    ReportManager.save_report(Report(
        report_id='report_a', simulation_id=sim.simulation_id, graph_id='g_a',
        simulation_requirement='req', status=ReportStatus.COMPLETED))
    task_id = TaskManager().create_task('t', metadata={'company_id': 'co_a'})
    return {'project_id': proj.project_id, 'old_project_id': old.project_id,
            'graph_id': 'g_a', 'simulation_id': sim.simulation_id,
            'report_id': 'report_a', 'task_id': task_id}


def _fill(rule, world):
    values = {
        'section_index': 0, 'entity_uuid': 'e1', 'entity_type': 'Person',
        'script_name': 'run_reddit_simulation.py',
    }
    for name in rule.arguments:
        if name in ID_ARGS:
            values[name] = world[name]
    return values


def _api_rules(app):
    return [r for r in app.url_map.iter_rules() if r.rule.startswith('/api/')]


def test_every_id_route_hides_other_companies_records(trusted, app, client, world):
    checked = 0
    for rule in _api_rules(app):
        if not (rule.arguments & ID_ARGS):
            continue
        url = ''.join(
            str(_fill(rule, world)[p]) if conv else p
            for conv, _, p in _split(rule, _fill(rule, world))
        )
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            kwargs = {'json': {}} if method in ('POST', 'PUT', 'PATCH') else {}
            r = client.open(url, method=method, headers=as_company('co_b'), **kwargs)
            assert r.status_code == 404, f'{method} {rule.rule} -> {r.status_code}'
            assert r.get_json()['error'] == 'Not found', f'{method} {rule.rule}'
            checked += 1
    assert checked >= 30


def _split(rule, values):
    """Yield (is_argument, name, text) pieces of a rule, to build a concrete URL."""
    import re
    pos = 0
    for m in re.finditer(r'<(?:[^:>]+:)?([^>]+)>', rule.rule):
        if m.start() > pos:
            yield False, None, rule.rule[pos:m.start()]
        yield True, m.group(1), m.group(1)
        pos = m.end()
    if pos < len(rule.rule):
        yield False, None, rule.rule[pos:]


def test_body_ids_are_checked(trusted, client, world):
    h = as_company('co_b')
    sim = world['simulation_id']
    posts = [
        ('/api/simulation/create', {'project_id': world['project_id'], 'graph_id': 'g_a'}),
        ('/api/simulation/generate-profiles', {'graph_id': 'g_a'}),
        ('/api/graph/build', {'project_id': world['project_id']}),
        ('/api/report/tools/search', {'graph_id': 'g_a'}),
        ('/api/report/tools/statistics', {'graph_id': 'g_a'}),
    ]
    for path in ('/api/simulation/prepare', '/api/simulation/prepare/status',
                 '/api/simulation/start', '/api/simulation/stop',
                 '/api/simulation/interview', '/api/simulation/interview/batch',
                 '/api/simulation/interview/all', '/api/simulation/interview/history',
                 '/api/simulation/env-status', '/api/simulation/close-env',
                 '/api/report/generate', '/api/report/generate/status', '/api/report/chat'):
        posts.append((path, {'simulation_id': sim}))
    for path, body in posts:
        r = client.post(path, json=body, headers=h)
        assert r.status_code == 404, path
        assert r.get_json()['error'] == 'Not found', path
    for url in (f"/api/report/list?simulation_id={sim}",
                f"/api/simulation/list?project_id={world['project_id']}"):
        r = client.get(url, headers=h)
        assert r.status_code == 404, url


def test_form_ids_are_checked(trusted, client, world):
    r = client.post('/api/graph/build', data={'project_id': world['project_id']},
                    headers=as_company('co_b'))
    assert r.status_code == 404
    assert r.get_json()['error'] == 'Not found'


def test_one_foreign_id_among_own_ids_is_enough(trusted, client, world):
    r = client.post('/api/simulation/create', headers=as_company('co_a'),
                    json={'project_id': world['project_id'],
                          'graph_id': 'g_old'})
    assert r.status_code == 404


def test_every_api_route_is_classified(app):
    for rule in _api_rules(app):
        ok = (rule.arguments & ID_ARGS) or rule.rule in BODY_ID_ROUTES \
            or rule.rule in NO_ID_ROUTES
        assert ok, f'{rule.rule} takes no known id and is not classified'


def test_ownerless_records_are_hidden_from_everyone(trusted, client, world):
    h = as_company('co_a')
    assert client.get(f"/api/graph/project/{world['old_project_id']}", headers=h).status_code == 404
    assert client.get('/api/graph/data/g_old', headers=h).status_code == 404


def test_unknown_graph_is_404_for_users(trusted, client, world):
    assert client.get('/api/graph/data/g_nowhere', headers=as_company('co_a')).status_code == 404


def test_report_with_deleted_simulation_is_hidden(trusted, client, world):
    from app.models.project import ProjectManager
    ProjectManager.delete_project(world['project_id'])
    r = client.get(f"/api/report/{world['report_id']}", headers=as_company('co_a'))
    assert r.status_code == 404


def test_owner_passes_the_gate(trusted, client, world):
    h = as_company('co_a')
    assert client.get(f"/api/graph/project/{world['project_id']}", headers=h).status_code == 200
    assert client.get(f"/api/simulation/{world['simulation_id']}", headers=h).status_code == 200


def test_admin_sees_ownerless(trusted, client, world):
    r = client.get(f"/api/graph/project/{world['old_project_id']}",
                   headers={**CLIENT_HEADERS, 'X-Admin-Key': KEY},
                   environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert r.status_code == 200


def test_trust_off_has_no_gate(client, world):
    r = client.get(f"/api/graph/project/{world['old_project_id']}", headers=CLIENT_HEADERS)
    assert r.status_code == 200


class _FakeClient:
    """Zep stand-in: one node (n_a) in graph g_a; any uuid is fetchable."""
    def __init__(self):
        self.edge_calls = 0
        self.node_calls = 0


def _reader_with_fake(monkeypatch):
    from app.services import zep_entity_reader as zr
    reader = zr.ZepEntityReader.__new__(zr.ZepEntityReader)
    reader.client = _FakeClient()
    reader._call_with_retry = lambda func, operation_name='', **kw: func()

    def get_all_nodes(graph_id):
        return [{'uuid': 'n_a', 'name': 'A', 'labels': [], 'summary': ''}] \
            if graph_id == 'g_a' else []

    def get_node_edges(uuid):
        reader.client.edge_calls += 1
        return []

    class Node:
        uuid_ = 'n_a'
        name = 'A'
        labels = []
        summary = ''
        attributes = {}

    def node_get(uuid_):
        reader.client.node_calls += 1
        return Node()

    reader.get_all_nodes = get_all_nodes
    reader.get_node_edges = get_node_edges
    reader.client.graph = type('G', (), {'node': type('N', (), {'get': staticmethod(node_get)})})()
    return reader


def test_entity_uuid_from_another_graph_is_not_found(monkeypatch):
    reader = _reader_with_fake(monkeypatch)
    assert reader.get_entity_with_context('g_b', 'n_a') is None
    assert reader.client.node_calls == 0
    assert reader.client.edge_calls == 0


def test_entity_uuid_in_its_own_graph_is_returned(monkeypatch):
    reader = _reader_with_fake(monkeypatch)
    entity = reader.get_entity_with_context('g_a', 'n_a')
    assert entity is not None and entity.uuid == 'n_a'


def _make_b(world):
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager

    proj = ProjectManager.create_project('B', company_id='co_b')
    sim = SimulationManager().create_simulation(project_id=proj.project_id, graph_id='g_b')
    ReportManager.save_report(Report(
        report_id='report_b', simulation_id=sim.simulation_id, graph_id='g_b',
        simulation_requirement='req', status=ReportStatus.COMPLETED))
    task_id = TaskManager().create_task('t', metadata={'company_id': 'co_b'})
    return {'project_id': proj.project_id, 'simulation_id': sim.simulation_id,
            'report_id': 'report_b', 'task_id': task_id}


def _ids(payload, key):
    return {row.get(key) for row in payload['data']}


def test_lists_show_only_own_records(trusted, client, world):
    b = _make_b(world)
    h = as_company('co_b')
    cases = [
        ('/api/graph/project/list', 'project_id'),
        ('/api/graph/tasks', 'task_id'),
        ('/api/simulation/list', 'simulation_id'),
        ('/api/simulation/history', 'simulation_id'),
        ('/api/report/list', 'report_id'),
    ]
    for url, key in cases:
        r = client.get(url, headers=h)
        assert r.status_code == 200, url
        payload = r.get_json()
        ids = _ids(payload, key)
        assert ids == {b[key]}, url
        assert payload['count'] == 1, url
        assert world['old_project_id'] not in ids


def test_lists_unchanged_for_admin(trusted, client, world):
    _make_b(world)
    h = {**CLIENT_HEADERS, 'X-Admin-Key': KEY}
    r = client.get('/api/graph/project/list', headers=h)
    assert r.get_json()['count'] == 3
    r = client.get('/api/simulation/list', headers=h)
    assert r.get_json()['count'] == 2
    r = client.get('/api/report/list', headers=h)
    assert r.get_json()['count'] == 2


def test_list_limit_counts_only_own(trusted, client, data_dirs):
    from app.models.project import ProjectManager
    for i in range(3):
        ProjectManager.create_project(f'a{i}', company_id='co_a')
    for i in range(60):
        ProjectManager.create_project(f'b{i}', company_id='co_b')
    r = client.get('/api/graph/project/list?limit=50', headers=as_company('co_a'))
    assert r.get_json()['count'] == 3


def test_ontology_generate_stamps_company(trusted, client, data_dirs, monkeypatch):
    import io
    from unittest.mock import patch
    from app.models.project import ProjectManager
    onto = {'entity_types': [], 'edge_types': [], 'analysis_summary': ''}
    with patch('app.api.graph.OntologyGenerator.generate', return_value=onto), \
            patch('app.api.graph.FileParser.extract_text', return_value='text'), \
            patch('app.api.graph.submit_job'):
        r = client.post(
            '/api/graph/ontology/generate',
            data={'simulation_requirement': 'req',
                  'files': (io.BytesIO(b'hello'), 'a.txt')},
            headers=as_company('co_a'), content_type='multipart/form-data')
    assert r.status_code == 202, r.get_json()
    pid = r.get_json()['data']['project_id']
    assert ProjectManager.get_project(pid).company_id == 'co_a'
