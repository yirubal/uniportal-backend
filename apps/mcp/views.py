"""MCP Streamable HTTP endpoint in stateless JSON mode, as a plain Django view.

One JSON-RPC 2.0 message per POST. No sessions, no SSE. Batches are rejected.
Tool failures come back as `isError: true` results; protocol failures as JSON-RPC errors.
"""
import json
import logging
import time

from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from . import tools
from .auth import configured_token, is_authorized, within_rate_limit

logger = logging.getLogger('apps.mcp')

SUPPORTED_PROTOCOL_VERSIONS = ('2025-06-18', '2025-03-26')
DEFAULT_PROTOCOL_VERSION = '2025-06-18'
SERVER_INFO = {'name': 'uniportal', 'version': '0.1.0'}
INSTRUCTIONS = (
    'Read-only access to the UniPortal academic catalogue: departments, courses, '
    'resources (with stored text and signed download links), exam papers with questions, '
    'chapters, and the file inbox. Start with list_courses or search_resources.'
)
ARG_SUMMARY_CHARS = 80

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RATE_LIMITED = -32001


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _json(body, status=200):
    return HttpResponse(
        json.dumps(body, ensure_ascii=False, separators=(',', ':')),
        content_type='application/json',
        status=status,
    )


def _result(msg_id, result):
    return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}


def _error(msg_id, code, message):
    return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': code, 'message': message}}


def _args_summary(arguments):
    summary = {}
    for key, value in arguments.items():
        text = value if isinstance(value, (int, float, bool)) or value is None else str(value)
        text = str(text)
        summary[key] = text if len(text) <= ARG_SUMMARY_CHARS else text[:ARG_SUMMARY_CHARS] + '…'
    return json.dumps(summary, ensure_ascii=False)


def _initialize(params):
    requested = params.get('protocolVersion')
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    return {
        'protocolVersion': version,
        'capabilities': {'tools': {'listChanged': False}},
        'serverInfo': SERVER_INFO,
        'instructions': INSTRUCTIONS,
    }


def _call_tool(params):
    name = params.get('name')
    if not isinstance(name, str) or not name:
        raise RpcError(INVALID_PARAMS, 'tools/call requires a tool name')
    if not tools.has_tool(name):
        raise RpcError(INVALID_PARAMS, f'Unknown tool: {name}')
    arguments = params.get('arguments')
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, 'arguments must be an object')

    started = time.monotonic()
    is_error = False
    try:
        text = json.dumps(tools.call_tool(name, arguments), ensure_ascii=False,
                          separators=(',', ':'), default=str)
    except tools.ToolError as exc:
        text, is_error = str(exc), True
    except Exception:
        # Details can include signed URLs or SQL, so the caller only sees a generic message.
        logger.exception('mcp tool failed: tool=%s', name)
        text, is_error = 'Internal error while running the tool.', True
    logger.info('mcp tool=%s args=%s duration_ms=%.1f is_error=%s',
                name, _args_summary(arguments), (time.monotonic() - started) * 1000, is_error)
    return {'content': [{'type': 'text', 'text': text}], 'isError': is_error}


def _dispatch(method, params):
    if method == 'initialize':
        return _initialize(params)
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': tools.tool_definitions()}
    if method == 'tools/call':
        return _call_tool(params)
    raise RpcError(METHOD_NOT_FOUND, 'Method not found')


@csrf_exempt
def mcp_view(request, token=''):
    # Off, wrong token, or a short MCP_TOKEN all look the same: 404, so the endpoint is not revealed.
    if not is_authorized(request, token):
        return HttpResponse(status=404)
    if request.method != 'POST':
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response
    if not within_rate_limit(configured_token()):
        logger.warning('mcp rate limit exceeded')
        return _json(_error(None, RATE_LIMITED, 'Rate limit exceeded'), status=429)

    try:
        body = request.body
    except RequestDataTooBig:
        return _json(_error(None, INVALID_REQUEST, 'Request body too large'), status=413)
    try:
        message = json.loads(body)
    except ValueError:
        return _json(_error(None, PARSE_ERROR, 'Parse error'), status=400)

    if isinstance(message, list):
        return _json(_error(None, INVALID_REQUEST, 'Batch requests are not supported'), status=400)
    if not isinstance(message, dict):
        return _json(_error(None, INVALID_REQUEST, 'Invalid JSON-RPC message'), status=400)

    msg_id = message.get('id')
    method = message.get('method')
    if method is None and ('result' in message or 'error' in message):
        # A client response to a server-initiated request. This server never sends one.
        return HttpResponse(status=202)
    if message.get('jsonrpc') != '2.0' or not isinstance(method, str):
        return _json(_error(msg_id, INVALID_REQUEST, 'Invalid JSON-RPC 2.0 request'), status=400)

    if 'id' not in message:
        # Notifications (including notifications/initialized) get no JSON-RPC reply.
        logger.info('mcp notification method=%s', method)
        return HttpResponse(status=202)

    params = message.get('params')
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _json(_error(msg_id, INVALID_PARAMS, 'params must be an object'))

    started = time.monotonic()
    try:
        result = _dispatch(method, params)
    except RpcError as exc:
        return _json(_error(msg_id, exc.code, exc.message))
    except Exception:
        logger.exception('mcp internal error method=%s', method)
        return _json(_error(msg_id, INTERNAL_ERROR, 'Internal error'))
    if method != 'tools/call':
        logger.info('mcp method=%s duration_ms=%.1f', method, (time.monotonic() - started) * 1000)
    return _json(_result(msg_id, result))
