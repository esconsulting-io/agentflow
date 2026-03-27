"""Shared GraphQL queries for integration record CRUD."""

CREATE_INTEGRATION_RECORD = """\
mutation CreateIntegrationRecord($objectType: RECORD_TYPE!, $fields: JSON!) {
  createIntegrationRecord(input: { objectType: $objectType, fields: $fields }) {
    success recordId error
  }
}"""

UPDATE_INTEGRATION_RECORD = """\
mutation UpdateIntegrationRecord($objectType: RECORD_TYPE!, $recordId: String!, $fields: JSON!) {
  updateIntegrationRecord(input: { objectType: $objectType, recordId: $recordId, fields: $fields }) {
    success recordId error
  }
}"""

DELETE_INTEGRATION_RECORD = """\
mutation DeleteIntegrationRecord($objectType: RECORD_TYPE!, $recordId: String!) {
  deleteIntegrationRecord(input: { objectType: $objectType, recordId: $recordId }) {
    success recordId error
  }
}"""

SEARCH_INTEGRATION_RECORDS = """\
query SearchIntegrationRecords($query: String!) {
  searchIntegrationRecords(input: { query: $query }) {
    id name type sourceRecord createdAt updatedAt
  }
}"""
