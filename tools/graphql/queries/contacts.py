"""Shared GraphQL queries for contacts."""

SEARCH_SYNCLY_CONTACTS = """\
query SearchSynclyContacts(
  $search: String
  $filters: JSON
  $sorting: JSON
  $offset: Int
  $limit: Int
) {
  searchSynclyContacts(input: {
    search: $search
    filters: $filters
    sorting: $sorting
    offset: $offset
    limit: $limit
  }) {
    data {
      contactId
      firstName
      lastName
      email
      title
      phone
      accountId
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination { offset limit total }
  }
}"""

SYNCLY_CONTACT = """\
query SynclyContact($contactId: String!) {
  synclyContact(contactId: $contactId) {
    id uuid name email accountId
    sourceRecord customFields metrics externalIds
    createdAt updatedAt
  }
}"""

UPDATE_CONTACT_ACCOUNT = """\
mutation UpdateContactAccount($contactId: ID!, $accountId: ID) {
  updateContactAccount(contactId: $contactId, accountId: $accountId) {
    contactId accountId updatedAt
  }
}"""
