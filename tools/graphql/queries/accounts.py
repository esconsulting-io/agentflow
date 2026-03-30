"""Shared GraphQL queries for accounts."""

SEARCH_SYNCLY_ACCOUNTS = """\
query SearchSynclyAccounts(
  $query: String
  $filters: JSON
  $sorting: JSON
  $repIds: [String!]
  $offset: Int
  $limit: Int
) {
  searchSynclyAccounts(input: {
    query: $query
    filters: $filters
    sorting: $sorting
    repIds: $repIds
    offset: $offset
    limit: $limit
  }) {
    data {
      accountId
      accountName
      website
      revenue
      healthFlag
      customerStartDate
      renewalDate
      ownerUserId
      ownerUserIds
      owners {
        userId
      }
      externalIds
      customFields
      metrics
      metricsAggregated
      initiatives
      engagementScores
      parentAccountId
      childAccountIds
      updatedAt
    }
    pagination { offset limit total }
  }
}"""

SYNCLY_ACCOUNT = """\
query SynclyAccount($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    id uuid name domain ownerUserId
    sourceRecord customFields metrics metricsAggregated initiatives externalIds
    createdAt updatedAt
  }
}"""
