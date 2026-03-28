"""Shared GraphQL queries for field operations."""

UPSERT_FIELD_OBJECT_VALUE = """\
mutation UpsertFieldObjectValue(
  $fieldUuid: String!
  $objectType: String!
  $objectUuid: String!
  $value: String!
) {
  upsertFieldObjectValue(input: {
    fieldUuid: $fieldUuid
    objectType: $objectType
    objectUuid: $objectUuid
    value: $value
  }) {
    success
    crmWritebackSuccess
    esIndexSuccess
  }
}"""

FIELD_BY_NAME = """\
query FieldByName($name: String!, $objectType: String!) {
  fieldByName(name: $name, objectType: $objectType) {
    id name label type metadata fieldOptions { id name label }
  }
}"""

GET_FIELD_OBJECT_VALUE = """\
query GetFieldObjectValue($fieldId: Int!, $objectUuid: String!) {
  getFieldObjectValue(fieldId: $fieldId, objectUuid: $objectUuid) {
    value
  }
}"""

GET_FIELD_MAPPINGS = """\
query GetFieldMappings($targetTableName: String!) {
  getFieldMappings(targetTableName: $targetTableName) {
    id name label type crmApiFieldName sourceFieldPath
    metadata options
  }
}"""
