"""
Monthly free allowance: runs, questions and the ontology rate limit.

Counts live in ``<UPLOAD_FOLDER>/usage.json`` as
``{company: {"YYYY-MM": {"runs": n, "questions": n}}}``. A *run* is one pass
through the stages graph, prepare, simulate and report; repeating a stage the
current run already used starts a new run. The project's ``run_stages`` list
tracks which stages the current run has used.

A simulation that failed on our side may be retried once without using a new
run. The project's ``simulate_owner`` names the start (simulation and attempt
id) that used the current run's ``simulate``; only a FAILED run of exactly that
attempt is forgiven, and the forgiven retry is not recorded as an owner, so it
can't be forgiven in turn. Forgiveness happens inside ``charge_stage``, after
every check that can refuse the start, and a refund puts it back.

One lock (``ProjectManager``'s write lock, an RLock) guards both ``usage.json``
and the ``run_stages`` read-modify-write, so the two can never disagree and
concurrent charges for the same project start exactly one run.
"""

import json
import os
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from ..config import Config
from ..models.project import ProjectManager
from ..utils.atomic_io import atomic_write_json
from ..utils.logger import get_logger

logger = get_logger('mirofish.usage')

STAGES = ('graph', 'prepare', 'simulate', 'report')
_ONTOLOGY_WINDOW_SECONDS = 3600

_ontology = {}  # company -> deque of timestamps (seconds)
_ontology_lock = threading.Lock()


def _now() -> datetime:
    """Current time, aware UTC. Tests replace this to freeze the clock."""
    return datetime.now(timezone.utc)


class CapReached(Exception):
    def __init__(self, cap: str, resets: Optional[str] = None, message: Optional[str] = None):
        self.cap = cap
        self.resets = resets
        self.message = message or f'The {cap} limit has been reached.'
        super().__init__(self.message)


@dataclass(frozen=True)
class Charge:
    company: str
    project_id: str
    stage: str
    new_run: bool
    # Month the run was counted in, and a one-shot flag so refund() is safe to repeat.
    month: Optional[str] = None
    _refunded: list = field(default_factory=lambda: [False], repr=False, compare=False)
    # Task whose metadata holds this charge (see remember_charge).
    _task: list = field(default_factory=lambda: [None], repr=False, compare=False)
    # For `simulate`: the project's usage fields (before, after) this charge,
    # so a refund puts back exactly what was there.
    _snapshot: list = field(default_factory=lambda: [None], repr=False, compare=False)

    def record(self) -> dict:
        return {'company': self.company, 'project_id': self.project_id, 'stage': self.stage,
                'new_run': self.new_run, 'month': self.month}

    @classmethod
    def from_record(cls, record: dict) -> 'Charge':
        return cls(record['company'], record['project_id'], record['stage'],
                   bool(record.get('new_run')), record.get('month'))


def month_key(now: Optional[datetime] = None) -> str:
    return (now or _now()).strftime('%Y-%m')


def resets_on(now: Optional[datetime] = None) -> str:
    now = now or _now()
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return f'{year:04d}-{month:02d}-01'


def _path() -> str:
    return os.path.join(Config.UPLOAD_FOLDER, 'usage.json')


def _load() -> dict:
    try:
        with open(_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        # Like corrupt JSON: refuse rather than start counting from zero.
        raise ValueError('usage.json does not hold an object')
    return data


def _save(data: dict) -> None:
    atomic_write_json(_path(), data)


def _bucket(data: dict, company: str, month: str) -> dict:
    return data.setdefault(company, {}).setdefault(month, {'runs': 0, 'questions': 0})


_MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July',
           'August', 'September', 'October', 'November', 'December')


def _d_month(day: str) -> str:
    """``2027-01-01`` -> ``1 January``."""
    _, month, d = day.split('-')
    return f'{int(d)} {_MONTHS[int(month) - 1]}'


# The sentences clients show when a limit is reached. They live here only.
def _cap(cap: str, needed: int = 1, left: int = 0) -> CapReached:
    resets = resets_on()
    when = _d_month(resets)
    if cap == 'runs':
        message = f"You've used this month's free simulation run. It resets on {when}."
    elif needed > 1 and left > 0:
        message = (f"That needs {needed} questions and you have {left} left this month. "
                   f"They reset on {when}.")
    else:
        message = f"You've used this month's free questions. They reset on {when}."
    return CapReached(cap, resets, message)


def concurrent_cap() -> CapReached:
    return CapReached(
        'concurrent', None,
        "Your company already has a simulation running. Wait for it to finish, or stop it.")


def snapshot(company: str) -> dict:
    with ProjectManager.locked():
        month = _load().get(company, {}).get(month_key(), {})
    return {
        'runs': {'used': int(month.get('runs', 0)), 'free': Config.FREE_RUNS_PER_MONTH},
        'questions': {'used': int(month.get('questions', 0)), 'free': Config.FREE_QUESTIONS_PER_MONTH},
        'resets': resets_on(),
    }


def _owner(simulation_id: str, attempt: str) -> dict:
    return {'simulation_id': simulation_id, 'attempt': attempt}


def _usage_fields(project) -> dict:
    return {'run_stages': list(project.run_stages or []),
            'simulate_owner': project.simulate_owner,
            'simulate_forgiven': project.simulate_forgiven}


def _set_usage_fields(project, fields: dict) -> None:
    project.run_stages = list(fields['run_stages'])
    project.simulate_owner = fields['simulate_owner']
    project.simulate_forgiven = fields['simulate_forgiven']


def _forgivable(project, forgive: Optional[tuple]) -> bool:
    """True when ``forgive`` = (simulation_id, attempt) is the failed start that
    used the current run's ``simulate`` and wasn't forgiven yet."""
    if not forgive or not forgive[1]:
        return False
    return ('simulate' in (project.run_stages or [])
            and project.simulate_owner == _owner(*forgive)
            and project.simulate_forgiven != forgive[1])


def charge_stage(company: str, project_id: str, stage: str,
                 owner: Optional[tuple] = None, forgive: Optional[tuple] = None) -> Charge:
    """Charge ``stage`` of the project's current run.

    For ``simulate``, ``owner`` = (simulation_id, attempt) is the start being
    charged, and ``forgive`` = (simulation_id, attempt) the simulation's last
    run when it FAILED. If that failed run is the one that used ``simulate``,
    the start reuses it: nothing is counted and the failure is forgiven, once.
    """
    if stage not in STAGES:
        raise ValueError(f'Unknown stage: {stage}')
    with ProjectManager.locked():
        project = ProjectManager.get_project(project_id)
        if project is None:
            raise ValueError(f'Project not found: {project_id}')
        before = _usage_fields(project)
        stages = before['run_stages']
        simulate = stage == 'simulate'
        new_owner = _owner(*owner) if (simulate and owner) else None

        mutate = None
        if simulate and _forgivable(project, forgive):
            # The failed start's `simulate` is reused. The retry isn't
            # recorded as an owner, so its own failure isn't forgiven.
            def mutate(p):
                p.simulate_owner = None
                p.simulate_forgiven = forgive[1]
        elif stages and stage not in stages:
            def mutate(p):
                p.run_stages.append(stage)
                if simulate:
                    p.simulate_owner = new_owner

        if mutate is not None:
            after = ProjectManager.update_project(project_id, mutate)
            if after is None:
                raise ValueError(f'Project not found: {project_id}')
            charge = Charge(company, project_id, stage, False)
            if simulate:
                charge._snapshot[0] = (before, _usage_fields(after))
            return charge

        month = month_key()
        data = _load()
        bucket = _bucket(data, company, month)
        if bucket['runs'] + 1 > Config.FREE_RUNS_PER_MONTH:
            raise _cap('runs')
        bucket['runs'] += 1
        _save(data)

        def new_run(p):
            p.run_stages = [stage]
            p.simulate_owner = new_owner
        after = ProjectManager.update_project(project_id, new_run)
        if after is None:
            bucket['runs'] -= 1
            _save(data)
            raise ValueError(f'Project not found: {project_id}')
        charge = Charge(company, project_id, stage, True, month)
        if simulate:
            charge._snapshot[0] = (before, _usage_fields(after))
        return charge


def check_stage(company: str, project_id: str, stage: str, forgive: Optional[tuple] = None) -> None:
    """Raise ``CapReached('runs')`` if ``charge_stage`` would; changes nothing."""
    if stage not in STAGES:
        raise ValueError(f'Unknown stage: {stage}')
    with ProjectManager.locked():
        project = ProjectManager.get_project(project_id)
        if project is None:
            return
        stages = list(project.run_stages or [])
        if stages and stage not in stages:
            return
        if stage == 'simulate' and _forgivable(project, forgive):
            return
        bucket = _load().get(company, {}).get(month_key(), {})
        if int(bucket.get('runs', 0)) + 1 > Config.FREE_RUNS_PER_MONTH:
            raise _cap('runs')


def refund(charge: Charge) -> None:
    """Undo a charge. Safe to call more than once: only the first call acts."""
    with ProjectManager.locked():
        if charge._refunded[0]:
            return
        _undo(charge)
    if charge._task[0]:
        _mark_refunded(charge._task[0])


def _undo(charge: Charge) -> None:
    """Give back ``charge``. Caller holds the lock."""
    charge._refunded[0] = True
    if charge.new_run:
        data = _load()
        bucket = data.get(charge.company, {}).get(charge.month or month_key())
        if bucket:
            bucket['runs'] = max(0, int(bucket.get('runs', 0)) - 1)
            _save(data)
    snapshot = charge._snapshot[0]
    if snapshot is not None:
        before, after = snapshot

        def restore(p):
            if _usage_fields(p) == after:
                # Nothing changed since the charge: put back exactly what was there.
                _set_usage_fields(p, before)
                return
            # Something else charged in between: take back only what this charge added.
            if p.simulate_owner == after['simulate_owner'] and after['simulate_owner'] != before['simulate_owner']:
                p.simulate_owner = None
            if charge.new_run:
                p.run_stages = []
            elif 'simulate' not in before['run_stages']:
                p.run_stages = [s for s in p.run_stages if s != 'simulate']
        ProjectManager.update_project(charge.project_id, restore)
    elif charge.new_run:
        ProjectManager.update_project(charge.project_id, lambda p: setattr(p, 'run_stages', []))
    else:
        def drop(p):
            p.run_stages = [s for s in p.run_stages if s != charge.stage]
        ProjectManager.update_project(charge.project_id, drop)


def remember_charge(task_id: str, charge: Charge) -> None:
    """Store ``charge`` on its job's task, so a restart that interrupts the job
    can give it back (``refund_interrupted_jobs``)."""
    from ..models.task import TaskManager
    charge._task[0] = task_id
    TaskManager().set_metadata(task_id, 'charge', charge.record())


def _mark_refunded(task_id: str) -> None:
    from ..models.task import TaskManager
    tasks = TaskManager()
    task = tasks.get_task(task_id)
    record = (task.metadata.get('charge') if task else None)
    if isinstance(record, dict):
        tasks.set_metadata(task_id, 'charge', {**record, 'refunded': True})


def refund_interrupted_jobs() -> int:
    """Give back the charges of jobs a server restart interrupted, once each.

    Runs at start-up, after ``TaskManager`` marked those tasks failed. Each
    refunded charge is marked in its task, so a later restart skips it.
    """
    from ..models.task import INTERRUPTED_MESSAGE, TaskManager
    tasks = TaskManager()
    refunded = 0
    for task in tasks.list_tasks():
        record = (task.get('metadata') or {}).get('charge')
        if not isinstance(record, dict) or record.get('refunded'):
            continue
        if task.get('status') != 'failed' or task.get('error') != INTERRUPTED_MESSAGE:
            continue
        try:
            charge = Charge.from_record(record)
        except (KeyError, TypeError):
            continue
        charge._task[0] = task['task_id']
        try:
            refund(charge)
        except Exception as exc:
            # Leave it for the next start rather than keep the app from starting.
            logger.warning(f"Could not give back the charge of task {task['task_id']}: {exc}")
            continue
        refunded += 1
    return refunded


def charge_questions(company: str, n: int) -> int:
    with ProjectManager.locked():
        data = _load()
        bucket = _bucket(data, company, month_key())
        if bucket['questions'] + n > Config.FREE_QUESTIONS_PER_MONTH:
            left = max(0, Config.FREE_QUESTIONS_PER_MONTH - bucket['questions'])
            raise _cap('questions', n, left)
        bucket['questions'] += n
        _save(data)
    return n


def refund_questions(company: str, n: int) -> None:
    with ProjectManager.locked():
        data = _load()
        bucket = data.get(company, {}).get(month_key())
        if bucket:
            bucket['questions'] = max(0, int(bucket.get('questions', 0)) - n)
            _save(data)


def allow_ontology(company: str) -> None:
    """Sliding one-hour window of ``Config.ONTOLOGY_PER_HOUR`` calls per company."""
    now = _now().timestamp()
    with _ontology_lock:
        calls = _ontology.setdefault(company, deque())
        while calls and calls[0] <= now - _ONTOLOGY_WINDOW_SECONDS:
            calls.popleft()
        if len(calls) >= Config.ONTOLOGY_PER_HOUR:
            raise CapReached('ontology', None, 'Too many new projects in the last hour. Try again later.')
        calls.append(now)


def forget(company: str) -> None:
    with ProjectManager.locked():
        data = _load()
        if data.pop(company, None) is not None:
            _save(data)
    with _ontology_lock:
        _ontology.pop(company, None)
