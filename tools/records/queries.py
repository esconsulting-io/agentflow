"""Shared GraphQL queries for Syncly record access."""

SEARCH_SYNCLY_ACCOUNTS_QUERY = """
query SearchSynclyAccounts($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    data {
      accountId
      accountName
      website
      revenue
      healthFlag
      customerStartDate
      renewalDate
      ownerUserIds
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
    pagination {
      offset
      limit
      total
    }
  }
}
"""

SEARCH_SYNCLY_OPPORTUNITIES_QUERY = """
query SearchSynclyOpportunities($input: SynclyOpportunitySearchInput!) {
  searchSynclyOpportunities(input: $input) {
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
    pagination {
      offset
      limit
      total
    }
  }
}
"""

SEARCH_SYNCLY_CONTACTS_QUERY = """
query SearchSynclyContacts($input: SynclyContactSearchInput!) {
  searchSynclyContacts(input: $input) {
    data {
      contactId
      firstName
      lastName
      email
      title
      phone
      accountId
      accountName
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

GET_ACCOUNT_QUERY = """
query GetSynclyAccount($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    accountId
    accountName
    website
    revenue
    healthFlag
    customerStartDate
    renewalDate
    ownerUserIds
    sourceRecord
    customFields
    metrics
    metricsAggregated
    initiatives
    engagementScores
    externalIds
    parentAccountId
    childAccountIds
    createdAt
    updatedAt
  }
}
"""

GET_CONTACT_QUERY = """
query GetSynclyContact($contactId: String!) {
  synclyContact(contactId: $contactId) {
    id
    firstName
    lastName
    email
    title
    phone
    accountId
    sourceRecord
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
  }
}
"""

GET_OPPORTUNITY_QUERY = """
query GetSynclyOpportunity($opportunityId: String!) {
  synclyOpportunity(opportunityId: $opportunityId) {
    id
    name
    stageName
    amount
    closeDate
    accountId
    isClosed
    isWon
    sourceRecord
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
  }
}
"""
