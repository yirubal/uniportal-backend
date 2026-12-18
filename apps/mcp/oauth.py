"""OAuth transport endpoints; credentials belong to Uniportal staff accounts."""

import json
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from oauth2_provider.views import (
    TokenView,
    RevokeTokenView,
    DynamicClientRegistrationView,
    DynamicClientRegistrationManagementView,
)
from .auth import within_rate_limit
from .staff import StaffAuthorizationView


def enabled(view):
    def wrapped(request, *args, **kwargs):
        if not settings.MCP_STAFF_ENABLED:
            return HttpResponse(status=404)
        return view(request, *args, **kwargs)

    return wrapped


@enabled
def authorization_metadata(request):
    base = settings.MCP_PUBLIC_ORIGIN
    return JsonResponse(
        {
            "issuer": base,
            "authorization_endpoint": base + "/mcp-oauth/authorize/",
            "token_endpoint": base + "/mcp-oauth/token/",
            "revocation_endpoint": base + "/mcp-oauth/revoke/",
            "registration_endpoint": base + "/mcp-oauth/register/",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_basic",
                "client_secret_post",
            ],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": [
                "mcp:read",
                "mcp:prepare",
                "mcp:publish",
                "mcp:generate",
                "mcp:activate",
            ],
        }
    )


@enabled
def resource_metadata(request):
    return JsonResponse(
        {
            "resource": settings.MCP_PUBLIC_ORIGIN + "/mcp-staff",
            "authorization_servers": [settings.MCP_PUBLIC_ORIGIN],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [
                "mcp:read",
                "mcp:prepare",
                "mcp:publish",
                "mcp:generate",
                "mcp:activate",
            ],
        }
    )


@csrf_exempt
@enabled
def register(request):
    if not within_rate_limit(
        "oauth-registration:" + request.META.get("REMOTE_ADDR", "")
    ):
        return HttpResponse(status=429)
    if request.method == "POST":
        from .validators import valid_redirect

        try:
            metadata = json.loads(request.body)
            redirects = metadata.get("redirect_uris", [])
            if (
                not isinstance(redirects, list)
                or not redirects
                or not all(valid_redirect(uri) for uri in redirects)
            ):
                return JsonResponse({"error": "invalid_redirect_uri"}, status=400)
        except (ValueError, AttributeError):
            return JsonResponse({"error": "invalid_client_metadata"}, status=400)
    return DynamicClientRegistrationView.as_view()(request)


urlpatterns = [
    path("authorize/", enabled(StaffAuthorizationView.as_view()), name="authorize"),
    path("token/", csrf_exempt(enabled(TokenView.as_view())), name="token"),
    path(
        "revoke/", csrf_exempt(enabled(RevokeTokenView.as_view())), name="revoke-token"
    ),
    path("register/", register, name="dcr-register"),
    path(
        "register/<str:client_id>/",
        csrf_exempt(enabled(DynamicClientRegistrationManagementView.as_view())),
        name="dcr-register-management",
    ),
]
