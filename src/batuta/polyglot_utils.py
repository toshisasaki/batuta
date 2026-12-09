import re

# Single-pass tokenizer matching string/template literals alongside // and /* ... */ comments
# so URLs inside strings ("https://...") and /* inside // comments are never corrupted.
_C_TOKEN_RE = re.compile(
    r"""
    (?P<string>
        "(?:\\.|[^"\\])*"
        | '(?:\\.|[^'\\])*'
        | `(?:\\.|[^`\\])*`
    )
    | (?P<line_comment>//[^\n]*)
    | (?P<block_comment>/\*.*?\*/)
    """,
    flags=re.DOTALL | re.VERBOSE,
)


def strip_c_style_comments(source: str) -> str:
    """Strips C-style /* ... */ and // comments while preserving string literals and newlines."""

    def _replace(match: re.Match[str]) -> str:
        if match.group("string") is not None:
            return match.group(0)
        if match.group("block_comment") is not None:
            # Preserve line breaks so line-based regexes and line counts stay intact
            return "\n" * match.group(0).count("\n")
        return ""

    return _C_TOKEN_RE.sub(_replace, source)
