"""Shared GraphQL documents for email operations."""

# Match the Syncly API EmailSendResponse schema exactly
# (/Syncly/api/src/gql/definitions/integrations/email.ts). Fields such as
# provider_message_id, integration_uuid, provider, and action_handle are not
# exposed by that GraphQL type.
SEND_EMAIL_MUTATION = """
mutation SendEmail($input: SendEmailInput!) {
  sendEmail(input: $input) {
    success
    message_id
    thread_id
    message
  }
}
"""
