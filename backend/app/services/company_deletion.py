"""
Erase everything one company owns, in an order a failed attempt can retry.

Only records tied to exactly ``company_id`` are touched; ownerless records
never are. A simulation belongs to the company when one of its projects holds
it or it carries the company's stamp; a report when one of those simulations
holds it or it carries the stamp. Zep graph ids live on those records, so the
records are removed only after their graphs are gone. Raises on any failure.
"""
from ..models.project import ProjectManager
from ..models.task import TaskManager
from ..utils.logger import get_logger
from . import usage

logger = get_logger('mirofish.company_deletion')

_ALL = 1_000_000


def _is_zep_not_found(exc: Exception) -> bool:
    from zep_cloud.errors import NotFoundError
    return isinstance(exc, NotFoundError) or getattr(exc, 'status_code', None) == 404


def delete_company_data(company_id: str) -> None:
    from .report_agent import ReportManager
    from .simulation_manager import SimulationManager
    from .simulation_runner import SimulationRunner
    from . import graph_builder

    projects = [p for p in ProjectManager.list_projects(limit=_ALL)
                if p.company_id == company_id]
    project_ids = {p.project_id for p in projects}
    sims = [s for s in SimulationManager().list_simulations()
            if s.company_id == company_id or s.project_id in project_ids]
    sim_ids = {s.simulation_id for s in sims}
    reports = [r for r in ReportManager.list_reports(limit=_ALL)
               if r.company_id == company_id or r.simulation_id in sim_ids]

    # 1. Kill every live process of these simulations (also a finished one
    #    still waiting for interviews), so nothing writes into them again.
    SimulationRunner.discard_simulations(sim_ids)

    # 2. Zep graphs, current and previous (not found = already gone; anything
    #    else stops here, leaving the ids on the records for the retry).
    graph_ids = set()
    for p in projects:
        graph_ids.update(g for g in [p.graph_id, *p.previous_graph_ids] if g)
    graph_ids.update(s.graph_id for s in sims if s.graph_id)
    graph_ids.update(r.graph_id for r in reports if r.graph_id)
    if graph_ids:
        builder = graph_builder.GraphBuilderService()
        for gid in sorted(graph_ids):
            try:
                builder.delete_graph(gid)
            except Exception as exc:
                if not _is_zep_not_found(exc):
                    raise

    # 3. Reports, 4. simulations, 5. projects.
    for report in reports:
        ReportManager.delete_report(report.report_id)
    manager = SimulationManager()
    for sid in sim_ids:
        manager.delete_simulation(sid)
        SimulationRunner._run_states.pop(sid, None)
    for pid in project_ids:
        ProjectManager.delete_project(pid)

    # 6. Tasks.
    tasks = TaskManager()
    for task in tasks.list_tasks():
        if (task.get('metadata') or {}).get('company_id') == company_id:
            tasks.delete_task(task['task_id'])

    # 7. Usage counters.
    usage.forget(company_id)
    logger.info(f"Deleted company data: {len(project_ids)} project(s), {len(sim_ids)} simulation(s), "
                f"{len(reports)} report(s)")
