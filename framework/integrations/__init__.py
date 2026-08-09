"""First-party integration manifest registry and runtime helpers."""

from framework.integrations.shared_graphql_provider import GraphQLSharedIntegrationProvider
from framework.integrations.shared_provider import register_shared_integration_provider

register_shared_integration_provider(GraphQLSharedIntegrationProvider())
