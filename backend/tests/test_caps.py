"""Endpoints that spend count against the monthly allowance, and give back on server failure."""

import io
from unittest.mock import MagicMock

import pytest

from app.config import Config
from app.services import usage
from tests.conftest import CLIENT_HEADERS, KEY, as_company
from tests.test_isolation import world  # noqa: F401  (fixture)


def sync_jobs(monkeypatch):
    def run(fn, *args, **kwargs):
        fn(*args, **kwargs)
    for mod in ('graph', 'simulation', 'report'):
        monkeypatch.setattr(f'app.api.{mod}.submit_job', run)


@pytest.fixture(autouse=True)
def _sync(monkeypatch):
    sync_jobs(monkeypatch)


def used(company='co_a'):
    return usage.snapshot(company)


def ready_project(name='B', company='co_a'):
    from app.models.project import ProjectManager, ProjectStatus
    p = ProjectManager.create_project(name, company_id=company)
    p.status = ProjectStatus.ONTOLOGY_GENERATED
    p.ontology = {'entity_types': [], 'edge_types': []}
    ProjectManager.save_project(p)
    ProjectManager.save_extracted_text(p.project_id, 'some text ' * 20)
    return p.project_id


@pytest.fixture
def builder(monkeypatch):
    b = MagicMock()
    b.create_graph.return_value = 'g_new'
    b.get_graph_data.return_value = {'node_count': 1, 'edge_count': 1}
    b.wait_for_episodes.return_value = True
    monkeypatch.setattr('app.api.graph.GraphBuilderService', lambda **kw: b)
    monkeypatch.setattr(Config, 'ZEP_API_KEY', 'z')
    return b


def build(client, pid, company='co_a'):
    return client.post('/api/graph/build', json={'project_id': pid}, headers=as_company(company))


def test_build_charges_and_second_project_is_capped(trusted, client, world, builder):
    p1, p2 = ready_project('one'), ready_project('two')
    r = build(client, p1)
    assert r.status_code in (200, 202)
    assert used()['runs']['used'] == 1
    r = build(client, p2)
    assert r.status_code == 429
    body = r.get_json()
    assert body['success'] is False
    assert body['error_code'] == 'cap_reached'
    assert body['cap'] == 'runs'
    assert body['error'].startswith("You've used this month's free simulation run")
    assert body['resets'] == usage.resets_on()
    assert used()['runs']['used'] == 1


def test_cap_sentence_has_day_and_month(trusted, client, world, builder, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(usage, '_now', lambda: datetime(2026, 12, 5, tzinfo=timezone.utc))
    build(client, ready_project('one'))
    body = build(client, ready_project('two')).get_json()
    assert body['error'] == "You've used this month's free simulation run. It resets on 1 January."
    assert body['resets'] == '2027-01-01'


def test_failed_build_refunds(trusted, client, world, builder):
    builder.create_graph.side_effect = RuntimeError('zep down')
    pid = ready_project()
    build(client, pid)
    assert used()['runs']['used'] == 0
    # The free run is still there.
    builder.create_graph.side_effect = None
    build(client, pid)
    assert used()['runs']['used'] == 1


def make_ready_sim(world):
    from app.services.simulation_manager import SimulationManager, SimulationStatus
    m = SimulationManager()
    st = m.get_simulation(world['simulation_id'])
    st.status = SimulationStatus.READY
    m.save_simulation_state(st)


@pytest.fixture
def runner(monkeypatch, world):
    from app.services.simulation_runner import SimulationRunner
    make_ready_sim(world)
    start = MagicMock()
    start.return_value.to_dict.return_value = {'simulation_id': world['simulation_id']}
    monkeypatch.setattr(SimulationRunner, 'start_simulation', classmethod(lambda cls, **kw: start(**kw)))
    running = []
    monkeypatch.setattr(SimulationRunner, 'get_running_simulations', classmethod(lambda cls: list(running)))
    start.running = running
    return start


def start_sim(client, world, **extra):
    return client.post('/api/simulation/start',
                       json={'simulation_id': world['simulation_id'], **extra},
                       headers=as_company('co_a'))


def test_start_clamps_rounds(trusted, client, world, runner):
    r = start_sim(client, world, max_rounds=500)
    assert r.status_code == 200, r.get_json()
    assert runner.call_args.kwargs['max_rounds'] == 10
    assert r.get_json()['data']['max_rounds_applied'] == 10
    assert used()['runs']['used'] == 1


def test_start_without_rounds_gets_the_free_limit(trusted, client, world, runner):
    start_sim(client, world)
    assert runner.call_args.kwargs['max_rounds'] == 10


def test_start_runner_failure_refunds(trusted, client, world, runner):
    runner.side_effect = RuntimeError('boom')
    assert start_sim(client, world).status_code == 500
    assert used()['runs']['used'] == 0


def other_sim(company):
    from app.models.project import ProjectManager
    from app.services.simulation_manager import SimulationManager
    p = ProjectManager.create_project('X', company_id=company)
    return SimulationManager().create_simulation(project_id=p.project_id, graph_id='g_x').simulation_id


def test_one_running_simulation_per_company(trusted, client, world, runner):
    runner.running.append(other_sim('co_a'))
    r = start_sim(client, world)
    assert r.status_code == 429
    body = r.get_json()
    assert body['cap'] == 'concurrent' and body['resets'] is None
    assert body['error'] == "Your company already has a simulation running. Wait for it to finish, or stop it."
    assert used()['runs']['used'] == 0
    runner.assert_not_called()


def test_other_companys_running_simulation_does_not_block(trusted, client, world, runner):
    runner.running.append(other_sim('co_b'))
    assert start_sim(client, world).status_code == 200


@pytest.fixture
def agent(monkeypatch):
    a = MagicMock()
    a.chat.return_value = {'response': 'hi'}
    monkeypatch.setattr('app.api.report.ReportAgent', lambda **kw: a)
    return a


def chat(client, world, headers=None):
    return client.post('/api/report/chat',
                       json={'simulation_id': world['simulation_id'], 'message': 'hello'},
                       headers=headers or as_company('co_a'))


def test_chat_counts_a_question(trusted, client, world, agent):
    for _ in range(10):
        assert chat(client, world).status_code == 200
    r = chat(client, world)
    assert r.status_code == 429
    body = r.get_json()
    assert body['cap'] == 'questions'
    assert body['error'].startswith("You've used this month's free questions. They reset on ")
    assert used()['questions']['used'] == 10


def test_failed_chat_refunds(trusted, client, world, agent):
    agent.chat.side_effect = RuntimeError('model down')
    assert chat(client, world).status_code == 500
    assert used()['questions']['used'] == 0


@pytest.fixture
def interviews(monkeypatch):
    from app.services.simulation_runner import SimulationRunner
    monkeypatch.setattr(SimulationRunner, 'check_env_alive', classmethod(lambda cls, sid: True))
    mocks = {}
    for name in ('interview_agent', 'interview_agents_batch', 'interview_all_agents'):
        m = MagicMock(return_value={'success': True})
        mocks[name] = m
        monkeypatch.setattr(SimulationRunner, name, classmethod(lambda cls, _m=m, **kw: _m(**kw)))
    return mocks


def set_used_questions(n):
    usage.charge_questions('co_a', n)


def test_batch_interview_counts_each_agent(trusted, client, world, interviews):
    set_used_questions(9)
    r = client.post('/api/simulation/interview/batch', headers=as_company('co_a'), json={
        'simulation_id': world['simulation_id'],
        'interviews': [{'agent_id': 0, 'prompt': 'a'}, {'agent_id': 1, 'prompt': 'b'}]})
    assert r.status_code == 429
    assert r.get_json()['error'].startswith("That needs 2 questions and you have 1 left this month. They reset on ")
    assert used()['questions']['used'] == 9
    interviews['interview_agents_batch'].assert_not_called()


def test_batch_with_none_left_uses_plain_sentence(trusted, client, world, interviews):
    set_used_questions(10)
    r = client.post('/api/simulation/interview/batch', headers=as_company('co_a'), json={
        'simulation_id': world['simulation_id'],
        'interviews': [{'agent_id': 0, 'prompt': 'a'}, {'agent_id': 1, 'prompt': 'b'}]})
    assert r.get_json()['error'].startswith("You've used this month's free questions.")


def test_single_interview_counts_and_refunds(trusted, client, world, interviews):
    body = {'simulation_id': world['simulation_id'], 'agent_id': 0, 'prompt': 'hi'}
    assert client.post('/api/simulation/interview', json=body, headers=as_company('co_a')).status_code == 200
    assert used()['questions']['used'] == 1
    interviews['interview_agent'].side_effect = RuntimeError('x')
    assert client.post('/api/simulation/interview', json=body, headers=as_company('co_a')).status_code == 500
    assert used()['questions']['used'] == 1


def test_interview_all_counts_agents_and_skips_missing_config(trusted, client, world, interviews, monkeypatch):
    from app.services.simulation_manager import SimulationManager
    body = {'simulation_id': world['simulation_id'], 'prompt': 'hi'}
    h = as_company('co_a')
    monkeypatch.setattr(SimulationManager, 'get_simulation_config', lambda self, sid: None)
    client.post('/api/simulation/interview/all', json=body, headers=h)
    assert used()['questions']['used'] == 0
    monkeypatch.setattr(SimulationManager, 'get_simulation_config',
                        lambda self, sid: {'agent_configs': [{}] * 4})
    assert client.post('/api/simulation/interview/all', json=body, headers=h).status_code == 200
    assert used()['questions']['used'] == 4
    monkeypatch.setattr(SimulationManager, 'get_simulation_config',
                        lambda self, sid: {'agent_configs': [{}] * 7})
    r = client.post('/api/simulation/interview/all', json=body, headers=h)
    assert r.status_code == 429
    assert 'That needs 7 questions and you have 6 left' in r.get_json()['error']


def test_report_already_exists_is_free(trusted, client, world):
    r = client.post('/api/report/generate', json={'simulation_id': world['simulation_id']},
                    headers=as_company('co_a'))
    assert r.status_code == 200
    assert r.get_json()['data']['already_generated'] is True
    assert used()['runs']['used'] == 0


def test_report_generation_charges_and_failure_refunds(trusted, client, world, monkeypatch):
    from app.services.report_agent import ReportManager
    from app.models.project import ProjectManager
    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    agent = MagicMock()
    agent.generate_report.side_effect = RuntimeError('model down')
    monkeypatch.setattr('app.api.report.ReportAgent', lambda **kw: agent)
    body = {'simulation_id': world['simulation_id'], 'force_regenerate': True}
    r = client.post('/api/report/generate', json=body, headers=as_company('co_a'))
    assert r.status_code == 200
    assert used()['runs']['used'] == 0
    # Success keeps the charge.
    from app.services.report_agent import Report, ReportStatus
    agent.generate_report.side_effect = None
    agent.generate_report.return_value = Report(
        report_id='report_new', simulation_id=world['simulation_id'], graph_id='g_a',
        simulation_requirement='req', status=ReportStatus.COMPLETED)
    client.post('/api/report/generate', json=body, headers=as_company('co_a'))
    assert used()['runs']['used'] == 1


def test_prepare_already_prepared_is_free_and_failure_refunds(trusted, client, world, monkeypatch):
    from app.models.project import ProjectManager
    from app.services.simulation_manager import SimulationManager
    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (True, {}))
    body = {'simulation_id': world['simulation_id']}
    assert client.post('/api/simulation/prepare', json=body, headers=as_company('co_a')).status_code == 200
    assert used()['runs']['used'] == 0

    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (False, {}))
    reader = MagicMock()
    reader.return_value.filter_defined_entities.side_effect = RuntimeError('zep')
    monkeypatch.setattr('app.api.simulation.ZepEntityReader', reader)
    def boom(self, **kw):
        raise RuntimeError('model')
    monkeypatch.setattr(SimulationManager, 'prepare_simulation', boom)
    client.post('/api/simulation/prepare', json=body, headers=as_company('co_a'))
    assert used()['runs']['used'] == 0
    monkeypatch.setattr(SimulationManager, 'prepare_simulation',
                        lambda self, **kw: MagicMock(to_simple_dict=lambda: {}))
    client.post('/api/simulation/prepare', json=body, headers=as_company('co_a'))
    assert used()['runs']['used'] == 1


def test_generate_profiles_charges_and_failure_refunds(trusted, client, world, monkeypatch):
    reader = MagicMock()
    reader.return_value.filter_defined_entities.side_effect = RuntimeError('zep')
    monkeypatch.setattr('app.api.simulation.ZepEntityReader', reader)
    r = client.post('/api/simulation/generate-profiles', json={'graph_id': 'g_a'}, headers=as_company('co_a'))
    assert r.status_code == 202
    assert used()['runs']['used'] == 0
    reader.return_value.filter_defined_entities.side_effect = None
    reader.return_value.filter_defined_entities.return_value.filtered_count = 0
    client.post('/api/simulation/generate-profiles', json={'graph_id': 'g_a'}, headers=as_company('co_a'))
    assert used()['runs']['used'] == 0


def test_ontology_rate_limit(trusted, client, world, monkeypatch):
    monkeypatch.setattr('app.api.graph.OntologyGenerator',
                        lambda: MagicMock(generate=lambda **kw: {'entity_types': [], 'edge_types': []}))
    def post():
        return client.post('/api/graph/ontology/generate', headers=as_company('co_a'),
                           data={'simulation_requirement': 'r',
                                 'files': (io.BytesIO(b'hello world'), 'a.txt')},
                           content_type='multipart/form-data')
    for _ in range(Config.ONTOLOGY_PER_HOUR):
        assert post().status_code == 202
    r = post()
    assert r.status_code == 429
    body = r.get_json()
    assert body['cap'] == 'ontology' and body['resets'] is None
    assert body['error'] == "Too many new projects in the last hour. Try again later."


def test_admin_and_trust_off_are_uncapped(trusted, client, world, agent, monkeypatch):
    admin = {**CLIENT_HEADERS, 'X-Admin-Key': KEY}
    for _ in range(11):
        assert chat(client, world, admin).status_code == 200
    assert used()['questions']['used'] == 0
    monkeypatch.setattr(Config, 'TRUST_PROXY_IDENTITY', False)
    for _ in range(11):
        assert chat(client, world, admin).status_code == 200


def test_untrusted_start_is_not_clamped_or_charged(client, world, runner):
    r = client.post('/api/simulation/start', json={'simulation_id': world['simulation_id'], 'max_rounds': 50},
                    headers=CLIENT_HEADERS)
    assert r.status_code == 200
    assert runner.call_args.kwargs['max_rounds'] == 50
    assert used()['runs']['used'] == 0


def test_interview_env_not_running_refunds(trusted, client, world, interviews, monkeypatch):
    for m in interviews.values():
        m.return_value = {'success': False, 'error': 'No simulation environment available'}
    h = as_company('co_a')
    sim = world['simulation_id']
    from app.services.simulation_manager import SimulationManager
    monkeypatch.setattr(SimulationManager, 'get_simulation_config',
                        lambda self, sid: {'agent_configs': [{}] * 3})
    calls = [
        ('/api/simulation/interview', {'simulation_id': sim, 'agent_id': 0, 'prompt': 'hi'}),
        ('/api/simulation/interview/batch', {'simulation_id': sim, 'interviews': [
            {'agent_id': 0, 'prompt': 'a'}, {'agent_id': 1, 'prompt': 'b'}]}),
        ('/api/simulation/interview/all', {'simulation_id': sim, 'prompt': 'hi'}),
    ]
    for path, body in calls:
        client.post(path, json=body, headers=h)
        assert used()['questions']['used'] == 0, path


def test_capped_restart_changes_nothing(trusted, client, world, runner, monkeypatch):
    from app.services.simulation_manager import SimulationManager, SimulationStatus
    from app.services.simulation_runner import SimulationRunner
    assert start_sim(client, world).status_code == 200  # uses the free run
    m = SimulationManager()
    st = m.get_simulation(world['simulation_id'])
    st.status = SimulationStatus.COMPLETED
    m.save_simulation_state(st)
    stop, clean = MagicMock(), MagicMock()
    monkeypatch.setattr(SimulationRunner, 'stop_simulation', classmethod(lambda cls, *a, **k: stop()))
    monkeypatch.setattr(SimulationRunner, 'cleanup_simulation_logs', classmethod(lambda cls, *a, **k: clean()))
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (True, {}))
    for extra in ({'force': True}, {}):
        r = start_sim(client, world, **extra)
        assert r.status_code == 429 and r.get_json()['cap'] == 'runs'
    stop.assert_not_called()
    clean.assert_not_called()
    assert m.get_simulation(world['simulation_id']).status == SimulationStatus.COMPLETED


def test_force_restart_of_own_running_simulation_is_not_concurrent(trusted, client, world, runner, monkeypatch):
    from app.services.simulation_manager import SimulationManager, SimulationStatus
    from app.services.simulation_runner import SimulationRunner
    runner.running.append(world['simulation_id'])
    m = SimulationManager()
    st = m.get_simulation(world['simulation_id'])
    st.status = SimulationStatus.RUNNING
    m.save_simulation_state(st)
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (True, {}))
    monkeypatch.setattr(SimulationRunner, 'stop_simulation', classmethod(lambda cls, *a, **k: None))
    monkeypatch.setattr(SimulationRunner, 'cleanup_simulation_logs',
                        classmethod(lambda cls, *a, **k: {'success': True}))
    monkeypatch.setattr(SimulationRunner, 'get_run_state',
                        classmethod(lambda cls, sid: MagicMock(runner_status=MagicMock(value='running'))))
    r = start_sim(client, world, force=True)
    assert r.status_code == 200, r.get_json()
    assert used()['runs']['used'] == 1


def test_prepare_with_no_entities_refunds(trusted, client, world, monkeypatch):
    from app.models.project import ProjectManager
    from app.services.simulation_manager import SimulationManager, SimulationStatus
    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (False, {}))
    reader = MagicMock()
    reader.return_value.filter_defined_entities.side_effect = RuntimeError('zep')
    monkeypatch.setattr('app.api.simulation.ZepEntityReader', reader)

    def no_entities(self, **kw):
        return MagicMock(status=SimulationStatus.FAILED, error='No matching entities found.')
    monkeypatch.setattr(SimulationManager, 'prepare_simulation', no_entities)
    body = {'simulation_id': world['simulation_id']}
    client.post('/api/simulation/prepare', json=body, headers=as_company('co_a'))
    assert used()['runs']['used'] == 0


# ---- Questions are given back only when the command never reached the environment ----

@pytest.fixture
def live_env(world, data_dirs):
    """The simulation's environment says it is alive, but nothing answers commands."""
    import json
    sim_dir = data_dirs['simulations'] / world['simulation_id']
    sim_dir.mkdir(exist_ok=True)
    (sim_dir / 'env_status.json').write_text(json.dumps({'status': 'alive'}))
    (sim_dir / 'simulation_config.json').write_text(
        json.dumps({'agent_configs': [{'agent_id': i} for i in range(3)]}))
    return sim_dir


def _interview_calls(world):
    sim = world['simulation_id']
    return [
        ('/api/simulation/interview', {'simulation_id': sim, 'agent_id': 0, 'prompt': 'hi'}, 1),
        ('/api/simulation/interview/batch', {'simulation_id': sim, 'interviews': [
            {'agent_id': 0, 'prompt': 'a'}, {'agent_id': 1, 'prompt': 'b'}]}, 2),
        ('/api/simulation/interview/all', {'simulation_id': sim, 'prompt': 'hi'}, 3),
    ]


def test_interview_timeout_after_sending_keeps_the_questions(trusted, client, world, live_env):
    # The command file is written; the environment would still run it and store
    # the answer, so a short client timeout must not make the questions free.
    total = 0
    for path, body, n in _interview_calls(world):
        r = client.post(path, json={**body, 'timeout': 1}, headers=as_company('co_a'))
        assert r.status_code == 504, (path, r.get_json())
        total += n
        assert used()['questions']['used'] == total, path
    assert list((live_env / 'ipc_commands').iterdir()) == []


def test_interview_env_gone_before_sending_refunds(trusted, client, world, live_env, monkeypatch):
    from app.services.simulation_runner import SimulationRunner
    # The view's own check passes, then the environment closes before the send.
    monkeypatch.setattr(SimulationRunner, 'check_env_alive', classmethod(lambda cls, sid: True))
    (live_env / 'env_status.json').write_text('{"status": "stopped"}')
    for path, body, _ in _interview_calls(world):
        r = client.post(path, json=body, headers=as_company('co_a'))
        assert r.status_code == 400, path
        assert used()['questions']['used'] == 0, path
    assert not (live_env / 'ipc_commands').exists() or list((live_env / 'ipc_commands').iterdir()) == []


def test_interview_failed_result_keeps_questions_unless_nothing_ran(trusted, client, world, interviews,
                                                                    monkeypatch):
    from app.services.simulation_manager import SimulationManager
    monkeypatch.setattr(SimulationManager, 'get_simulation_config',
                        lambda self, sid: {'agent_configs': [{}] * 3})
    h = as_company('co_a')
    total = 0
    for path, body, n in _interview_calls(world):
        # The environment tried and got no answer: the model may have been called.
        for m in interviews.values():
            m.return_value = {'success': False, 'error': 'No successful interviews'}
        client.post(path, json=body, headers=h)
        total += n
        assert used()['questions']['used'] == total, path
        # The environment had nothing to run the interview on.
        for m in interviews.values():
            m.return_value = {'success': False, 'error': 'No simulation environment available'}
        client.post(path, json=body, headers=h)
        assert used()['questions']['used'] == total, path
        for m in interviews.values():
            m.return_value = {'success': False, 'error': 'reddit platform not available'}
        client.post(path, json=body, headers=h)
        assert used()['questions']['used'] == total, path


# ---- Superseding a build is the user's choice; our failures give the run back ----

def test_reset_mid_build_keeps_the_run(trusted, client, world, builder):
    pid = ready_project()

    def reset_mid_build(*a, **k):
        assert client.post(f'/api/graph/project/{pid}/reset', headers=as_company('co_a')).status_code == 200
        return True
    builder.wait_for_episodes.side_effect = reset_mid_build
    build(client, pid)
    assert builder.add_text_batches.called
    assert used()['runs']['used'] == 1


def _set_run_status(monkeypatch, status):
    from app.services.simulation_runner import SimulationRunner
    monkeypatch.setattr(SimulationRunner, 'get_run_state',
                        classmethod(lambda cls, sid: MagicMock(runner_status=status)))


def _make_running(world, monkeypatch):
    from app.services.simulation_manager import SimulationManager, SimulationStatus
    from app.services.simulation_runner import SimulationRunner
    m = SimulationManager()
    st = m.get_simulation(world['simulation_id'])
    st.status = SimulationStatus.RUNNING
    m.save_simulation_state(st)
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (True, {}))
    monkeypatch.setattr(SimulationRunner, 'stop_simulation', classmethod(lambda cls, *a, **k: None))
    monkeypatch.setattr(SimulationRunner, 'cleanup_simulation_logs',
                        classmethod(lambda cls, *a, **k: {'success': True}))


@pytest.mark.parametrize('stages', [['simulate'], ['graph', 'prepare', 'simulate']])
def test_retry_after_failed_simulation_is_free(trusted, client, world, runner, monkeypatch, stages):
    from app.models.project import ProjectManager
    from app.services.simulation_runner import RunnerStatus
    for stage in stages[:-1]:
        usage.charge_stage('co_a', world['project_id'], stage)
    assert start_sim(client, world).status_code == 200  # records the attempt that used `simulate`
    assert ProjectManager.get_project(world['project_id']).run_stages == stages
    assert used()['runs']['used'] == 1
    _make_running(world, monkeypatch)
    _fail_with(monkeypatch, {world['simulation_id']: (RunnerStatus.FAILED, _last_attempt(runner))})
    r = start_sim(client, world)
    assert r.status_code == 200, r.get_json()
    assert used()['runs']['used'] == 1
    assert 'simulate' in ProjectManager.get_project(world['project_id']).run_stages


def test_retry_after_finished_simulation_is_a_new_run(trusted, client, world, runner, monkeypatch):
    from app.models.project import ProjectManager
    from app.services.simulation_runner import RunnerStatus
    usage.charge_stage('co_a', world['project_id'], 'simulate')
    _make_running(world, monkeypatch)
    for status in (RunnerStatus.COMPLETED, RunnerStatus.STOPPED):
        _set_run_status(monkeypatch, status)
        r = start_sim(client, world, force=True)
        assert r.status_code == 429 and r.get_json()['cap'] == 'runs'
    assert ProjectManager.get_project(world['project_id']).run_stages == ['simulate']


def test_in_progress_status_without_a_process_is_not_forgiven(trusted, client, world, runner, monkeypatch):
    """Only a real FAILED counts: a start whose process isn't registered yet looks like this."""
    from app.services.simulation_runner import RunnerStatus
    assert start_sim(client, world).status_code == 200
    _make_running(world, monkeypatch)
    for status in (RunnerStatus.STARTING, RunnerStatus.RUNNING, RunnerStatus.PAUSED):
        _fail_with(monkeypatch, {world['simulation_id']: (status, _last_attempt(runner))})
        r = start_sim(client, world, force=True)
        assert r.status_code == 429 and r.get_json()['cap'] == 'runs', status
    assert used()['runs']['used'] == 1


def test_interrupted_run_keeps_its_attempt_and_is_forgiven(trusted, client, world, runner, monkeypatch):
    """After a restart the runner reports an in-progress run as FAILED, with its attempt."""
    import json
    from app.services.simulation_runner import SimulationRunner
    sid = world['simulation_id']
    assert start_sim(client, world).status_code == 200
    _make_running(world, monkeypatch)
    run_dir = SimulationRunner.RUN_STATE_DIR + '/' + sid
    with open(run_dir + '/run_state.json', 'w') as f:
        json.dump({'runner_status': 'running', 'attempt': _last_attempt(runner)}, f)
    monkeypatch.setattr(SimulationRunner, '_run_states', {})
    r = start_sim(client, world)
    assert r.status_code == 200, r.get_json()
    assert used()['runs']['used'] == 1


def _interrupted_task(data_dirs, project_id, stage='graph'):
    """Charge a run and leave behind a task file a restart finds 'processing'."""
    import json
    from datetime import datetime
    charge = usage.charge_stage('co_a', project_id, stage)
    now = datetime.now().isoformat()
    (data_dirs['tasks'] / 'job1.json').write_text(json.dumps({
        'task_id': 'job1', 'task_type': 'graph_build', 'status': 'processing',
        'created_at': now, 'updated_at': now,
        'metadata': {'company_id': 'co_a', 'project_id': project_id,
                     'charge': {'company': 'co_a', 'project_id': project_id, 'stage': stage,
                                'new_run': charge.new_run, 'month': charge.month}},
    }))


def test_restart_refunds_an_interrupted_jobs_charge_once(data_dirs, make_app, monkeypatch):
    from app.models.task import TaskManager
    pid = ready_project()
    _interrupted_task(data_dirs, pid)
    assert used()['runs']['used'] == 1

    make_app()
    assert used()['runs']['used'] == 0
    task = TaskManager().get_task('job1')
    assert task.status.value == 'failed'
    assert task.metadata['charge']['refunded'] is True

    # The free run is used again elsewhere; a second restart must not give it back.
    usage.charge_stage('co_a', ready_project('other'), 'graph')
    monkeypatch.setattr(TaskManager, '_instance', None)
    make_app()
    assert used()['runs']['used'] == 1


def test_build_persists_its_charge_on_the_task(trusted, client, world, builder):
    from app.models.task import TaskManager
    pid = ready_project()
    task_id = build(client, pid).get_json()['data']['task_id']
    record = TaskManager().get_task(task_id).metadata['charge']
    assert record == {'company': 'co_a', 'project_id': pid, 'stage': 'graph',
                      'new_run': True, 'month': usage.month_key()}


def test_untrusted_build_persists_no_charge(client, world, builder):
    from app.models.task import TaskManager
    pid = ready_project()
    task_id = build(client, pid).get_json()['data']['task_id']
    assert 'charge' not in TaskManager().get_task(task_id).metadata


def test_failed_report_marks_its_persisted_charge_refunded(trusted, client, world, monkeypatch):
    from app.models.project import ProjectManager
    from app.models.task import TaskManager
    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    agent = MagicMock()
    agent.generate_report.side_effect = RuntimeError('model down')
    monkeypatch.setattr('app.api.report.ReportAgent', lambda **kw: agent)
    r = client.post('/api/report/generate', json={'simulation_id': world['simulation_id'],
                                                  'force_regenerate': True}, headers=as_company('co_a'))
    record = TaskManager().get_task(r.get_json()['data']['task_id']).metadata['charge']
    assert record['stage'] == 'report' and record['refunded'] is True
    assert used()['runs']['used'] == 0


# ---- Only a simulation that is actually running blocks another ----

def _run_statuses(monkeypatch, statuses):
    from app.services.simulation_runner import SimulationRunner
    monkeypatch.setattr(SimulationRunner, 'get_run_state', classmethod(
        lambda cls, sid: MagicMock(runner_status=statuses[sid]) if sid in statuses else None))


def test_finished_simulation_waiting_for_interviews_does_not_block(trusted, client, world, runner,
                                                                     monkeypatch):
    from app.services.simulation_runner import RunnerStatus
    other = other_sim('co_a')
    runner.running.append(other)  # its process is alive, waiting for interviews
    for status in (RunnerStatus.STARTING, RunnerStatus.RUNNING, RunnerStatus.PAUSED):
        _run_statuses(monkeypatch, {other: status})
        r = start_sim(client, world)
        assert r.status_code == 429 and r.get_json()['cap'] == 'concurrent', status
    _run_statuses(monkeypatch, {other: RunnerStatus.COMPLETED})
    assert start_sim(client, world).status_code == 200


def test_used_run_is_reported_before_a_running_simulation(trusted, client, world, runner, monkeypatch):
    from app.services.simulation_runner import RunnerStatus
    other = other_sim('co_a')
    usage.charge_stage('co_a', _project_of_sim(other), 'simulate')
    runner.running.append(other)
    _run_statuses(monkeypatch, {other: RunnerStatus.RUNNING})
    r = start_sim(client, world)
    assert r.status_code == 429
    assert r.get_json()['cap'] == 'runs'


def _project_of_sim(simulation_id):
    from app.services.simulation_manager import SimulationManager
    return SimulationManager().get_simulation(simulation_id).project_id


# ---- A job that fails gives the run back even if recording the failure fails ----

@pytest.fixture
def pool_like(monkeypatch):
    """Run jobs inline but, like the real pool, keep their exceptions from the view."""
    def run(fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:
            pass
    for mod in ('graph', 'simulation', 'report'):
        monkeypatch.setattr(f'app.api.{mod}.submit_job', run)


@pytest.fixture
def failing_task_failure(monkeypatch):
    from app.models.task import TaskManager, TaskStatus
    real = TaskManager.update_task

    def update(self, task_id, status=None, **kw):
        if status == TaskStatus.FAILED:
            raise OSError('disk full')
        return real(self, task_id, status=status, **kw)
    monkeypatch.setattr(TaskManager, 'update_task', update)


def test_failed_jobs_refund_before_recording_the_failure(trusted, client, world, builder, pool_like,
                                                         failing_task_failure, monkeypatch):
    from app.models.project import ProjectManager
    builder.create_graph.side_effect = RuntimeError('zep down')
    build(client, ready_project())
    assert used()['runs']['used'] == 0

    pr = ProjectManager.get_project(world['project_id'])
    pr.simulation_requirement = 'req'
    ProjectManager.save_project(pr)
    agent = MagicMock()
    agent.generate_report.side_effect = RuntimeError('model down')
    monkeypatch.setattr('app.api.report.ReportAgent', lambda **kw: agent)
    client.post('/api/report/generate', json={'simulation_id': world['simulation_id'],
                                              'force_regenerate': True}, headers=as_company('co_a'))
    assert used()['runs']['used'] == 0

    reader = MagicMock()
    reader.return_value.filter_defined_entities.side_effect = RuntimeError('zep')
    monkeypatch.setattr('app.api.simulation.ZepEntityReader', reader)
    client.post('/api/simulation/generate-profiles', json={'graph_id': 'g_a'}, headers=as_company('co_a'))
    assert used()['runs']['used'] == 0

    from app.services.simulation_manager import SimulationManager
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (False, {}))

    def boom(self, **kw):
        raise RuntimeError('model')
    monkeypatch.setattr(SimulationManager, 'prepare_simulation', boom)
    client.post('/api/simulation/prepare', json={'simulation_id': world['simulation_id']},
                headers=as_company('co_a'))
    assert used()['runs']['used'] == 0


def test_restart_with_unreadable_usage_file_still_starts(data_dirs, make_app):
    from app.models.task import TaskManager
    pid = ready_project()
    _interrupted_task(data_dirs, pid)
    (data_dirs['uploads'] / 'usage.json').write_text('[]')
    make_app()
    assert 'refunded' not in TaskManager().get_task('job1').metadata['charge']


# ---- A failed simulation is forgiven once, only for the run it used ----

def _fail_with(monkeypatch, statuses):
    """``get_run_state`` answers ``{sid: (status, attempt)}``."""
    from app.services.simulation_runner import SimulationRunner
    monkeypatch.setattr(SimulationRunner, 'get_run_state', classmethod(
        lambda cls, sid: (MagicMock(runner_status=statuses[sid][0], attempt=statuses[sid][1])
                          if sid in statuses else None)))


def _last_attempt(runner):
    """The attempt id the last /start handed to the runner."""
    return runner.call_args.kwargs.get('attempt')


def test_failed_simulation_is_forgiven_once(trusted, client, world, runner, monkeypatch):
    from app.services.simulation_runner import RunnerStatus
    sid = world['simulation_id']
    assert start_sim(client, world).status_code == 200  # uses the free run
    _make_running(world, monkeypatch)
    _fail_with(monkeypatch, {sid: (RunnerStatus.FAILED, _last_attempt(runner))})
    r = start_sim(client, world)
    assert r.status_code == 200, r.get_json()
    assert used()['runs']['used'] == 1
    # The forgiven retry fails too: it was free, so it isn't forgiven again.
    _fail_with(monkeypatch, {sid: (RunnerStatus.FAILED, _last_attempt(runner))})
    r = start_sim(client, world)
    assert r.status_code == 429 and r.get_json()['cap'] == 'runs'
    assert used()['runs']['used'] == 1


def test_failed_simulation_of_other_attempt_not_forgiven(trusted, client, world, runner, monkeypatch):
    from app.services.simulation_runner import RunnerStatus
    assert start_sim(client, world).status_code == 200  # uses the free run
    _make_running(world, monkeypatch)
    _fail_with(monkeypatch, {world['simulation_id']: (RunnerStatus.FAILED, 'an-older-attempt')})
    r = start_sim(client, world)
    assert r.status_code == 429 and r.get_json()['cap'] == 'runs'
    assert used()['runs']['used'] == 1


def test_refused_start_does_not_spend_forgiveness(trusted, client, world, runner, monkeypatch):
    from app.models.project import ProjectManager
    from app.services.simulation_manager import SimulationManager
    from app.services.simulation_runner import RunnerStatus
    pid, s1 = world['project_id'], world['simulation_id']
    s2 = SimulationManager().create_simulation(project_id=pid, graph_id='g_a', company_id='co_a').simulation_id
    make_ready_sim({**world, 'simulation_id': s2})
    # The free run: graph, prepare, then simulate (S1, which then failed on our side).
    usage.charge_stage('co_a', pid, 'graph')
    usage.charge_stage('co_a', pid, 'prepare')
    assert start_sim(client, world).status_code == 200
    assert ProjectManager.get_project(pid).run_stages == ['graph', 'prepare', 'simulate']
    _make_running(world, monkeypatch)
    statuses = {s1: (RunnerStatus.FAILED, _last_attempt(runner)), s2: (RunnerStatus.COMPLETED, 'x')}
    _fail_with(monkeypatch, statuses)
    for _ in range(3):
        # S2 is running: the retry of S1 is refused as concurrent and must not spend anything.
        statuses[s2] = (RunnerStatus.RUNNING, 'x')
        runner.running[:] = [s2]
        r1 = start_sim(client, world)
        assert r1.status_code == 429 and r1.get_json()['cap'] == 'concurrent'
        # S2 finished; starting it again is a new run, and none is left.
        statuses[s2] = (RunnerStatus.COMPLETED, 'x')
        runner.running[:] = []
        r2 = client.post('/api/simulation/start', json={'simulation_id': s2, 'force': True},
                         headers=as_company('co_a'))
        assert r2.status_code == 429 and r2.get_json()['cap'] == 'runs'
        assert used()['runs']['used'] == 1
        assert ProjectManager.get_project(pid).run_stages == ['graph', 'prepare', 'simulate']
    # The forgiveness S1 earned is still there.
    assert start_sim(client, world).status_code == 200
    assert used()['runs']['used'] == 1


@pytest.mark.parametrize('free_runs', [1, 2])
def test_double_click_start_charges_once(trusted, client, world, runner, monkeypatch, free_runs):
    """The second /start arrives while the first saved STARTING but has no process yet."""
    from app.models.project import ProjectManager
    from app.services.simulation_runner import RunnerStatus, SimulationRunner, SimulationRunState
    monkeypatch.setattr(Config, 'FREE_RUNS_PER_MONTH', free_runs)
    sid, pid = world['simulation_id'], world['project_id']
    assert start_sim(client, world).status_code == 200  # R1
    _make_running(world, monkeypatch)
    owner = getattr(ProjectManager.get_project(pid), 'simulate_owner', None)
    monkeypatch.setitem(SimulationRunner._run_states, sid, SimulationRunState(
        simulation_id=sid, runner_status=RunnerStatus.STARTING, attempt=_last_attempt(runner)))
    # R2: by the time it reaches the runner, R1's process is registered.
    runner.side_effect = ValueError(f'Simulation already running: {sid}')
    r = start_sim(client, world)
    assert r.status_code in (409, 429), r.get_json()
    assert used()['runs']['used'] == 1
    project = ProjectManager.get_project(pid)
    assert project.run_stages == ['simulate']
    assert getattr(project, 'simulate_owner', None) == owner


# ---- The real runner refuses a second start while the first is still starting ----

@pytest.fixture
def real_runner(monkeypatch, world):
    """The real ``SimulationRunner.start_simulation`` with Popen and the monitor faked.

    ``hook['between']`` runs once, while the first start sits between saving
    STARTING and spawning its process. ``popens`` lists every process spawned.
    """
    import json
    import os
    from app.services import simulation_runner as sr
    from app.services.simulation_runner import SimulationRunner
    for name in ('_run_states', '_processes', '_monitor_threads', '_stdout_files',
                 '_stderr_files', '_graph_memory_enabled'):
        monkeypatch.setattr(SimulationRunner, name, {})
    make_ready_sim(world)
    sim_dir = os.path.join(SimulationRunner.RUN_STATE_DIR, world['simulation_id'])
    os.makedirs(sim_dir, exist_ok=True)
    with open(os.path.join(sim_dir, 'simulation_config.json'), 'w') as f:
        json.dump({'time_config': {'total_simulation_hours': 2, 'minutes_per_round': 60}}, f)
    popens = []

    class FakeProcess:
        def __init__(self, *a, **k):
            self.pid = 10 ** 7 + len(popens)
            self.returncode = None
            popens.append(self)

        def poll(self):
            return self.returncode

    monkeypatch.setattr(sr.subprocess, 'Popen', FakeProcess)
    monkeypatch.setattr(SimulationRunner, '_monitor_simulation', classmethod(lambda cls, *a, **k: None))
    # Never signal a real process group from a test.
    monkeypatch.setattr(SimulationRunner, '_terminate_process',
                        classmethod(lambda cls, process, *a, **k: setattr(process, 'returncode', -15)))
    monkeypatch.setattr(SimulationRunner, 'get_running_simulations', classmethod(lambda cls: []))
    archive = SimulationRunner._archive_previous_run_logs.__func__
    hook = {}

    def archive_then_hook(cls, d):
        between = hook.pop('between', None)
        if between:
            between()
        return archive(cls, d)
    monkeypatch.setattr(SimulationRunner, '_archive_previous_run_logs', classmethod(archive_then_hook))
    yield {'popens': popens, 'hook': hook}
    for f in SimulationRunner._stdout_files.values():
        f.close()


def _double_click(client, world, real_runner, headers):
    import threading
    second = {}

    def r2():
        t = threading.Thread(target=lambda: second.setdefault('r', client.post(
            '/api/simulation/start', json={'simulation_id': world['simulation_id']}, headers=headers)))
        t.start()
        t.join()
    real_runner['hook']['between'] = r2
    r1 = client.post('/api/simulation/start', json={'simulation_id': world['simulation_id']}, headers=headers)
    return r1, second['r']


@pytest.mark.parametrize('free_runs', [1, 2])
def test_real_double_click_starts_and_charges_once(trusted, client, world, real_runner, monkeypatch,
                                                   free_runs):
    from app.models.project import ProjectManager
    monkeypatch.setattr(Config, 'FREE_RUNS_PER_MONTH', free_runs)
    r1, r2 = _double_click(client, world, real_runner, as_company('co_a'))
    assert r1.status_code == 200, r1.get_json()
    assert r2.status_code in (409, 429), r2.get_json()
    assert len(real_runner['popens']) == 1
    assert used()['runs']['used'] == 1
    project = ProjectManager.get_project(world['project_id'])
    assert project.run_stages == ['simulate']
    assert project.simulate_owner['simulation_id'] == world['simulation_id']


def test_real_double_click_untrusted_spawns_one_process(client, world, real_runner):
    r1, r2 = _double_click(client, world, real_runner, CLIENT_HEADERS)
    assert r1.status_code == 200, r1.get_json()
    assert r2.status_code == 409, r2.get_json()
    assert len(real_runner['popens']) == 1


def test_real_force_restart_of_running_simulation(client, world, real_runner, monkeypatch):
    from app.services.simulation_runner import RunnerStatus, SimulationRunner
    monkeypatch.setattr('app.api.simulation._check_simulation_prepared', lambda sid: (True, {}))
    start = lambda **extra: client.post(  # noqa: E731
        '/api/simulation/start', json={'simulation_id': world['simulation_id'], **extra},
        headers=CLIENT_HEADERS)
    assert start().status_code == 200
    assert SimulationRunner.get_run_state(world['simulation_id']).runner_status == RunnerStatus.RUNNING
    assert start().status_code == 400  # running: stop it first, or force
    r = start(force=True)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['data']['force_restarted'] is True
    first, second = real_runner['popens']
    assert first.returncode is not None and second.returncode is None
