# Let routing settle independently of workspace motion

## Context

A user can reopen or leave a detail before its animation finishes. Tying the route or the live controls to the animation would make cancellation affect behavior and could expose a second copy of actionable content.

## Decision

Accept catalog/detail navigation independently of animation and reads. Visual snapshots stay non-interactive. The destination owns the live heading and controls. Settle interrupted geometry before taking the next snapshot and scope cleanup to the animation that owns it. This includes rejection from the animation's `finished` promise on cancellation.

Keep outgoing Vue content mounted through its leave transition while Acorn keeps its final split or takeover geometry. On reopen, start from the outgoing pose. Hold the final exit pose until Vue detaches the content, and flush style resets with transitions paused. Fade out the content while preserving its horizontal text position. For entrance, commit the starting pose before transitioning to the destination.

## Consequences

The app remains interactive while the transition runs. Browser checks can pause the native animation or sample its intermediate geometry to verify interruption, accessibility and cleanup.

[Route animation](../src/composables/useAgentNavigationTransition.ts) · [Split transition](../src/composables/useSplitPanelTransition.ts)
