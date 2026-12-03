"""Secret guard: refuse text that looks like it carries a credential.

The guard is a safety net, not a guarantee. It never returns or logs the
matched text, only a short description of what kind of secret it saw.
"""

import math
import re
from typing import Dict, Iterable, Optional

_PLACEHOLDER_RE = re.compile(
    r"""^["']?(<[^>]*>|\*+|x+|\.{3,}|…|redacted|hidden|none|null|""|''|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?)["']?[,;]?$""",
    re.IGNORECASE,
)

_SECRET_PATTERNS = [
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b")),
    ("a private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")),
    ("an Anthropic/OpenAI style API key", re.compile(r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_\-]{16,}")),
    ("a Stripe style key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}")),
    ("a Replicate token", re.compile(r"\br8_[A-Za-z0-9]{20,}")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    ("a JSON web token", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    (
        "a connection string with a password",
        re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]+@", re.IGNORECASE),
    ),
]

_ASSIGNMENT_RE = re.compile(
    r"""(?ix)
    (?:password|passwd|passphrase|pwd|secret|client_secret|token|access_token|refresh_token|
       auth_token|api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|credentials?)
    ["']?\s*(?P<sep>[:=])\s*
    (?P<value>"[^"\n]*"|'[^'\n]*'|[^\s,;]+)
    """
)

_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")


def _entropy(s: str) -> float:
    counts: Dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = float(len(s))
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _looks_random(token: str) -> bool:
    upper = sum(1 for c in token if c.isupper())
    lower = sum(1 for c in token if c.islower())
    digit = sum(1 for c in token if c.isdigit())
    if upper < 2 or lower < 2 or digit < 2:
        return False
    return _entropy(token) >= 4.0


def find_secret(text: str) -> Optional[str]:
    """Return a short description of what looks like a secret, or None.

    The description never includes the matched text itself.
    """
    if not text:
        return None
    for kind, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return kind
    for m in _ASSIGNMENT_RE.finditer(text):
        value = m.group("value").strip()
        quoted = value[:1] in ("'", '"')
        if m.group("sep") == ":" and not quoted and value.isalpha():
            continue  # prose such as "Token: expired" or "Credentials: ask the owner"
        if len(value.strip("\"'")) >= 4 and not _PLACEHOLDER_RE.match(value):
            return "a password/token assignment"
    for m in _LONG_TOKEN_RE.finditer(text):
        for part in m.group(0).split("/"):
            if len(part) >= 32 and _looks_random(part):
                return "a long random-looking string (possible key or token)"
    return None


def find_secret_in(fields: Iterable[Optional[str]]) -> Optional[str]:
    """Check several text fields; return the first finding or None."""
    for field in fields:
        if field:
            kind = find_secret(field)
            if kind:
                return kind
    return None
