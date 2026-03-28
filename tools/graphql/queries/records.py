"""Shared GraphQL queries for integration record CRUD."""

CREATE_INTEGRATION_RECORD = """\
mutation CreateIntegrationRecord($objectType: RECORD_TYPE!, $fields: JSON!) {
  createIntegrationRecord(input: { objectType: $objectType, fields: $fields }) {
    success recordId error crmWritebackSuccess esIndexSuccess
  }
}"""

DELETE_INTEGRATION_RECORD = """\
mutation DeleteIntegrationRecord($objectType: RECORD_TYPE!, $recordId: String!) {
  deleteIntegrationRecord(input: { objectType: $objectType, recordId: $recordId }) {
    success recordId error crmWritebackSuccess esIndexSuccess
  }
}"""
