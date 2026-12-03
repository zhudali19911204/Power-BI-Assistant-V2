"""Format the user-facing scope without changing the scope used by queries and templates."""

import re

SCOPE_HEADINGS = ("### 分析口径", "### Analysis scope")

_LABEL = re.compile(r"(?P<label>\w[\w /&+.,'’、·()（）–—-]*)(?:：\s*|:(?:\s+|$))(?P<value>.*)")
_MARKDOWN_START = re.compile(r"(?: {4}|\t| {0,3}(?:[-*+]\s|\d+[.)]\s|#{1,6}\s|[>|]|`{3}|~{3}|\[[^\]\n]+\]:))")
# A prose separator is meaningful only outside quoted values, DAX identifiers and expressions.
_PROSE_TOKENS = re.compile(
    r"""
    (?P<ticks>`+).*?(?P=ticks)           # Inline code
    | "(?:[^"]|"")*"                     # DAX string literal
    | (?<![A-Za-z0-9])'(?:[^']|'')*'     # Quoted name, excluding apostrophes inside words
    | \[(?:[^\]]|\]\])*\]               # Column or measure with possible escaped brackets
    | “[^”]*” | ‘[^’]*’ | 「[^」]*」 | 【[^】]*】
    | [()（）{}；;。]
    | (?:(?<=\w\w)|(?<=[)）\]}"'`”’」】]))\.(?=\s+[A-Z])
    """,
    re.VERBOSE,
)
_CLOSING = {"(": ")", "（": "）", "{": "}"}


def _prose_items(text):
    items = []
    closing = []
    start = 0
    for match in _PROSE_TOKENS.finditer(text):
        token = match[0]
        if token in _CLOSING:
            closing.append(_CLOSING[token])
        elif closing and token == closing[-1]:
            closing.pop()
        elif not closing and token in ("；", ";", "。", "."):
            items.append(text[start : match.end()].strip())
            start = match.end()
    if tail := text[start:].strip():
        items.append(tail)
    return items


def scope_markdown(scope):
    text = scope.strip()
    if not text or _MARKDOWN_START.match(scope.lstrip("\r\n")):
        return scope
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        lines = _prose_items(lines[0])
    elif not all(_LABEL.fullmatch(line) for line in lines):
        # A multiline formula or an authored Markdown block can span several physical lines.
        return scope
    output = []
    for line in lines:
        field = _LABEL.fullmatch(line)
        if field:
            label, value = field["label"].rstrip().replace("_", r"\_"), field["value"]
            if not value:
                output.extend(("", "#### " + label, ""))
                continue
            line = f"**{label}** {value}"
        elif len(lines) == 1:
            return scope
        output.append("- " + line)
    return "\n".join(output).strip()


def format_saved_scope(content, queries):
    # Older replies wrote the raw scope immediately after this application-owned heading.
    heading, gap, body = content.partition("\n\n")
    if heading not in SCOPE_HEADINGS or not gap or _MARKDOWN_START.match(body):
        return content
    for query in queries:
        scope = query.get("scope")
        if scope and (body == scope or body.startswith(scope + "\n\n")):
            return heading + gap + scope_markdown(scope) + body[len(scope) :]
    # Interrupted runs may have displayed a scope before saving their first query.
    paragraph, gap_after, rest = body.partition("\n\n")
    return heading + gap + scope_markdown(paragraph) + gap_after + rest
