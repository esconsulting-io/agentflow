"""HTTP authorization; background consumers use the canonical framework guards."""

from app.domain_errors import http_domain_boundary
from framework.conversations import access_control_service

require_conversation_access = http_domain_boundary(access_control_service.require_conversation_access)
require_attachment_upload_access = http_domain_boundary(access_control_service.require_attachment_upload_access)
