# Tool and Sub-Agent Metadata Checklist

Generated inventory for label/icon/doc/type-hint review.

## Sub-Agents

| Identifier | Label | Icon | Class Docstring | File |
|---|---|---|---|---|
| `EmailsAgent` | `Email` | `gmail` | yes | `Agents/agentflow/agents/emails_agent.py` |
| `MainAgent` | `Success Agent` | `command-line` | yes | `Agents/agentflow/agents/main_agent.py` |
| `MeetingsAgent` | `Calendar and Meetings` | `google_calendar` | yes | `Agents/agentflow/agents/meetings_agent.py` |
| `SalesforceAgent` | `CRM` | `salesforce` | yes | `Agents/agentflow/agents/salesforce_agent.py` |
| `SecretAgent` | `Word of the Day` | `book-open` | yes | `Agents/agentflow/agents/secret_agent.py` |
| `TasksAgent` | `Tasks` | `clipboard-document-check` | yes | `Agents/agentflow/agents/tasks_agent.py` |

## Tools

| Identifier | Label | Icon | Docstring | Uses Literal | File |
|---|---|---|---|---|---|
| `account_email_threads` | `List Account Email Threads` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `add_note_to_account` | `Add Account Note` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_notes.py` |
| `add_note_to_record` | `Add Record Note` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_notes.py` |
| `calculator` | `Calculator` | `calculator` | yes | yes | `Agents/agentflow/tools/basic/calculator.py` |
| `calendar_search` | `Search Calendar` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `cancel_reminder` | `Cancel Reminder` | `bell` | yes | no | `Agents/agentflow/tools/reminders/reminder_tools.py` |
| `company_news` | `Get Company News` | `news` | yes | no | `Agents/agentflow/tools/research/account_research/company_news.py` |
| `convert_text_to_structured_data` | `Convert Text to Structured Data` | `table` | yes | no | `Agents/agentflow/tools/basic/text_to_structured_data.py` |
| `create_meeting` | `Create Meeting` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `create_record` | `Create Salesforce Record` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/core.py` |
| `create_reminder` | `Create Reminder` | `bell_alert` | yes | no | `Agents/agentflow/tools/reminders/reminder_tools.py` |
| `create_task` | `` | `plus` | yes | yes | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `deep_research` | `Run Deep Research` | `document_magnifying_glass` | yes | no | `Agents/agentflow/tools/research/deep_research.py` |
| `delete_bot_for_meeting` | `Remove Meeting Bot` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `delete_meeting` | `Delete Meeting` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `delete_record` | `Delete Salesforce Record` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/core.py` |
| `delete_task` | `` | `trash` | yes | no | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `describe_object` | `Describe Object` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/configuration.py` |
| `describe_picklist` | `Describe Picklist` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_client.py` |
| `draft_email` | `Draft Email` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `edit_meeting_purpose` | `Edit Meeting Purpose` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `email_recipient_roles_analytics` | `Recipient Role Analytics` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `email_threads` | `List Email Threads` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `email_volume_analytics` | `Email Volume Analytics` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `emails` | `List Emails` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `fetch_company_filings_sec` | `Fetch SEC Filings` | `sec_seal` | yes | no | `Agents/agentflow/tools/research/account_research/sources/sec_edgar.py` |
| `fetch_company_news_newsapi` | `Fetch Company News` | `newspaper` | yes | no | `Agents/agentflow/tools/research/account_research/sources/news_api.py` |
| `fetch_company_web_results_google` | `Search Company Web Results` | `google` | yes | no | `Agents/agentflow/tools/research/account_research/sources/google_search.py` |
| `get_account_notes` | `Get Account Notes` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_notes.py` |
| `get_background_sub_agent_result` | `Background Task Status` | `clock` | yes | no | `Agents/agentflow/tools/internal/background_sub_agents.py` |
| `get_current_fiscal_quarter` | `Get Current Fiscal Quarter` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/opportunities.py` |
| `get_current_user_business_summary_from_mappings` | `Get Business Summary` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_current_weather` | `Get Current Weather` | `cloud` | yes | yes | `Agents/agentflow/tools/basic/weather.py` |
| `get_email` | `Get Email` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `get_meeting` | `Get Meeting` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `get_object_fields` | `Get Object Fields` | `salesforce` | yes | yes | `Agents/agentflow/tools/salesforce/core.py` |
| `get_object_relationships` | `Get Object Relationships` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_client.py` |
| `get_record` | `Get Salesforce Record` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/core.py` |
| `get_record_notes` | `Get Record Notes` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/salesforce_notes.py` |
| `get_reminder` | `Get Reminder` | `bell` | yes | no | `Agents/agentflow/tools/reminders/reminder_tools.py` |
| `get_rep_business_summary` | `Get Rep Business Summary` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/opportunities.py` |
| `get_rep_owned_accounts` | `Get Rep Accounts` | `salesforce` | yes | yes | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_salesforce_default_field_locators` | `Get Default Field Locators` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_salesforce_field_mappings` | `Get Field Mappings` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_salesforce_fiscal_quarters` | `Get Fiscal Quarters` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_salesforce_rep_hierarchy` | `Get Rep Hierarchy` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/context_tools.py` |
| `get_task` | `` | `document_text` | yes | no | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `get_transcript` | `Get Meeting Transcript` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `get_transcripts` | `List Meeting Transcripts` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `get_url_context` | `Get URL Context` | `globe_alt` | yes | no | `Agents/agentflow/tools/research/url_context.py` |
| `get_user_location` | `Get User Location` | `map_pin` | yes | yes | `Agents/agentflow/tools/basic/location.py` |
| `get_weather_forecast` | `Get Weather Forecast` | `cloud` | yes | yes | `Agents/agentflow/tools/basic/weather.py` |
| `link_meeting_to_record` | `Link Meeting to Record` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `list_directory` | `List Directory` | `folder` | yes | yes | `Agents/agentflow/tools/basic/file_operations.py` |
| `list_knowledge_bases` | `List Knowledge Bases` | `circle_stack` | yes | no | `Agents/agentflow/tools/internal/retrieval.py` |
| `list_reminders` | `List Reminders` | `bell` | yes | no | `Agents/agentflow/tools/reminders/reminder_tools.py` |
| `list_slack_channels` | `List Slack Channels` | `slack` | yes | no | `Agents/agentflow/tools/slack/slack_tools.py` |
| `list_tables` | `List Tables` | `duckdb` | yes | no | `Agents/agentflow/tools/data/load_data.py` |
| `list_tasks` | `` | `queue_list` | yes | no | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `list_youtube_videos` | `Get Video Details` | `youtube` | yes | no | `Agents/agentflow/tools/youtube/youtube_tools.py` |
| `load_data` | `Load Data` | `duckdb` | yes | no | `Agents/agentflow/tools/data/load_data.py` |
| `meeting_purposes` | `List Meeting Purposes` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `meetings` | `Search Meetings` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `my_recall_bot_settings` | `Get Recall Bot Settings` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `planning` | `Create Plan` | `queue_list` | yes | no | `Agents/agentflow/tools/internal/planning.py` |
| `post_meeting_notes_to_slack` | `Post Meeting Notes` | `slack` | yes | no | `Agents/agentflow/tools/slack/slack_tools.py` |
| `python_analysis` | `Python Analysis` | `python_brand` | yes | no | `Agents/agentflow/tools/data/python_analysis.py` |
| `python_runner` | `Run Python` | `python_brand` | yes | no | `Agents/agentflow/tools/data/python_runner.py` |
| `python_stats` | `Python Statistics` | `python_brand` | yes | no | `Agents/agentflow/tools/data/python_analysis.py` |
| `read_file` | `Read File` | `aws_s3` | yes | no | `Agents/agentflow/tools/basic/file_operations.py` |
| `reflection` | `Evaluate Response` | `magnifying_glass` | yes | no | `Agents/agentflow/tools/internal/reflection.py` |
| `retrieval` | `Search Knowledge Base` | `circle_stack` | yes | no | `Agents/agentflow/tools/internal/retrieval.py` |
| `run_soql_query` | `Run SOQL Query` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/core.py` |
| `schedule_bot_for_meeting` | `Schedule Meeting Bot` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `search_attachments` | `Search Attachments` | `aws_s3` | yes | no | `Agents/agentflow/tools/basic/file_operations.py` |
| `search_company_opencorporates` | `Search OpenCorporates` | `building_office` | yes | no | `Agents/agentflow/tools/research/account_research/sources/opencorporates.py` |
| `search_company_reddit` | `Search Reddit Mentions` | `chat_bubble_left_right` | yes | no | `Agents/agentflow/tools/research/account_research/sources/reddit.py` |
| `search_integration_records` | `Search Integration Records` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `search_web` | `Search Web` | `perplexity` | yes | no | `Agents/agentflow/tools/research/search_web.py` |
| `search_youtube_videos` | `Search YouTube` | `youtube` | yes | yes | `Agents/agentflow/tools/youtube/youtube_tools.py` |
| `send_email` | `Send Email` | `gmail` | yes | no | `Agents/agentflow/tools/emails/emails_tools.py` |
| `send_slack_message` | `Send Slack Message` | `slack` | yes | no | `Agents/agentflow/tools/slack/slack_tools.py` |
| `tenant_meeting_recording_settings` | `Get Recording Settings` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `toggle_task` | `` | `check_circle` | yes | no | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `unlink_meeting_to_record` | `Unlink Meeting from Record` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `update_meeting` | `Update Meeting` | `google_calendar` | yes | no | `Agents/agentflow/tools/meetings/meetings_tools.py` |
| `update_plan` | `Update Plan` | `pencil_square` | yes | yes | `Agents/agentflow/tools/internal/plan_update.py` |
| `update_record` | `Update Salesforce Record` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/core.py` |
| `update_task` | `` | `wrench_screwdriver` | yes | no | `Agents/agentflow/tools/tasks/tasks_tools.py` |
| `upsert_record` | `Upsert Salesforce Record` | `salesforce` | yes | no | `Agents/agentflow/tools/salesforce/configuration.py` |
| `write_file` | `Write File` | `document-text` | yes | no | `Agents/agentflow/tools/basic/file_operations.py` |
