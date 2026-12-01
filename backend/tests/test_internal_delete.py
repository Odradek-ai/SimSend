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

    def discard(cls, sids, grace=2.0):
        events.append(('discard', sorted(sids), (data_dirs['simulations'] / sim).exists()))
    monkeypatch.setattr(SimulationRunner, 'discard_simulations', classmethod(discard))

    assert _delete(client).status_code == 204
    assert events == [('discard', [sim], True)]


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


# ---- A finished simulation's live process dies first, and its directory stays gone ----

@pytest.fixture
def clean_runner(monkeypatch):
    from app.services.simulation_runner import SimulationRunner
    for name in ('_processes', '_monitor_threads', '_stdout_files', '_stderr_files',
                 '_action_queues', '_run_states', '_graph_memory_enabled'):
        monkeypatch.setattr(SimulationRunner, name, {})
    return SimulationRunner


def test_completed_simulation_waiting_for_interviews_is_killed(client, two, data_dirs, clean_runner):
    import subprocess
    import threading
    import time
    from app.services.simulation_runner import RunnerStatus, SimulationRunState
    runner = clean_runner
    sid = two['simulation_id']
    process = subprocess.Popen(['sleep', '60'], start_new_session=True)
    try:
        state = SimulationRunState(simulation_id=sid, runner_status=RunnerStatus.COMPLETED)
        runner._processes[sid] = process
        runner._save_run_state(state, owner=process)
        log = open(data_dirs['uploads'] / 'sim.log', 'w')
        runner._stdout_files[sid] = log
        saves = []

        def monitor():  # like _monitor_simulation: wait for the exit, then save the final state
            while process.poll() is None:
                time.sleep(0.02)
            saves.append(runner._save_run_state(state, owner=process))
        thread = threading.Thread(target=monitor, daemon=True)
        runner._monitor_threads[sid] = thread
        thread.start()

        started = time.monotonic()
        assert _delete(client).status_code == 204
        assert time.monotonic() - started < 5

        assert process.poll() is not None
        thread.join(timeout=2)
        assert saves == [False]
        # A save that comes even later is refused too.
        assert runner._save_run_state(state, owner=process) is False
        for registry in (runner._processes, runner._monitor_threads, runner._stdout_files,
                         runner._stderr_files, runner._run_states):
            assert sid not in registry
        assert log.closed
        assert not (data_dirs['simulations'] / sid).exists()
        # The other company's simulation is untouched.
        assert (data_dirs['simulations'] / two['b_sim']).exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_process_ignoring_sigterm_is_killed_quickly(client, two, clean_runner):
    import subprocess
    import time
    runner = clean_runner
    sid = two['simulation_id']
    process = subprocess.Popen(['sh', '-c', 'trap "" TERM; sleep 60'], start_new_session=True)
    try:
        time.sleep(0.2)  # let the shell install its trap
        runner._processes[sid] = process
        started = time.monotonic()
        assert _delete(client).status_code == 204
        assert process.poll() is not None
        assert time.monotonic() - started < 5
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


# ---- Records stamped with the company, and old graphs ----

def test_create_and_generate_stamp_the_company(trusted, client, world, monkeypatch):
    from unittest.mock import MagicMock
    from app.models.project import ProjectManager
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager
    from tests.conftest import as_company
    from tests.test_caps import sync_jobs
    sync_jobs(monkeypatch)
    r = client.post('/api/simulation/create', json={'project_id': world['project_id']},
                    headers=as_company('co_a'))
    sid = r.get_json()['data']['simulation_id']
    assert SimulationManager().get_simulation(sid).company_id == 'co_a'

    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    agent = MagicMock()
    agent.generate_report.side_effect = lambda **kw: Report(
        report_id=kw['report_id'], simulation_id=sid, graph_id='g_a',
        simulation_requirement='req', status=ReportStatus.COMPLETED)
    monkeypatch.setattr('app.api.report.ReportAgent', lambda **kw: agent)
    r = client.post('/api/report/generate', json={'simulation_id': sid}, headers=as_company('co_a'))
    rid = r.get_json()['data']['report_id']
    assert agent.generate_report.call_args.kwargs['company_id'] == 'co_a'
    assert ReportManager.get_report(rid).company_id == 'co_a'


def test_create_without_trust_stamps_nothing(client, world):
    from app.services.simulation_manager import SimulationManager
    from tests.conftest import CLIENT_HEADERS
    r = client.post('/api/simulation/create', json={'project_id': world['project_id']},
                    headers=CLIENT_HEADERS)
    assert SimulationManager().get_simulation(r.get_json()['data']['simulation_id']).company_id is None


def test_stamped_records_of_a_deleted_project_are_deleted(client, two, zep, data_dirs):
    from app.models.project import ProjectManager
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager
    proj = ProjectManager.create_project('Gone', company_id='co_a')
    sim = SimulationManager().create_simulation(project_id=proj.project_id, graph_id='g_gone',
                                                company_id='co_a')
    ReportManager.save_report(Report(
        report_id='report_gone', simulation_id=sim.simulation_id, graph_id='g_gone',
        simulation_requirement='req', status=ReportStatus.COMPLETED, company_id='co_a'))
    # A report of a simulation that only the report's stamp still ties to co_a.
    ReportManager.save_report(Report(
        report_id='report_orphan', simulation_id='sim_000000000000', graph_id='g_orphan',
        simulation_requirement='req', status=ReportStatus.COMPLETED, company_id='co_a'))
    ProjectManager.delete_project(proj.project_id)

    assert _delete(client).status_code == 204
    assert SimulationManager().get_simulation(sim.simulation_id) is None
    assert ReportManager.get_report('report_gone') is None
    assert ReportManager.get_report('report_orphan') is None
    assert sorted(zep) == ['g_a', 'g_gone', 'g_orphan']
    assert ReportManager.get_report('report_b') is not None
    assert SimulationManager().get_simulation(two['b_sim']) is not None


def test_rebuilt_and_reset_projects_lose_every_graph(client, two, zep, monkeypatch):
    from unittest.mock import MagicMock
    from app.models.project import ProjectManager
    from tests.conftest import CLIENT_HEADERS
    from tests.test_caps import ready_project, sync_jobs
    sync_jobs(monkeypatch)
    b = MagicMock()
    b.create_graph.side_effect = ['g_1', 'g_2']
    b.get_graph_data.return_value = {'node_count': 1, 'edge_count': 1}
    b.wait_for_episodes.return_value = True
    monkeypatch.setattr('app.api.graph.GraphBuilderService', lambda **kw: b)
    monkeypatch.setattr(Config, 'ZEP_API_KEY', 'z')
    pid = ready_project('R')
    for _ in range(2):
        r = client.post('/api/graph/build', json={'project_id': pid}, headers=CLIENT_HEADERS)
        assert r.status_code == 200
    assert ProjectManager.get_project(pid).graph_id == 'g_2'
    assert ProjectManager.get_project(pid).previous_graph_ids == ['g_1']
    client.post(f'/api/graph/project/{pid}/reset', headers=CLIENT_HEADERS)
    assert ProjectManager.get_project(pid).graph_id is None
    assert ProjectManager.get_project(pid).previous_graph_ids == ['g_1', 'g_2']

    assert _delete(client).status_code == 204
    assert sorted(zep) == ['g_1', 'g_2', 'g_a']


def test_request_with_identity_headers_is_403(client, two, zep):
    # Browsers reach the backend only through the proxy, which always adds
    # these: an internal call never carries them.
    from app.models.project import ProjectManager
    for h in ({'X-SimSend-User': 'u_1'}, {'X-SimSend-Company': 'co_a'},
              {'X-SimSend-User': 'u_1', 'X-SimSend-Company': 'co_a'}):
        r = _delete(client, headers={**HDR, **h})
        assert r.status_code == 403
        assert r.get_json() == {'success': False, 'error': 'Forbidden'}
    assert ProjectManager.get_project(two['project_id']) is not None
    assert zep == []
