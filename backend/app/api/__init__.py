"""
API Routes Module
"""

from flask import Blueprint

graph_bp = Blueprint('graph', __name__)
simulation_bp = Blueprint('simulation', __name__)
report_bp = Blueprint('report', __name__)
signup_bp = Blueprint('signup', __name__)
site_bp = Blueprint('site', __name__)
usage_bp = Blueprint('usage', __name__)
internal_bp = Blueprint('internal', __name__)

from . import graph  # noqa: E402, F401
from . import simulation  # noqa: E402, F401
from . import report  # noqa: E402, F401
from . import signup  # noqa: E402, F401
from . import site  # noqa: E402, F401
from . import usage  # noqa: E402, F401
from . import internal  # noqa: E402, F401

