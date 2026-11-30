# Save a response as an evaluation question

For a completed response, tenant administrators can choose **More response actions → Add to question set**.
In a normal conversation, choose **More message actions → Add to question set** on a completed saved answer.
That action uses the exact persisted user message that produced the answer, rather than guessing from nearby turns.
Review the saved prompt and the proposed reference answer, then choose an existing saved question set. The reference
is editable human judging guidance; the model's answer is not automatically accepted as ground truth. Add any facts
needed for the question to stand alone. Prior conversation context and attachment contents are not copied.

The drawer shows the row's accepted tool policy and the exact recorded mock outputs. Those mocks are copied using
the normal question-set validation and save endpoint. Missing historical policy remains historical live execution;
no fixture is invented. The Lab isolation mode is not transferred to the question set. Its selected evaluation
environment still governs unmocked calls, and the drawer shows that environment before save. Saving never starts
an evaluation or executes a tool.

Question sets are visible to tenant members. The reviewed prompt, reference and mock outputs become independent
saved dataset content under the existing dataset retention and deletion controls. The preparation endpoint does not
resolve integration credentials or read hidden conversation context or source attachment records.

The existing item writer enforces the exact current dataset revision. The UI preserves its microsecond timestamp
without a JavaScript Date conversion. Stable item and scenario identities bind the source row, destination and
reviewed question/reference variant. After an ambiguous response, check the saved item's exact contents rather than
posting another item. Reopening the same reviewed copy reuses that identity; a separately reviewed reference can
be saved as another scenario. Concurrent changes never silently replace an existing question.

Both workflows send a source receipt containing its kind, conversation/part identifiers and a content fingerprint.
The same item-write transaction rechecks current scoped source access and the current locked source, preserves
recorded mock outputs, and verifies the scenario's source identity. An edited source returns a conflict; revoked
access returns not found. Review the source again before making a new copy. Existing reviewed dataset copies retain
their independent dataset access and retention rules. Manual dataset authoring continues through the same writer.

Target lists load fifty entries at a time. Selecting a target reads one current snapshot; copying a row reads only
that authorized session and exact scoped summary part. No conversation history scan or provider traffic is added.

This implements both the Lab-row and production-turn dataset workflows. Human judge annotation is supplied by the
product judge review workflow. Online production evaluators, automated prompt search and a dedicated pairwise
experimentation workflow remain outside this increment. Local proof combines PostgreSQL HTTP save/reload with the
actual message-menu and drawer browser interaction; it does not claim hosted adoption or product-quality results.
The [automation boundary assessment](agent-lab-automation-boundaries.md) distinguishes these retained workflows
from the implemented consented advisory comparison, reviewed proposals and paired product validation.
