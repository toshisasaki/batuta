import re

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", flags=re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def strip_c_style_comments(source: str) -> str:
    """Strips C-style /* ... */ block comments and // line comments from source text."""
    return _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", source))
