"""Token counts for the llm-* policies.

A live gateway (2026-12-11) counted prompt text with the cl100k_base
tokeniser. The vocabulary ships with the simulator, gzipped and checked
against tiktoken's published SHA-256, so counting needs no network. Set
`llm_tokenizer` to `estimate` for the older length-based approximation.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import math
from functools import cache
from importlib.resources import files
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import tiktoken

LlmTokenizer = Literal["cl100k_base", "estimate"]

# From tiktoken_ext.openai_public.cl100k_base (tiktoken 0.14.0).
_CL100K_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
_CL100K_PATTERN = r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s"""
_CL100K_SPECIAL_TOKENS = {
    "<|endoftext|>": 100257,
    "<|fim_prefix|>": 100258,
    "<|fim_middle|>": 100259,
    "<|fim_suffix|>": 100260,
    "<|endofprompt|>": 100276,
}


@cache
def _cl100k() -> tiktoken.Encoding:
    import tiktoken

    raw = gzip.decompress(files("app").joinpath("data/cl100k_base.tiktoken.gz").read_bytes())
    if hashlib.sha256(raw).hexdigest() != _CL100K_SHA256:
        raise RuntimeError("app/data/cl100k_base.tiktoken.gz does not match the published cl100k_base vocabulary")
    ranks = {base64.b64decode(token): int(rank) for token, rank in (line.split() for line in raw.splitlines() if line)}
    return tiktoken.Encoding(
        name="cl100k_base",
        pat_str=_CL100K_PATTERN,
        mergeable_ranks=ranks,
        special_tokens=_CL100K_SPECIAL_TOKENS,
    )


def count_tokens(text: str, tokenizer: LlmTokenizer = "cl100k_base") -> int:
    """Tokens in `text`; special-token spellings count as ordinary text."""
    if not text:
        return 0
    if tokenizer == "estimate":
        # The simulator's earlier approximation: about four characters per token.
        return max(1, math.ceil(len(text.strip()) / 4))
    return len(_cl100k().encode_ordinary(text))
