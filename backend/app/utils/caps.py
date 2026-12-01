"""
Spend caps for the request views.

Every helper does nothing unless the caller is a signed-in user
(``user_scoped()``): with trust off, and for admin requests, nothing is
charged and no limit applies. ``CapReached`` is meant to propagate; the
error layer renders it as a 429.
"""

import re
from contextlib import contextmanager
from typing import Optional

from ..config import Config
from ..services import usage
from .identity import current_company, user_scoped


def charge_stage(project_id: Optional[str], stage: str) -> Optional[usage.Charge]:
    """Charge ``stage`` of ``project_id``'s run to the caller's company."""
    if not user_scoped() or not project_id:
        return None
    return usage.charge_stage(current_company(), project_id, stage)


def check_stage(project_id: Optional[str], stage: str) -> None:
    """Raise CapReached if charging ``stage`` would; nothing is changed."""
    if user_scoped() and project_id:
        usage.check_stage(current_company(), project_id, stage)


def refund(charge: Optional[usage.Charge]) -> None:
    if charge is not None:
        usage.refund(charge)


def remember_charge(task_id: str, charge: Optional[usage.Charge]) -> None:
    """Keep ``charge`` on the job's task so a restart mid-job gives it back."""
    if charge is not None:
        usage.remember_charge(task_id, charge)


def forgive_failed_simulation(simulation_id: str, project_id: Optional[str]) -> None:
    """If the simulation's last run failed, its ``simulate`` stage is unused.

    A run the runner still calls starting, running or paused while this
    backend has no process for it (a restart) counts as failed too.
    """
    if not user_scoped() or not project_id:
        return
    from ..services.simulation_runner import RunnerStatus, SimulationRunner
    run_state = SimulationRunner.get_run_state(simulation_id)
    if run_state is None:
        return
    status = run_state.runner_status
    in_progress = (RunnerStatus.STARTING, RunnerStatus.RUNNING, RunnerStatus.PAUSED)
    if status == RunnerStatus.FAILED or (
            status in in_progress and SimulationRunner._live_process(simulation_id) is None):
        usage.release_stage(current_company(), project_id, 'simulate')


class _Questions:
    """Handle for questions charged by ``questions``; ``refund`` is idempotent."""

    def __init__(self, company=None, n=0):
        self._company, self._n = company, n

    def refund(self) -> None:
        if self._n:
            usage.refund_questions(self._company, self._n)
            self._n = 0

    def refund_if_not_run(self, result) -> None:
        """Give the questions back when the environment answered that it had
        nothing to run the interview on. Any other failure keeps them: the
        model may already have been called."""
        if _interview_not_run(result):
            self.refund()


@contextmanager
def questions(n: int, refund_on_error=lambda exc: True):
    """Count ``n`` questions before the body runs.

    If the body raises, they are given back when ``refund_on_error(exc)`` says
    so (by default always).
    """
    if not user_scoped() or n <= 0:
        yield _Questions()
        return
    company = current_company()
    usage.charge_questions(company, n)
    handle = _Questions(company, n)
    try:
        yield handle
    except BaseException as exc:
        if refund_on_error(exc):
            handle.refund()
        raise


# Errors with which the simulation environment answers an interview it never
# started (see scripts/run_parallel_simulation.py).
_NOT_RUN_ERROR_RE = re.compile(r'No simulation environment available|(twitter|reddit) platform not available')


def _interview_not_run(result) -> bool:
    if not isinstance(result, dict) or result.get('success'):
        return False
    return bool(_NOT_RUN_ERROR_RE.fullmatch(str(result.get('error') or '')))


def _not_delivered(exc: BaseException) -> bool:
    """True when ``exc`` was raised before the command reached the environment.

    Once the command file is written the environment runs it whatever happens
    to the request, so a timeout or any later error keeps the questions.
    """
    return not (isinstance(exc, TimeoutError) or getattr(exc, 'command_sent', False))


def interview_questions(n: int):
    """``questions`` for interviews: given back only if the command was never sent."""
    return questions(n, refund_on_error=_not_delivered)


def ontology_allowed() -> None:
    if user_scoped():
        usage.allow_ontology(current_company())


def clamp_rounds(requested: Optional[int]) -> Optional[int]:
    """The rounds a signed-in user gets; ``requested`` unchanged otherwise."""
    if not user_scoped():
        return requested
    return min(requested or Config.FREE_MAX_ROUNDS, Config.FREE_MAX_ROUNDS)


def ensure_none_running(exclude: Optional[str] = None) -> None:
    """One running simulation per company (``exclude`` is about to be restarted).

    Only runs the runner calls starting, running or paused count: a finished
    simulation whose process waits for interviews doesn't.
    """
    if not user_scoped():
        return
    from ..services.simulation_runner import RunnerStatus, SimulationRunner
    from .ownership import company_of_simulation
    company = current_company()
    active = (RunnerStatus.STARTING, RunnerStatus.RUNNING, RunnerStatus.PAUSED)
    for sid in SimulationRunner.get_running_simulations():
        if sid == exclude:
            continue
        run_state = SimulationRunner.get_run_state(sid)
        if run_state is not None and run_state.runner_status not in active:
            continue
        if company_of_simulation(sid) == company:
            raise usage.concurrent_cap()
