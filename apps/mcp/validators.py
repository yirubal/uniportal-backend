from oauth2_provider.oauth2_validators import OAuth2Validator


def valid_redirect(uri):
    from urllib.parse import urlsplit

    if not isinstance(uri, str):
        return False
    try:
        value = urlsplit(uri)
        return bool(
            value.hostname
            and not value.username
            and not value.password
            and not value.fragment
            and (
                value.scheme == "https"
                or (value.scheme == "http" and value.hostname in ("127.0.0.1", "::1"))
            )
        )
    except ValueError:
        return False


class StaffOAuthValidator(OAuth2Validator):
    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        return valid_redirect(redirect_uri) and super().validate_redirect_uri(
            client_id, redirect_uri, request, *args, **kwargs
        )

    def validate_grant_type(
        self, client_id, grant_type, client, request, *args, **kwargs
    ):
        return grant_type in (
            "authorization_code",
            "refresh_token",
        ) and super().validate_grant_type(
            client_id, grant_type, client, request, *args, **kwargs
        )

    def validate_response_type(
        self, client_id, response_type, client, request, *args, **kwargs
    ):
        return response_type == "code" and super().validate_response_type(
            client_id, response_type, client, request, *args, **kwargs
        )

    def validate_bearer_token(self, token, scopes, request):
        # TLS terminates at Railway. Validate against the configured resource URI,
        # not the internal HTTP scheme, and only for our two exact MCP paths.
        from urllib.parse import urlsplit
        from django.conf import settings

        parsed = urlsplit(request.uri)
        public = urlsplit(settings.MCP_PUBLIC_ORIGIN)
        if parsed.netloc == public.netloc and parsed.path in (
            "/mcp-staff",
            "/mcp-staff/",
        ):
            request.uri = settings.MCP_PUBLIC_ORIGIN + "/mcp-staff"
        return super().validate_bearer_token(token, scopes, request)
