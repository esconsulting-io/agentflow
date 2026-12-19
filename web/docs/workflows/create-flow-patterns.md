# Acorn create flow patterns

The [full-page](https://esconsulting.bugspray.io/next/blueprints/bp_bd1564fb982c4b91b07d), [drawer](https://esconsulting.bugspray.io/next/blueprints/bp_f0db9f0f4be6487ca58f), and [dialog](https://esconsulting.bugspray.io/next/blueprints/bp_c604a434d39549528553) blueprints choose the surface. The patterns below describe what goes inside it.

**New agent** opens a Name and Description dialog from the Agents list. Creation resolves the workspace model and tenant guardrail defaults and opens the saved agent's Config page for further settings. Bookmarks to `/configuration/agents/new` and its former section URLs open the same dialog and keep the current scope and list query.

## Design graph

An item links to its create workflow. The workflow uses a surface pattern and owns its fields, branches, submission, and recovery. The pattern owns layout and action placement. The shared Acorn Form owns field labels and validation.

| Item | Create workflow | Surface pattern | App map region |
| --- | --- | --- | --- |
| Experiment | Create experiment | Full-page create form | `experiment-create` |
| Knowledge base | Create knowledge base | Drawer create form | `knowledge-base-create` |
| Workspace file | Upload files | Drawer create form | `workspace-file-upload` |
| Agent | Create agent | Dialog create form | `agent-create-dialog` |
| Artifact type | Describe new artifact | Dialog create form | `artifact-create` |

The experiment modes distinguish the three experiment types and the source-turn handoff. The knowledge base modes distinguish file upload and website ingestion. Artifact intake hands its draft to chat, where authoring continues. The Add a tag preview demonstrates a dialog that completes creation in one step.

| Pattern | When to use it | Component and behavior |
| --- | --- | --- |
| **Primary choice** | The first decision changes what the user needs to provide or what gets created. | Use Acorn Radio Group with horizontal radio tiles for a short set of mutually exclusive, described options. Match the tile title to the form field label typography. Use a native group label, visible selection, and keyboard operation. Use a default when it is safe and meaningful. Allow the tiles to wrap at narrow widths. |
| **Conditional fields** | A choice makes some questions relevant only to that branch. | Place the active fields immediately below their controlling choice. Use the appropriate Acorn controls, including File Upload for file sources. Preserve each branch’s draft while switching. Validate and submit only the active branch. Keep shared questions in the same place. |
| **Question section** | Several fields answer one question or belong to one topic, such as Source, Details, or Experiment Agents. | Use an Acorn Content Section with a descriptive heading above the fields. Use Acorn’s default control size, 16 px between fields, and 32 px between full-page or drawer sections. Use a fieldset and legend for controls that form one question. |
| **Progressive disclosure** | Optional settings have usable defaults and most users can complete the form without changing them. | Use the regular Acorn Disclosure in `CreateFormDisclosure`, with a compact summary and trailing chevron. Start closed and show the current value. Align revealed controls with the form fields, preserve edits on collapse, and expand before focusing an invalid child. Keep required decisions and errors affecting completion visible. |
| **Actions** | The user can commit, dismiss, or continue. | Offer one primary action named for the result, such as **Create source**. Pin it in the drawer or dialog footer. Use one accessible **Close** icon in the header and route it through the same draft check as Escape. Use **Continue** only for an additional step and name the final action for the actual commit. Confirm dismissal if it would lose meaningful work. Return focus to the launcher on modal dismissal. |
| **Feedback and recovery** | The form has incomplete input, submits, or receives a result. | Use field-level errors for fixable input and a form-level Acorn Inline Alert for request failures. Announce pending and confirmed results. Keep the draft on rejection. If the result is unknown, give the user an explicit status check before another submission. |

## Composition by surface

| Blueprint | Pattern composition |
| --- | --- |
| Full page | Put the 20 px form title above the first question in a centered column up to 680 px. Use 16 px section headings. Include a primary choice, branches, and advanced disclosure where they simplify the task. Keep the current experiment setup and entered values in view as the user moves between steps. |
| Drawer | Keep the title in the drawer header. Show the most important choice and its active fields first. Use short question sections and optional disclosure where needed. Keep validation and feedback in the scrolling body. Put the task action in the drawer footer and dismissal in the header. An existing-record drawer with explicit Save uses its shared floating save bar. |
| Dialog | Use one group of one to three straightforward fields, a task title, a single commit, and nearby feedback. Use Acorn’s top-right close icon as the sole dismissal control and keep the primary action in the footer. The close icon and Escape both follow the same draft-dismissal policy. Choose a drawer when users need source selection, separate sections, or advanced options. |

## Reference examples

- **Chat Rename.** Use the dialog header Close and keep Save in the footer. The previous layout put Cancel beside Save even though the header already had a Close icon. Use Keep editing and Discard changes in the separate confirmation for an edited name.
- **Skill Import.** Put Save in the native drawer footer so it remains reachable while reviewing the package. The previous drawer used footer Cancel as its sole dismissal. Use the drawer header Close.
- **Question sets.** Put Add question in the Questions section action slot, Edit in the affected row, and Save question set in the companion footer. The Evaluations page uses its shared title action for New question set when the Question sets tab is active.

## App entry points

| Surface | Where it is used |
| --- | --- |
| Full page | New agents, experiments, evaluations, question sets, Wiki pages, and saved memories. The memory form uses this surface to keep workspace navigation and guarded departure available during creation. |
| Drawer | File upload, knowledge bases, mention types, skill import review, tool modules, MCP servers, custom integrations, prompt blocks, and question import. |
| Dialog | Artifact intake, scope creation, creating agents from tested configurations, and choosing files for a parent draft or an immediate upload. |

Chat-assisted authoring uses its conversation and draft preview together. Inline additions that belong to an existing unsaved form stay with that form.

## Submission and dismissal states

| State | Visible treatment | Available action |
| --- | --- | --- |
| Editing | Display the relevant fields and defaults. | Edit, submit, or cancel. |
| Invalid | Explain each error beside its field. Open any relevant disclosure and focus the first invalid field. | Correct the fields and submit. |
| Submitting | Announce progress and pause edits and duplicate commits. | Wait or close if the operation can safely continue. |
| Created | Confirm the created item by name in the result view or originating surface. | Continue from the newly created item or the collection. |
| Rejected | Show what failed and retain the draft. | Fix the problem or retry when it is safe. |
| Unconfirmed | Explain that the result is unknown and retain the draft. | Check creation status before another commit. |
| Canceled | Return to the originating surface. Restore focus for drawer and dialog. | Start a new draft. |

The [interactive preview](http://127.0.0.1:5366/prototypes/create-flows/#patterns) combines the patterns in one knowledge source drawer. Switch between file and website sources to see draft retention. Use Website URL to try Crawl settings and validation inside a collapsed section. Set **Sample outcome** before opening the drawer to exercise confirmed creation, rejection, or status recovery. The preview simulates submission and creates no stored items.
