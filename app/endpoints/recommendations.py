"""On-demand account recommendation generation for the Core API.

Headless, machine-authenticated endpoint that runs the dedicated recommendation
generator for a single account in system context (no user). The generator
persists the recommendations via ``upsertGeneratedRecommendations``; the Core
API assigns each to the account owner. The Core API calls this synchronously,
e.g. when a user opens an account that has no recommendations yet.
"""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import (
    MACHINE_RECOMMENDATIONS_GENERATE_SCOPE,
    require_scoped_machine_principal,
)
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import main_agent_usage_attribution
from tools.research.account_research.account_recommendations import generate_recommendations_for_account

logger = get_logger()

router = APIRouter(prefix="/recommendations", tags=["recommendations"])


class GenerateRecommendationsRequest(BaseModel):
    account_id: str = Field(..., min_length=1, description="The Syncly account ID to generate recommendations for.")


@router.post("/generate")
async def generate_recommendations(
    request: GenerateRecommendationsRequest,
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Generate and persist recommendations for one account in system context."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_RECOMMENDATIONS_GENERATE_SCOPE,
        detail="Recommendation generation endpoint requires a machine principal.",
    )

    # Machine principal carries no bearer token, so downstream GraphQL runs in
    # system context (internal proxy auth on the tenant) and the Core API
    # assigns each recommendation to the account owner.
    await set_request_tool_context(current_user=current_principal, credentials=credentials)

    try:
        with main_agent_usage_attribution():
            # This endpoint is the explicit user/Core-triggered "generate" action
            # (the SPA refresh path reaches generation through it), so it always
            # regenerates. The freshness gate applies to the agent-tool path, whose
            # callers opt into caching via force_refresh=False.
            result = await generate_recommendations_for_account(request.account_id, force_refresh=True)
    except ToolError as exc:
        logger.warning(
            f"On-demand recommendation generation failed for account {request.account_id}: {exc}",
            event="recommendations.generate_failed",
            data={"account_id": request.account_id, "error_type": exc.error_type},
        )
        status_code = 404 if exc.error_type == "NOT_FOUND" else 422
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except (ValueError, TypeError, KeyError) as exc:
        # Malformed generator output / contract violation — a client-correctable
        # bad request rather than an unhandled server fault.
        logger.warning(
            f"On-demand recommendation generation returned malformed data for account {request.account_id}: {exc}",
            event="recommendations.generate_malformed",
            data={"account_id": request.account_id},
        )
        raise HTTPException(status_code=422, detail="Recommendation generation returned malformed data.") from exc
    except Exception as exc:  # noqa: BLE001 — map any other failure to a clean 500 instead of a raw stack trace
        logger.error(
            f"On-demand recommendation generation crashed for account {request.account_id}: {exc}",
            event="recommendations.generate_error",
            data={"account_id": request.account_id},
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to generate recommendations.") from exc

    return {"account_id": result["account_id"], "recommendations": result["recommendations"]}
