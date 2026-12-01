"""
Who is calling: the identity a trusted reverse proxy passes on.

When ``Config.TRUST_PROXY_IDENTITY`` is on, the proxy in front of the app
authenticates users and sends ``X-SimSend-User`` and ``X-SimSend-Company``.
``resolve_identity`` turns them into ``g.identity`` and answers 401 to any
``/api/`` request that has neither identity headers nor a valid admin key.
With trust off the headers are ignored and ``g.identity`` stays None.
"""

import hmac
import re
from dataclasses import dataclass
from typing import Optional

from flask import g, has_request_context, jsonify, request

from ..config import Config

USER_HEADER = 'X-SimSend-User'
COMPANY_HEADER = 'X-SimSend-Company'

_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')
_LOOPBACK = ('127.0.0.1', '::1')


def _valid_id(value) -> bool:
    return bool(value) and _ID_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class Identity:
    user: Optional[str]
    company: Optional[str]
    admin: bool


def _not_signed_in():
    return jsonify({'success': False, 'error': 'Not signed in'}), 401


def _is_admin_request() -> bool:
    key = Config.ADMIN_API_KEY
    if not key or request.remote_addr not in _LOOPBACK:
        return False
    provided = request.headers.get('X-Admin-Key', '')
    return bool(provided) and hmac.compare_digest(provided, key)


def resolve_identity():
    """Flask ``before_request`` hook: set ``g.identity`` for ``/api/`` requests."""
    g.identity = None
    if not Config.TRUST_PROXY_IDENTITY:
        return None
    if not request.path.startswith('/api/'):
        return None

    user = request.headers.get(USER_HEADER)
    company = request.headers.get(COMPANY_HEADER)
    if user is None and company is None:
        if _is_admin_request():
            g.identity = Identity(None, None, True)
            return None
        return _not_signed_in()
    if not (_valid_id(user) and _valid_id(company)):
        return _not_signed_in()
    g.identity = Identity(user, company, False)
    return None


def current_identity() -> Optional[Identity]:
    if not has_request_context():
        return None
    return g.get('identity')


def current_company() -> Optional[str]:
    identity = current_identity()
    return identity.company if identity else None


def user_scoped() -> bool:
    """True when trust is on and the caller is a signed-in user, not an admin."""
    identity = current_identity()
    return bool(Config.TRUST_PROXY_IDENTITY and identity and not identity.admin)
