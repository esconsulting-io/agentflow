"""HTTP translation for canonical Teams settings and identity operations."""

from app.domain_errors import http_domain_boundary
from framework.teams import identity, service
from framework.teams.service import list_bots as list_bots

current_user_email = http_domain_boundary(identity.current_user_email)
enroll_current_user = http_domain_boundary(service.enroll_current_user)
get_bot = http_domain_boundary(service.get_bot)
save_bot = http_domain_boundary(service.save_bot)
