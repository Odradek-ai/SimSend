"""
Who owns a record, and the gate that keeps companies apart.

Every project carries a ``company_id``. Simulations belong to a project,
reports to a simulation, graphs to the project that built them, and tasks
carry the company that started them. ``require_owner`` looks up the owner of
every id a request names and answers a uniform 404 for anything that is not
the caller's own, before any view (and so any Zep or model call) runs.
Records without an owner, and ids that resolve to nothing, are hidden from
users alike; only admins and an instance with identity trust off see them.
"""

from flask import jsonify, request

from .identity import current_company, user_scoped
from .validation import VALIDATED_ID_KEYS, is_safe_id

MISSING = object()

_ALL_PROJECTS = 1_000_000


def company_of_project(pid):
    from ..models.project import ProjectManager
    try:
        project = ProjectManager.get_project(pid)
    except (OSError, ValueError, KeyError):
        return MISSING
    return project.company_id if project else MISSING


def company_of_simulation(sid):
    from ..services.simulation_manager import SimulationManager
    try:
        state = SimulationManager().get_simulation(sid)
    except (OSError, ValueError, KeyError):
        return MISSING
    if not state:
        return MISSING
    return company_of_project(state.project_id)


def company_of_report(rid):
    from ..services.report_agent import ReportManager
    sid = ReportManager._read_meta_simulation_id(rid)
    if not sid:
        try:
            report = ReportManager.get_report(rid)
        except (OSError, ValueError, KeyError):
            return MISSING
        sid = report.simulation_id if report else None
    if not sid:
        return MISSING
    return company_of_simulation(sid)


def company_of_graph(gid):
    from ..models.project import ProjectManager
    owners = {p.company_id for p in ProjectManager.list_projects(limit=_ALL_PROJECTS)
              if p.graph_id == gid}
    if not owners:
        return MISSING
    # A graph shared by projects of different owners belongs to nobody.
    return owners.pop() if len(owners) == 1 else None


def company_of_task(tid):
    from ..models.task import TaskManager
    task = TaskManager().get_task(tid)
    if not task:
        return MISSING
    return (task.metadata or {}).get('company_id')


def visible_only(items, owner_of):
    """Keep the items the caller can see; everything when not user-scoped.

    ``owner_of(item)`` returns the item's owner; results are cached per call
    by the caller's own resolver (see ``cached``).
    """
    if not user_scoped():
        return list(items)
    return [item for item in items if can_see(owner_of(item))]


def cached(resolver):
    """Memoise a one-argument resolver for the length of one request."""
    seen = {}

    def lookup(key):
        if key not in seen:
            seen[key] = resolver(key)
        return seen[key]
    return lookup


_RESOLVERS = {
    'project_id': company_of_project,
    'simulation_id': company_of_simulation,
    'report_id': company_of_report,
    'graph_id': company_of_graph,
    'task_id': company_of_task,
}


def can_see(owner) -> bool:
    if not user_scoped():
        return True
    company = current_company()
    return owner is not MISSING and owner is not None and owner == company


def _named_ids():
    """Every (key, value) id the request carries, from all four places."""
    sources = [request.view_args or {}, request.args]
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        sources.append(body)
    if request.mimetype in ('multipart/form-data', 'application/x-www-form-urlencoded'):
        sources.append(request.form)
    for source in sources:
        for key in VALIDATED_ID_KEYS:
            value = source.get(key)
            if value is not None:
                yield key, value


def require_owner():
    """Flask ``before_request`` hook: 404 any id the caller's company doesn't own."""
    if not user_scoped():
        return None
    for key, value in _named_ids():
        if not is_safe_id(value) or not can_see(_RESOLVERS[key](value)):
            return jsonify({'success': False, 'error': 'Not found'}), 404
    return None
