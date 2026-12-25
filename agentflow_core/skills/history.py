"""Catalog definition history, independent of live availability and agent assignments."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def archive_skill_definition(session: AsyncSession, skill_id: str, actor_user_id: str | None) -> None:
    """Called under the skill row lock, before changing its fields or any support files."""
    await session.execute(
        text("""
            INSERT INTO skill_definition_versions (skill_id, revision, superseded_by_user_id, document)
            SELECT s.id, s.revision, :actor,
                   jsonb_build_object(
                       'name', s.name, 'description', s.description, 'body', s.body, 'tags', s.tags,
                       'required_tools', s.required_tools, 'required_skills', s.required_skills,
                       'required_artifacts', s.required_artifacts, 'frontmatter', s.frontmatter,
                       'files', COALESCE((SELECT jsonb_object_agg(f.path, f.content)
                                          FROM skill_files f WHERE f.skill_id = s.id), '{}'::jsonb)
                   )
            FROM skills s WHERE s.id = CAST(:id AS uuid)
        """),
        {"id": skill_id, "actor": actor_user_id},
    )
