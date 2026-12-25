"""HTTP lane-admission translation; worker execution remains framework-owned."""

from agentflow_core.app.domain_errors import http_domain_boundary
from agentflow_core.workers import agent_lab_dispatch_jobs

claim_lane_in_session = http_domain_boundary(agent_lab_dispatch_jobs.claim_lane_in_session)
enqueue_lane_in_session = http_domain_boundary(agent_lab_dispatch_jobs.enqueue_lane_in_session)
