"""
Salesforce Endpoints (deprecated).

The @-mention search has moved to Syncly ES-backed search via the Core API
GraphQL layer (searchSynclyAccounts/Contacts/Opportunities). This router
is kept empty to avoid breaking the app mount in asgi.py.
"""

from fastapi import APIRouter

router = APIRouter(
    prefix="/sfdc",
    tags=["salesforce"],
)
