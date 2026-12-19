# Keep authoring drafts with the workflow that saves them

## Context

Shared Chat handles a transcript and conversation lifecycle. A workflow that opens Chat can navigate away from its catalog and must still accept only its own result and restore the correct destination.

## Decision

- The app accepts an authoring intent before navigation. Chat owns conversation identity, request dispatch, transcript, composer and occurrence selection. The originating Artifacts or Skills workflow owns domain operations, artifact reads and the editor. Stable host callbacks outlive the collection.
- Tie a result to the accepted conversation and occurrence. Take the saved revision from its authoritative read and treat it as opaque. Apply an accepted normalized result after the workflow settles its editor commit. Replace renderer-owned fields while retaining the server-owned artifact envelope.
- Recheck the pinned actor before committing an asynchronous return to the origin. Skills return state is page-memory state keyed by trusted workspace identity. Report only artifacts independently listed in the accepted conversation as actionable.
- Keep Knowledge Base catalog state with its retained parent and the Mentions creation write with its parent owner. A creation surface nonce is local UI identity. Within Skills and Agent Config, let controls retain in-progress values while the host retains the baseline. Deliver a host clear or reload through the supported value acceptance API.
- JavaScript `async` in a tool function does not by itself opt in to background execution or imply service authentication. Interpret background and auth intent through the registered contract. Tool authoring recovery stores digests and receipts rather than retaining draft bodies. The server reads the downloadable tool module's JSDoc metadata, including a free-form `@group`.

## Consequences

Navigating into Chat can unmount the source view without transferring its save or authorization responsibilities to the shared component. A response or return from a previous actor can be rejected at the original owner.

[Artifact launch](../src/lib/artifact-authoring-host.ts) · [Skills authoring](../src/lib/skills-authoring.ts) · [Tool module templates](../src/lib/tool-module-examples.ts)
