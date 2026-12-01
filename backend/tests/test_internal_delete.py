"""DELETE /internal/company/<id>: the platform's request to erase a company."""

import os

import pytest

from app.config import Config
from tests.test_isolation import world  # noqa: F401  (fixture)

SECRET = 's' * 32
HDR = {'X-SimSend-Internal': SECRET}


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(Config, 'INTERNAL_SECRET', SECRET)


@pytest.fixture
def zep(monkeypatch):
    """Patch the Zep builder; returns the list of deleted graph ids."""
    from app.services import graph_builder
    calls = []

    class Fake:
        def __init__(self, *a, **k):
            pass

        def delete_graph(self, graph_id):
            calls.append(graph_id)

    monkeypatch.setattr(graph_builder, 'GraphBuilderService', Fake)
    return calls


@pytest.fixture
def two(world, zep):  # noqa: F811
    """`world` (company co_a) plus a second company's full set."""
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    from app.services import usage
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager

    proj = ProjectManager.create_project('B', company_id='co_b')
    proj.graph_id = 'g_b'
    ProjectManager.save_project(proj)
    sim = SimulationManager().create_simulation(project_id=proj.project_id, graph_id='g_b')
    ReportManager.save_report(Report(
        report_id='report_b', simulation_id=sim.simulation_id, graph_id='g_b',
        simulation_requirement='req', status=ReportStatus.COMPLETED))
    tid = TaskManager().create_task('t', metadata={'company_id': 'co_b'})
    usage.charge_questions('co_a', 1)
    usage.charge_questions('co_b', 1)
    return {**world, 'b_project': proj.project_id, 'b_sim': sim.simulation_id,
            'b_task': tid}


def _delete(client, company='co_a', headers=HDR):
    return client.delete(f'/internal/company/{company}', headers=headers)


def test_wrong_secret_is_403(client):
    for h in ({}, {'X-SimSend-Internal': 'x' * 32}):
        r = _delete(client, headers=h)
        assert r.status_code == 403
        assert r.get_json() == {'success': False, 'error': 'Forbidden'}


def test_unset_secret_is_503(client, monkeypatch):
    monkeypatch.setattr(Config, 'INTERNAL_SECRET', '')
    for h in (HDR, {}):
        r = _delete(client, headers=h)
        assert r.status_code == 503
        assert r.get_json() == {'success': False,
                                'error': 'Internal deletion is not configured'}


def test_unsafe_company_id_is_400(client):
    r = client.delete('/internal/company/a.b', headers=HDR)
    assert r.status_code == 400
    assert r.get_json()['success'] is False


def test_deletes_everything_of_one_company(client, two, zep, data_dirs):
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    from app.services import usage
    from app.services.report_agent import ReportManager
    from app.services.simulation_manager import SimulationManager

    r = _delete(client)
    assert r.status_code == 204
    assert r.data == b''
    assert zep == ['g_a']

    assert ProjectManager.get_project(two['project_id']) is None
    assert not (data_dirs['simulations'] / two['simulation_id']).exists()
    assert ReportManager.get_report('report_a') is None
    assert TaskManager().get_task(two['task_id']) is None
    assert 'co_a' not in usage._load()

    assert ProjectManager.get_project(two['b_project']) is not None
    assert SimulationManager().get_simulation(two['b_sim']) is not None
    assert ReportManager.get_report('report_b') is not None
    assert TaskManager().get_task(two['b_task']) is not None
    assert 'co_b' in usage._load()
    # Ownerless records are never touched.
    assert ProjectManager.get_project(two['old_project_id']) is not None


def test_unknown_company_is_204(client, two, zep):
    assert _delete(client, 'co_nobody').status_code == 204
    assert zep == []


def test_second_delete_is_204(client, two):
    assert _delete(client).status_code == 204
    assert _delete(client).status_code == 204


def test_running_simulation_is_stopped_first(client, two, monkeypatch, data_dirs):
    from app.services.simulation_runner import SimulationRunner
    events = []
    sim = two['simulation_id']
    monkeypatch.setattr(SimulationRunner, 'get_running_simulations',
                        classmethod(lambda cls: [sim, two['b_sim']]))

    def stop(cls, sid):
        events.append(('stop', sid, (data_dirs['simulations'] / sid).exists()))
    monkeypatch.setattr(SimulationRunner, 'stop_simulation', classmethod(stop))

    assert _delete(client).status_code == 204
    assert events == [('stop', sim, True)]


def test_zep_failure_is_503_and_retry_finishes(client, two, monkeypatch, zep):
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    from app.services import graph_builder
    from app.services.report_agent import ReportManager
    from zep_cloud.core.api_error import ApiError

    class Down:
        def __init__(self, *a, **k):
            pass

        def delete_graph(self, graph_id):
            raise ApiError(status_code=500, body='boom')

    ok = graph_builder.GraphBuilderService
    monkeypatch.setattr(graph_builder, 'GraphBuilderService', Down)
    r = _delete(client)
    assert r.status_code == 503
    assert r.get_json() == {'success': False,
                            'error': 'Could not delete everything; try again'}
    # The graph id must survive for the retry.
    assert ProjectManager.get_project(two['project_id']).graph_id == 'g_a'
    assert TaskManager().get_task(two['task_id']) is not None

    monkeypatch.setattr(graph_builder, 'GraphBuilderService', ok)
    assert _delete(client).status_code == 204
    assert zep == ['g_a']
    assert ProjectManager.get_project(two['project_id']) is None
    assert ReportManager.get_report('report_a') is None


def test_zep_not_found_counts_as_gone(client, two, monkeypatch):
    from app.models.project import ProjectManager
    from app.services import graph_builder
    from zep_cloud.errors import NotFoundError

    class Gone:
        def __init__(self, *a, **k):
            pass

        def delete_graph(self, graph_id):
            raise NotFoundError(body=None)

    monkeypatch.setattr(graph_builder, 'GraphBuilderService', Gone)
    assert _delete(client).status_code == 204
    assert ProjectManager.get_project(two['project_id']) is None


def test_internal_ignores_trust_and_client_header(trusted, client, two):
    # Trust on, no identity headers, no client header: still answered.
    r = client.delete('/internal/company/co_a', headers=HDR)
    assert r.status_code == 204
