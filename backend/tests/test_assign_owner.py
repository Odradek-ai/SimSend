"""scripts/assign_owner.py gives ownerless projects to a company."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))

import assign_owner  # noqa: E402


def _setup():
    from app.models.project import ProjectManager
    a = ProjectManager.create_project('a')
    b = ProjectManager.create_project('b')
    c = ProjectManager.create_project('c', company_id='co_b')
    return a.project_id, b.project_id, c.project_id


def test_assign_owner(data_dirs, capsys):
    from app.models.project import ProjectManager
    a, b, c = _setup()
    assert assign_owner.main(['co_a']) == 0
    assert capsys.readouterr().out.strip() == 'assigned 2 project(s)'
    assert ProjectManager.get_project(a).company_id == 'co_a'
    assert ProjectManager.get_project(b).company_id == 'co_a'
    assert ProjectManager.get_project(c).company_id == 'co_b'


def test_assign_owner_dry_run(data_dirs, capsys):
    from app.models.project import ProjectManager
    a, b, c = _setup()
    assert assign_owner.main(['co_a', '--dry-run']) == 0
    assert capsys.readouterr().out.strip() == 'assigned 2 project(s)'
    assert ProjectManager.get_project(a).company_id is None
    assert ProjectManager.get_project(b).company_id is None


def test_assign_owner_rejects_bad_id(data_dirs, capsys):
    assert assign_owner.main(['bad id!']) == 2


def test_assign_owner_stamps_simulations_and_reports(data_dirs, capsys):
    from app.models.project import ProjectManager
    from app.services.report_agent import Report, ReportManager, ReportStatus
    from app.services.simulation_manager import SimulationManager
    a, _, c = _setup()
    sims = SimulationManager()
    mine = sims.create_simulation(project_id=a, graph_id='g')
    theirs = sims.create_simulation(project_id=c, graph_id='g')
    for rid, sim in (('report_mine', mine), ('report_theirs', theirs)):
        ReportManager.save_report(Report(report_id=rid, simulation_id=sim.simulation_id, graph_id='g',
                                         simulation_requirement='r', status=ReportStatus.COMPLETED))
    assert assign_owner.main(['co_a']) == 0
    assert sims.get_simulation(mine.simulation_id).company_id == 'co_a'
    assert ReportManager.get_report('report_mine').company_id == 'co_a'
    assert sims.get_simulation(theirs.simulation_id).company_id is None
    assert ReportManager.get_report('report_theirs').company_id is None
    assert ProjectManager.get_project(c).company_id == 'co_b'
