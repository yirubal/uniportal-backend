from django.apps import AppConfig
from django.core.checks import Error, register
from django.conf import settings
from urllib.parse import urlsplit


class McpConfig(AppConfig):
    name = "apps.mcp"

    def ready(self):
        register()(check_staff_configuration)


def check_staff_configuration(app_configs, **kwargs):
    if not settings.MCP_STAFF_ENABLED:
        return []
    origin = urlsplit(settings.MCP_PUBLIC_ORIGIN)
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.path
        or origin.query
        or origin.fragment
        or origin.username
        or origin.password
    ):
        return [
            Error(
                "MCP_PUBLIC_ORIGIN must be an HTTPS origin without a path or credentials.",
                id="mcp.E001",
            )
        ]
    return []
