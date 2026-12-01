"""
DELETE /internal/company/<id>  erase a company's data at the platform's request.

Guarded by the shared ``X-SimSend-Internal`` secret only: no identity headers,
no client header. Answers 204 once everything is gone (also for unknown or
already-deleted companies) and 503 on any failure so the caller can retry.
"""

import hmac

from flask import jsonify, request

from . import internal_bp
from ..config import Config
from ..services.company_deletion import delete_company_data
from ..utils.logger import get_logger
from ..utils.validation import is_safe_id

logger = get_logger('mirofish.internal')


def _fail(message, status):
    return jsonify({'success': False, 'error': message}), status


@internal_bp.route('/company/<company_id>', methods=['DELETE'])
def delete_company(company_id):
    # Browsers reach the backend only through the proxy, which always adds the
    # identity headers; a call from the platform's server never carries them.
    if request.headers.get('X-SimSend-User') is not None \
            or request.headers.get('X-SimSend-Company') is not None:
        return _fail('Forbidden', 403)
    secret = Config.INTERNAL_SECRET
    if not secret:
        return _fail('Internal deletion is not configured', 503)
    provided = request.headers.get('X-SimSend-Internal', '')
    if not hmac.compare_digest(provided.encode(), secret.encode()):
        return _fail('Forbidden', 403)
    if not is_safe_id(company_id):
        return _fail('Invalid company id', 400)
    try:
        delete_company_data(company_id)
    except Exception:
        logger.exception('Company deletion failed')
        return _fail('Could not delete everything; try again', 503)
    return '', 204
