"""One fixed tokenizer for budgets that must not change with the model that later reads the text.

Stored budgets (knowledge-base chunk sizes, the core memory budget) are checked when content is written and again
when it is rendered, often for a different model each time. Counting with the reading model's tokenizer would let one
stored state pass the write check and fail the render, so these budgets count with ``cl100k_base``: a tiktoken
encoding that counts locally (no provider call), is already what knowledge-base chunking counts with, and lands
within a few percent of the Anthropic, Gemini and newer OpenAI tokenizers on English text.
"""

from functools import cache

import tiktoken

FIXED_TOKENIZER_ENCODING = "cl100k_base"


@cache
def fixed_tokenizer() -> tiktoken.Encoding:
    """The process-wide ``cl100k_base`` encoding."""
    return tiktoken.get_encoding(FIXED_TOKENIZER_ENCODING)


def count_text_tokens(text: str) -> int:
    """Tokens in ``text``; special-token strings such as ``<|endoftext|>`` count as ordinary text."""
    return len(fixed_tokenizer().encode(text, disallowed_special=()))
