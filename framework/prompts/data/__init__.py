"""Pipeline scaffold for fetch+render dynamic prompt blocks.

Block authors describe *what to fetch* (named ``Source`` awaitables) and
*how to render* (Jinja2 string or callable). The pipeline runs sources in
parallel, applies skip predicates, renders, auto-wraps with the block's
XML tag, and signals ``SkipPromptBlockCache`` on partial failure.

Public surface::

    from framework.prompts.data import pipeline, gql, compute, Source

See ``prompts/dynamic/_template_pipeline/PROMPT.py`` for a copy-ready example
and ``prompts/dynamic/tasks_overview/PROMPT.py`` for production usage.
"""

from framework.prompts.data.pipeline import OnFailure, pipeline
from framework.prompts.data.sources import Source, compute, gql

__all__ = ["OnFailure", "Source", "compute", "gql", "pipeline"]
