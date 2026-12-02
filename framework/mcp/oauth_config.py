"""One deployment admission contract for outbound MCP OAuth."""

from config import settings as deployment_settings
from config.settings import local_development_features_enabled, settings
from framework.mcp.models import validate_https_url
from framework.oauth.protocol import url_origin, validate_url_in_origin_allowlist
from framework.utils.conversation_links import conversation_url


def oauth_callback_url() -> str:
    callback = settings.MCP_OAUTH_PUBLIC_CALLBACK_URL
    if not callback and settings.AGENT_MCP_PUBLIC_BASE_URL:
        callback = settings.AGENT_MCP_PUBLIC_BASE_URL.rstrip("/") + "/api/v1/mcp/oauth/callback"
    if not callback:
        raise ValueError("MCP OAuth requires MCP_OAUTH_PUBLIC_CALLBACK_URL or AGENT_MCP_PUBLIC_BASE_URL")
    callback = validate_url_in_origin_allowlist(
        callback,
        allowed_origins_raw=settings.MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS or url_origin(callback),
        setting_name="MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS",
    )
    if not local_development_features_enabled():
        callback = validate_https_url(callback, field_name="MCP_OAUTH_PUBLIC_CALLBACK_URL")
    return callback


def oauth_completion_origins(*, tenant_id: str | None = None) -> str:
    origins = settings.MCP_OAUTH_COMPLETION_ORIGINS
    if not origins and deployment_settings.WEB_BASE_URL is not None:
        origins = url_origin(conversation_url(deployment_settings.WEB_BASE_URL, "", tenant_id=tenant_id))
    if not origins.strip():
        raise ValueError("MCP OAuth requires MCP_OAUTH_COMPLETION_ORIGINS or AGENTFLOW_WEB_BASE_URL")
    for origin in origins.split(","):
        representative = origin.strip().replace("https://*.", "https://configuration-check.")
        validate_url_in_origin_allowlist(
            representative,
            allowed_origins_raw=origin,
            setting_name="MCP_OAUTH_COMPLETION_ORIGINS",
        )
        if not local_development_features_enabled():
            validate_https_url(representative, field_name="MCP_OAUTH_COMPLETION_ORIGINS")
    return origins


def validate_mcp_oauth_configuration(*, tenant_id: str | None = None) -> None:
    oauth_callback_url()
    oauth_completion_origins(tenant_id=tenant_id)


def explicit_mcp_oauth_configuration() -> bool:
    return bool(
        settings.MCP_OAUTH_PUBLIC_CALLBACK_URL
        or settings.MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS
        or settings.MCP_OAUTH_COMPLETION_ORIGINS
    )
