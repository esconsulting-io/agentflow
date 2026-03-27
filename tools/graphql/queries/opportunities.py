"""Shared GraphQL queries for opportunities."""

SEARCH_SYNCLY_OPPORTUNITIES = """\
query SearchSynclyOpportunities(
  $query: String
  $filters: JSON
  $sorting: JSON
  $offset: Int
  $limit: Int
) {
  searchSynclyOpportunities(input: {
    query: $query
    filters: $filters
    sorting: $sorting
    offset: $offset
    limit: $limit
  }) {
    data {
      opportunityId
      name
      stageName
      amount
      closeDate
      accountId
      accountName
      isClosed
      isWon
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination { offset limit total }
  }
}"""

SYNCLY_OPPORTUNITY = """\
query SynclyOpportunity($opportunityId: String!) {
  synclyOpportunity(opportunityId: $opportunityId) {
    id uuid name accountId
    sourceRecord customFields metrics externalIds
    createdAt updatedAt
  }
}"""
