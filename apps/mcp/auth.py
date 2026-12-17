"""Phase 1 token checks and per-token rate limiting for the MCP endpoint.

The token may arrive in the URL path or in `Authorization: Bearer`. Nothing here
logs the token or the request path, because the path itself carries the token.
"""
import hashlib
import hmac
import logging
import time

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger('apps.mcp')

MIN_TOKEN_LENGTH = 48
RATE_WINDOW_SECONDS = 60


def configured_token():
    """Return MCP_TOKEN, or '' when the feature is off or the token is too short to trust."""
    token = getattr(settings, 'MCP_TOKEN', '') or ''
    if not token:
        return ''
    if len(token) < MIN_TOKEN_LENGTH:
        logger.error('MCP_TOKEN must be at least %d characters; MCP endpoint disabled', MIN_TOKEN_LENGTH)
        return ''
    return token


def bearer_token(request):
    scheme, _, value = request.META.get('HTTP_AUTHORIZATION', '').partition(' ')
    if scheme.lower() == 'bearer':
        return value.strip()
    return ''


def is_authorized(request, path_token):
    """True when either the path segment or the bearer header equals the configured token."""
    expected = configured_token()
    if not expected:
        return False
    matched = False
    for candidate in (path_token or '', bearer_token(request)):
        if candidate and hmac.compare_digest(candidate.encode(), expected.encode()):
            matched = True
    if not matched:
        logger.warning('MCP request rejected: token did not match')
    return matched


def within_rate_limit(token):
    """Fixed-window limit per token, kept in the Django cache. The key stores a hash, never the token."""
    limit = getattr(settings, 'MCP_RATE_LIMIT_PER_MINUTE', 120)
    window = int(time.time() // RATE_WINDOW_SECONDS)
    digest = hashlib.sha256(token.encode()).hexdigest()[:32]
    key = f'mcp-rate:{digest}:{window}'
    if cache.add(key, 1, timeout=2 * RATE_WINDOW_SECONDS):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            # The key expired between add() and incr(); start a new count.
            cache.set(key, 1, timeout=2 * RATE_WINDOW_SECONDS)
            count = 1
    return count <= limit
