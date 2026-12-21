"""The exception a revision's downgrade raises when it cannot be inverted (rulebook MIG-3).

Revisions import this module, so it is append-only: never change the class, add a new one beside it.
"""


class IrreversibleMigration(RuntimeError):
    """Raised by ``downgrade()`` when undoing a revision would lose data or cannot restore the prior schema."""

    def __init__(self, reason: str) -> None:
        if not reason.strip():
            raise ValueError("IrreversibleMigration needs the reason the revision cannot be undone")
        super().__init__(f"This migration cannot be downgraded: {reason}")
