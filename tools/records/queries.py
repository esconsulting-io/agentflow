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

LIST_VIEWS_QUERY = """
query ListViews {
  views {
    uuid
    name
    type
    filters
    locked
    accessType
    updatedAt
  }
}
"""

GET_VIEW_QUERY = """
query GetView($uuid: ID!) {
  view(uuid: $uuid) {
    uuid
    name
    type
    filters
    locked
    accessType
    createdAt
    updatedAt
  }
}
"""

METRIC_DRILLDOWN_QUERY = """
query MetricDrilldown($input: MetricDrilldownInput!) {
  metricDrilldown(input: $input) {
    config {
      uuid
      fieldId
      sourceDataType
      targetEntityType
      queryEngine
      timeField
      lookbackDays
      aggregationMethod
      filters
      sidebarType
      lastSyncedAt
    }
    meetings {
      uuid
      name
      startDateTime
      endDateTime
      timezone
      accounts {
        accountId
        accountName
      }
    }
    emailThreads {
      id
      numberOfEmails
      lastEmailTimestamp
      emails {
        emailId
        messageId
        subject
        direction
        messageTimestamp
        snippet
        from {
          email
        }
      }
    }
    total
    pagination {
      total
      offset
      limit
      hasMore
    }
  }
}
"""

UPSERT_FIELD_OBJECT_VALUE_MUTATION = """
mutation UpsertFieldObjectValue($input: UpsertFieldObjectValueInput!) {
  upsertFieldObjectValue(input: $input) {
    success
    outbox {
      ids
      status
      targetSourceSystems
    }
  }
}
"""

CREATE_RECORD_MUTATION = """
mutation CreateRecord($input: CreateRecordInput!) {
  createRecord(input: $input) {
    record
    objectType
    recordId
    outbox {
      ids
      status
      targetSourceSystems
    }
  }
}
"""

UPDATE_RECORD_MUTATION = """
mutation UpdateRecord($input: UpdateRecordInput!) {
  updateRecord(input: $input) {
    record
    objectType
    recordId
    outbox {
      ids
      status
      targetSourceSystems
    }
  }
}
"""

DELETE_RECORD_MUTATION = """
mutation DeleteRecord($input: DeleteRecordInput!) {
  deleteRecord(input: $input) {
    recordId
    objectType
    outbox {
      ids
      status
      targetSourceSystems
    }
  }
}
"""

BATCH_CREATE_RECORDS_MUTATION = """
mutation BatchCreateRecords($input: BatchCreateRecordsInput!) {
  batchCreateRecords(input: $input) {
    results {
      index
      ok
      id
      error
    }
    succeeded
    failed
  }
}
"""

BATCH_UPDATE_RECORDS_MUTATION = """
mutation BatchUpdateRecords($input: BatchUpdateRecordsInput!) {
  batchUpdateRecords(input: $input) {
    results {
      index
      ok
      id
      error
    }
    succeeded
    failed
  }
}
"""

BATCH_DELETE_RECORDS_MUTATION = """
mutation BatchDeleteRecords($input: BatchDeleteRecordsInput!) {
  batchDeleteRecords(input: $input) {
    results {
      index
      ok
      id
      error
    }
    succeeded
    failed
  }
}
"""

UPDATE_ACCOUNT_OWNER_MUTATION = """
mutation UpdateAccountOwner($input: UpdateAccountOwnerInput!) {
  updateAccountOwner(input: $input)
}
"""

UPDATE_CONTACT_ACCOUNT_MUTATION = """
mutation UpdateContactAccount($input: UpdateContactAccountInput!) {
  updateContactAccount(input: $input) {
    contactId
    accountId
    updatedAt
  }
}
"""

CREATE_CUSTOM_FIELD_MUTATION = """
mutation CreateCustomField($input: NewCustomFieldInput!) {
  createCustomField(input: $input) {
    id
    name
    label
    type
    targetTableName
    snowflakeColumnName
    snowflakeSynced
    options
    description
    fieldOptions {
      id
      value
      label
      orderIndex
      color
      icon
      isActive
    }
  }
}
"""

FIELD_BY_NAME_QUERY = """
query FieldByName($name: String!, $objectType: String!) {
  fieldByName(name: $name, objectType: $objectType) {
    id
    name
    label
    type
    metadata
    fieldOptions {
      id
      value
      label
    }
  }
}
"""

ENTITY_UPLOADS_QUERY = """
query EntityUploads($input: EntityUploadsInput!) {
  entityUploads(input: $input) {
    status
    data {
      uuid
      schemaUuid
      primaryId
      parentId
      data
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

CUSTOM_OBJECT_SCHEMAS_QUERY = """
query EntitySchemas($input: EntitySchemasInput!) {
  entitySchemas(input: $input) {
    uuid
    name
    slug
    hidden
    uploadType
    parentSchema
    settings
    childSchemas {
      uuid
      name
      slug
      hidden
      uploadType
      parentSchema
      settings
    }
  }
}
"""

CUSTOM_OBJECT_SCHEMA_QUERY = """
query EntitySchema($uuid: ID!) {
  entitySchema(uuid: $uuid) {
    uuid
    name
    slug
    hidden
    uploadType
    parentSchema
    settings
    childSchemas {
      uuid
      name
      slug
      hidden
      uploadType
      parentSchema
      settings
    }
  }
}
"""

SEARCH_QUERY_BY_OBJECT = {
    "accounts": SEARCH_SYNCLY_ACCOUNTS_QUERY,
    "contacts": SEARCH_SYNCLY_CONTACTS_QUERY,
    "opportunities": SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
}

SEARCH_OPERATION_BY_OBJECT = {
    "accounts": "SearchSynclyAccounts",
    "contacts": "SearchSynclyContacts",
    "opportunities": "SearchSynclyOpportunities",
}

SEARCH_PAYLOAD_KEY_BY_OBJECT = {
    "accounts": "searchSynclyAccounts",
    "contacts": "searchSynclyContacts",
    "opportunities": "searchSynclyOpportunities",
}

DETAIL_QUERY_BY_OBJECT = {
    "accounts": GET_ACCOUNT_QUERY,
    "contacts": GET_CONTACT_QUERY,
    "opportunities": GET_OPPORTUNITY_QUERY,
}

DETAIL_OPERATION_BY_OBJECT = {
    "accounts": "GetSynclyAccount",
    "contacts": "GetSynclyContact",
    "opportunities": "GetSynclyOpportunity",
}

DETAIL_PAYLOAD_KEY_BY_OBJECT = {
    "accounts": "synclyAccount",
    "contacts": "synclyContact",
    "opportunities": "synclyOpportunity",
}

DETAIL_ID_VARIABLE_BY_OBJECT = {
    "accounts": "accountId",
    "contacts": "contactId",
    "opportunities": "opportunityId",
}
