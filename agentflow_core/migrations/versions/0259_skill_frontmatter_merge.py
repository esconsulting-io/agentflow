"""Join portable skill metadata and the upstream enrollment migration chain.

Either branch may already be installed. Apply only missing revisions while
preserving both histories and their stored data.
"""

revision = "0259_skill_frontmatter_merge"
down_revision = ("0254_skill_frontmatter", "0258_funder_enrollment_requests")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
