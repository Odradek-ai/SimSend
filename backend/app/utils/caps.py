"""
Spend caps for the request views.

Every helper does nothing unless the caller is a signed-in user
(``user_scoped()``): with trust off, and for admin requests, nothing is
charged and no limit applies. ``CapReached`` is meant to propagate; the
error layer renders it as a 429.
"""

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


class _Questions:
    """Handle for questions charged by ``questions``; ``refund`` is idempotent."""

    def __init__(self, company=None, n=0):
        self._company, self._n = company, n

    def refund(self) -> None:
        if self._n:
            usage.refund_questions(self._company, self._n)
            self._n = 0

    def refund_unless_success(self, result) -> None:
        """Give the questions back when ``result`` says the work wasn't done."""
        if not (isinstance(result, dict) and result.get('success')):
            self.refund()


@contextmanager
def questions(n: int):
    """Count ``n`` questions before the body runs; give them back if it raises."""
    if not user_scoped() or n <= 0:
        yield _Questions()
        return
    company = current_company()
    usage.charge_questions(company, n)
    handle = _Questions(company, n)
    try:
        yield handle
    except BaseException:
        handle.refund()
        raise


def ontology_allowed() -> None:
    if user_scoped():
        usage.allow_ontology(current_company())


def clamp_rounds(requested: Optional[int]) -> Optional[int]:
    """The rounds a signed-in user gets; ``requested`` unchanged otherwise."""
    if not user_scoped():
        return requested
    return min(requested or Config.FREE_MAX_ROUNDS, Config.FREE_MAX_ROUNDS)


def ensure_none_running(exclude: Optional[str] = None) -> None:
    """One running simulation per company (``exclude`` is about to be restarted)."""
    if not user_scoped():
        return
    from ..services.simulation_runner import SimulationRunner
    from .ownership import company_of_simulation
    company = current_company()
    for sid in SimulationRunner.get_running_simulations():
        if sid == exclude:
            continue
        if company_of_simulation(sid) == company:
            raise usage.concurrent_cap()
