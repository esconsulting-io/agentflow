"""Shared GraphQL queries for entity uploads (custom/zero-copy data)."""

ENTITY_UPLOADS = """\
query EntityUploads(
  $entityUuid: String!
  $parentId: String
  $accountUuid: String
  $filters: JSON
  $sorting: JSON
  $offset: Int
  $limit: Int
  $fetchChildSchema: Boolean
) {
  entityUploads(
    entityUuid: $entityUuid
    parentId: $parentId
    accountUuid: $accountUuid
    filters: $filters
    sorting: $sorting
    offset: $offset
    limit: $limit
    fetchChildSchema: $fetchChildSchema
  ) {
    status
    data {
      uuid
      schemaUuid
      primaryId
      parentId
      data
    }
    pagination { offset limit total }
  }
}"""
