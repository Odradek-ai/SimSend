"""
GET /api/usage  the signed-in company's monthly free allowance.

Answers 404 when the caller isn't a signed-in user (a local run, or an admin),
which is how the browser tells it is running locally.
"""

from flask import jsonify

from . import usage_bp
from ..services import usage
from ..utils.identity import current_company, user_scoped


@usage_bp.route('/usage', methods=['GET'])
def get_usage():
    if not user_scoped():
        return jsonify({'success': False, 'error': 'Not found'}), 404
    resp = jsonify({'success': True, 'data': usage.snapshot(current_company())})
    resp.headers['Cache-Control'] = 'no-store'
    return resp
