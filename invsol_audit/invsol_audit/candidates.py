from __future__ import annotations

import re
from typing import Optional

DISTINCT = re.compile(r"^forall\s+j\s*,\s*k\s*\(\s*j\s*!=\s*k\s*\)\s*:\s*(\w+)\[j\]\s*!=\s*\1\[k\]$")
OBSERVED_SUM = re.compile(r"\bsum\(\s*observed\(\s*(\w+)\s*\)\s*\)")
OBSERVED_ALL = re.compile(r"^forall\s+(\w+)\s+in\s+observed\(\s*(\w+)\s*\)\s*:\s*(.+)$")
MEMBERSHIP = re.compile(r"^(\w+)\s+in\s+(\w+)$")


def distinct_entries(array: str) -> str:
    return (
        f"\\forall j : uint ; \\forall k : uint ; "
        f"j < {array}.length && k < {array}.length && j != k ==> {array}[j] != {array}[k]"
    )


def checkable(expr: str) -> Optional[str]:
    """
    The checkable form of a candidate written in template notation.

    The Dynamic Invariant Explorer states what it saw over the observed keys
    and positions. The auditor checks the claim over every key and position,
    which is the property the template is evidence for. A shape that has no
    checkable form comes back as None.
    """
    text = (expr or "").strip()
    match = DISTINCT.match(text)
    if match:
        return distinct_entries(match.group(1))
    text = OBSERVED_SUM.sub(r"sum(\1)", text)
    match = OBSERVED_ALL.match(text)
    if match:
        var, mapping, body = match.groups()
        member = MEMBERSHIP.match(body.strip())
        if member and member.group(1) == var:
            array = member.group(2)
            return (
                f"\\forall {var} : uint ; {mapping}[{var}] != 0 ==> "
                f"\\exists j : uint ; j < {array}.length && {array}[j] == {var}"
            )
        return f"\\forall {var} : uint ; {body.strip()}"
    if "observed(" in text or re.search(r"\s+in\s+", text):
        return None
    return text
