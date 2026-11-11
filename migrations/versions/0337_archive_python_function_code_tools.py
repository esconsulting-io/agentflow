"""Archive saved Python ``function_code`` tools, which no runtime executes.

Tool ``function_code`` runs only as a JavaScript module in the Deno sandbox (``configuration.sandbox_mode =
'deno'``). Every other non-system row with non-blank ``function_code`` is a Python tool from the retired
RestrictedPython runtime. Each such row becomes unavailable and archived, with
``configuration.disabled_reason = 'python_function_code_retired'``, and its ``agent_tools`` rows are deleted, so
tenant tool catalogs load without it. Rows stay so saved conversations and evaluation snapshots that reference the
tool still resolve its name, and replacing the archived tool with a JavaScript one rewrites its configuration.

``backward_compatible = True``: the previous release reads tools only through ``available = true AND archived_at
IS NULL`` filters, so it simply stops listing these rows, and it could not run them outside development and test
(its RestrictedPython executor refused other environments) or save new ones (user-created tools already required
``sandbox_mode = 'deno'``). Deleting the assignments of a tool it no longer lists changes nothing it reads.

Revision ID: 0337_archive_python_function_code_tools
Revises: 0336_provider_attempt_conversation_statistics
Create Date: 2026-11-11
"""

from alembic import op

revision = "0337_archive_python_function_code_tools"
down_revision = "0336_provider_attempt_conversation_statistics"
branch_labels = None
depends_on = None
backward_compatible = True

_PYTHON_FUNCTION_CODE_ROWS = """
    source <> 'system'
    AND btrim(COALESCE(function_code, '')) <> ''
    AND COALESCE(configuration->>'sandbox_mode', '') <> 'deno'
"""


def upgrade() -> None:
    op.execute(
        f"""
        DELETE FROM agent_tools
        WHERE tool_id IN (SELECT id FROM tools WHERE {_PYTHON_FUNCTION_CODE_ROWS})
        """
    )
    op.execute(
        f"""
        UPDATE tools
        SET available = false,
            archived_at = COALESCE(archived_at, CURRENT_TIMESTAMP),
            configuration = CASE WHEN jsonb_typeof(configuration) = 'object' THEN configuration ELSE '{{}}'::jsonb END
                || '{{"disabled_reason": "python_function_code_retired"}}'::jsonb,
            updated_at = CURRENT_TIMESTAMP
        WHERE {_PYTHON_FUNCTION_CODE_ROWS}
        """
    )


def downgrade() -> None:
    # The archived rows hold Python function_code that no release with this revision can run, and the deleted
    # assignments carried no state beyond the grant itself.
    pass
