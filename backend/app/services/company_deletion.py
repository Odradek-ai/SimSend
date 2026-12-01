"""
Erase everything one company owns, in an order a failed attempt can retry.

Only records whose company is exactly ``company_id`` are touched; ownerless
records never are. Zep graph ids live on the projects, so projects are removed
only after their graphs are gone. Raises on any failure.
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
    sim_ids = [s.simulation_id for s in SimulationManager().list_simulations()
               if s.project_id in project_ids]

    # 1. Stop anything still running.
    running = set(SimulationRunner.get_running_simulations())
    for sid in sim_ids:
        if sid in running:
            try:
                SimulationRunner.stop_simulation(sid)
            except ValueError:
                pass  # finished between the check and the stop

    # 2. Reports.
    for sid in sim_ids:
        for report in ReportManager.list_reports(simulation_id=sid, limit=_ALL):
            ReportManager.delete_report(report.report_id)

    # 3. Zep graphs (not found = already gone; anything else stops here).
    graph_ids = sorted({p.graph_id for p in projects if p.graph_id})
    if graph_ids:
        builder = graph_builder.GraphBuilderService()
        for gid in graph_ids:
            try:
                builder.delete_graph(gid)
            except Exception as exc:
                if not _is_zep_not_found(exc):
                    raise

    # 4. Simulations, 5. projects.
    sims = SimulationManager()
    for sid in sim_ids:
        sims.delete_simulation(sid)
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
    logger.info(f"Deleted company data: {len(project_ids)} project(s), {len(sim_ids)} simulation(s)")
