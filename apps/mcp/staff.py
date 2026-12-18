"""Staff OAuth endpoint and session-authenticated human review."""

import json
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_http_methods
from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from oauth2_provider.views import AuthorizationView
from .auth import within_rate_limit
from .models import Mutation, PublicationApproval
from .mutations import PERMISSIONS, SCOPES, allowed, digest, mutate, snapshot
from .tools import ToolError, tool_definitions
from .views import RpcError, _dispatch, _error, _json, _result
from . import generation
from . import activation


class StaffAuthorizationView(AuthorizationView):
    login_url = "/admin/login/"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not (
            request.user.is_active and request.user.is_staff
        ):
            return HttpResponse(status=403)
        return super().dispatch(request, *args, **kwargs)


COMMON = {"request_id": {"type": "string", "format": "uuid"}}
RESOURCE = {
    "resource_id": {"type": "integer", "minimum": 1},
    "revision": {"type": "string"},
}
COURSES = {
    "course_codes": {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": 50,
    }
}
WRITE_SCHEMAS = {
    "prepare_resource": (
        "Prepare an inbox document as a pending resource. Never publishes.",
        COMMON
        | COURSES
        | {
            "inbox_id": {"type": "integer", "minimum": 1},
            "title": {"type": "string", "maxLength": 500},
            "file_type": {
                "type": "string",
                "enum": ["lecture_note", "module", "worksheet"],
            },
            "access_level": {"type": "string", "enum": ["free", "premium"]},
        },
    ),
    "assign_resource": (
        "Replace the courses of a pending resource using its current revision.",
        COMMON | RESOURCE | COURSES,
    ),
    "request_resource_status": (
        "Request publication or rejection. A human must open the returned review link and approve.",
        COMMON
        | RESOURCE
        | {"status": {"type": "string", "enum": ["published", "rejected"]}},
    ),
}


def definitions(user, scopes, session=None):
    result = (
        tool_definitions()
        if user.has_perms(
            [
                "content.view_resource",
                "content.view_fileinbox",
                "content.view_course",
                "content.view_department",
                "quiz.view_exampaper",
                "quiz.view_question",
                "quiz.view_chapter",
            ]
        )
        else []
    )
    result.append(
        {
            "name": "review_resource",
            "description": "Read resource details and its revision before a staff mutation.",
            "inputSchema": {
                "type": "object",
                "properties": {"resource_id": {"type": "integer", "minimum": 1}},
                "required": ["resource_id"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        }
    ) if user.has_perm("content.view_resource") else None
    for name, (description, properties) in WRITE_SCHEMAS.items():
        if allowed(user, name, scopes):
            result.append(
                {
                    "name": name,
                    "description": description,
                    "inputSchema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                    "annotations": {
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "idempotentHint": True,
                    },
                }
            )
    return (
        result
        + generation.definitions(user, scopes)
        + activation.definitions(user, scopes, session)
    )


@csrf_exempt
def staff_mcp(request):
    if not settings.MCP_STAFF_ENABLED:
        return HttpResponse(status=404)
    # The canonical origin is configured, never inferred from untrusted headers.
    origin = request.headers.get("Origin")
    if origin and origin not in settings.MCP_ALLOWED_ORIGINS:
        return HttpResponse(status=403)
    auth = OAuth2Authentication().authenticate(request)
    resource = settings.MCP_PUBLIC_ORIGIN + "/mcp-staff"
    if not auth or resource not in (auth[1].resource or []):
        response = HttpResponse(status=401)
        response["WWW-Authenticate"] = (
            f'Bearer resource_metadata="{settings.MCP_PUBLIC_ORIGIN}/.well-known/oauth-protected-resource"'
        )
        return response
    user, token = auth
    scopes = set(token.scope.split())
    if not user or not user.is_active or not user.is_staff or "mcp:read" not in scopes:
        return HttpResponse(status=403)
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response
    if not within_rate_limit(f"staff:{user.pk}"):
        return HttpResponse(status=429)
    try:
        message = json.loads(request.body)
    except (ValueError, UnicodeError):
        return _json(_error(None, -32700, "Parse error"), 400)
    try:
        session = activation.find_session(request, user, token)
    except ToolError:
        return HttpResponse(status=404)
    if (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and "id" in message
        and "method" not in message
        and ("result" in message or "error" in message)
    ):
        try:
            activation.answer(user, scopes, session, message)
            return HttpResponse(status=202)
        except ToolError:
            return HttpResponse(status=400)
        except Exception:
            return HttpResponse(status=500)
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or not isinstance(message.get("method"), str)
    ):
        return _json(_error(None, -32600, "Invalid request"), 400)
    if "id" not in message:
        if session and message.get("method") == "notifications/cancelled":
            params = message.get("params", {})
            if isinstance(params, dict) and "requestId" in params:
                activation.cancel(session, params["requestId"])
        return HttpResponse(status=202)
    ident, method, params = message["id"], message["method"], message.get("params", {})
    if not isinstance(params, dict):
        return _json(_error(ident, -32602, "params must be an object"))
    if method == "tools/list":
        return _json(_result(ident, {"tools": definitions(user, scopes, session)}))
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in {
            t["name"] for t in definitions(user, scopes, session)
        }:
            return _json(
                _error(ident, -32602, "Tool unavailable or permission missing")
            )
        if not isinstance(args, dict):
            return _json(_error(ident, -32602, "arguments must be an object"))
        if name == "request_practice_activation":
            if "text/event-stream" not in request.headers.get("Accept", ""):
                return _json(
                    _error(
                        ident,
                        -32602,
                        "Activation requires an MCP client supporting SSE and form elicitation",
                    )
                )
            try:
                item = activation.prepare(user, scopes, session, args, ident)
                return activation.stream(item, ident)
            except ToolError as exc:
                return _json(
                    _result(
                        ident,
                        {
                            "content": [{"type": "text", "text": str(exc)}],
                            "isError": True,
                        },
                    )
                )
            except Exception:
                return _json(_error(ident, -32603, "Internal error"))
        if name in PERMISSIONS or name in (
            "review_resource",
            "queue_practice_paper",
            "get_generation_job",
        ):
            try:
                if name in ("queue_practice_paper", "get_generation_job"):
                    result = generation.call(user, scopes, name, args)
                elif name == "review_resource":
                    from apps.content.models import Resource
                    from .mutations import positive_id

                    if set(args) != {"resource_id"}:
                        raise ToolError("Only resource_id is accepted")
                    obj = Resource.objects.filter(
                        pk=positive_id(args, "resource_id")
                    ).first()
                    if obj is None:
                        raise ToolError("Resource not found")
                    value = snapshot(obj)
                    result = {"resource": value, "revision": digest(value)}
                else:
                    result = mutate(user, scopes, name, args)
                    if "approval_path" in result:
                        result = result | {
                            "approval_url": settings.MCP_PUBLIC_ORIGIN
                            + result["approval_path"]
                        }
                return _json(
                    _result(
                        ident,
                        {
                            "content": [{"type": "text", "text": json.dumps(result)}],
                            "isError": False,
                        },
                    )
                )
            except ToolError as exc:
                return _json(
                    _result(
                        ident,
                        {
                            "content": [{"type": "text", "text": str(exc)}],
                            "isError": True,
                        },
                    )
                )
            except Exception:
                return _json(_error(ident, -32603, "Internal error"))
    try:
        result = _dispatch(method, params)
        if method == "initialize":
            result["instructions"] = (
                "Staff catalogue access. Prepare resources and draft practice papers, inspect generation progress, and request human publication review. When available, request_practice_activation collects the user's confirmation through the MCP client. Never fabricate confirmation responses, approve review pages, or activate papers through another route on the user's behalf."
            )
            session = activation.new_session(
                user, token, params | {"protocolVersion": result["protocolVersion"]}
            )
            response = _json(_result(ident, result))
            if session:
                response["Mcp-Session-Id"] = str(session.pk)
            return response
        return _json(_result(ident, result))
    except RpcError as exc:
        return _json(_error(ident, exc.code, exc.message))
    except Exception:
        return _json(_error(ident, -32603, "Internal error"))


@staff_member_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def review(request, approval_id):
    if not settings.MCP_STAFF_ENABLED:
        return HttpResponse(status=404)
    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=request.user.pk)
        approval = get_object_or_404(
            PublicationApproval.objects.select_for_update(), pk=approval_id, actor=user
        )
        if (
            not user.is_active
            or not user.is_staff
            or not user.has_perms(PERMISSIONS["request_resource_status"])
        ):
            return HttpResponse(status=403)
        from apps.content.models import Resource

        resource = Resource.objects.select_for_update().get(pk=approval.resource_id)
        current = snapshot(resource)
        if (
            approval.completed_at
            or approval.expires_at <= timezone.now()
            or digest(current) != approval.revision
        ):
            return HttpResponse(
                "This approval expired, was used, or the resource changed. Request a new review.",
                status=409,
            )
        if request.method == "POST":
            if request.POST.get("decision") != "approve":
                return HttpResponse("Approval was not submitted.", status=400)
            resource.status = approval.target_status
            resource.save(update_fields=["status", "updated_at"])
            approval.completed_at = timezone.now()
            approval.save(update_fields=["completed_at"])
            Mutation.objects.create(
                actor=user,
                operation="approve_resource_status",
                request_id=approval.pk,
                argument_hash=approval.revision,
                before=current,
                after=snapshot(resource),
                result={"status": resource.status},
            )
            return render(request, "mcp/review_complete.html", {"resource": resource})
        return render(
            request,
            "mcp/review.html",
            {
                "approval": approval,
                "resource": resource,
                "courses": current["course_codes"],
            },
        )
