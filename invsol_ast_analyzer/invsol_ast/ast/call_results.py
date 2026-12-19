from __future__ import annotations

from typing import Any, Dict, List

from .extractor_core import find_by_type

LOW_LEVEL_MEMBERS = ("call", "send", "delegatecall", "callcode")


def _type_string(node: Dict[str, Any]) -> str:
    return str(((node or {}).get("typeDescriptions") or {}).get("typeString") or "")


def _called_member(fc: Dict[str, Any]) -> Dict[str, Any]:
    """
    The member access a call invokes, past any call options.

    x.call{value: v}(data) wraps the member in FunctionCallOptions, and the
    pre-0.6.2 forms x.call.value(v)(data) and x.call.gas(g)() wrap it in an
    inner call to .value or .gas on the function itself.
    """
    callee = fc.get("expression") or {}
    while True:
        if callee.get("nodeType") == "FunctionCallOptions":
            callee = callee.get("expression") or {}
            continue
        inner = callee.get("expression") or {}
        if (
            callee.get("nodeType") == "FunctionCall"
            and inner.get("nodeType") == "MemberAccess"
            and inner.get("memberName") in ("value", "gas")
            and _type_string(inner.get("expression")).startswith("function ")
        ):
            callee = inner.get("expression") or {}
            continue
        return callee


def discarded_low_level_calls(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Low-level calls whose success flag the function throws away.

    A call, send, delegatecall or callcode used as a statement of its own
    returns false on failure and lets the function carry on as if it had
    succeeded. Each record keeps the statement's source range, the call's
    own range and the type of its result, a bool or, from Solidity 0.5, a
    (bool, bytes) pair, so a probe can capture the flag without changing
    what the statement does.
    """
    found: List[Dict[str, Any]] = []
    for stmt in find_by_type(body or {}, "ExpressionStatement"):
        fc = stmt.get("expression") or {}
        if fc.get("nodeType") != "FunctionCall":
            continue
        member = _called_member(fc)
        if member.get("nodeType") != "MemberAccess" or member.get("memberName") not in LOW_LEVEL_MEMBERS:
            continue
        if not _type_string(member.get("expression")).startswith("address"):
            continue
        result = _type_string(fc)
        if result != "bool" and not result.startswith("tuple(bool"):
            continue
        found.append(
            {
                "src": stmt.get("src"),
                "call_src": fc.get("src"),
                "kind": member.get("memberName"),
                "result": "bool" if result == "bool" else "tuple",
            }
        )
    found.sort(key=lambda item: int(str(item["src"]).split(":")[0]))
    return found
