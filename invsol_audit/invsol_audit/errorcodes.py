from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Optional

from .solast import Program, walk


def _is_error_enum(node: Dict[str, Any]) -> bool:
    text = str((node.get("typeDescriptions") or {}).get("typeString") or "")
    return re.fullmatch(r"enum (?:[\w.]*\.)?\w*Error", text) is not None


def _names_no_error(node: Dict[str, Any]) -> bool:
    return any(n.get("nodeType") == "MemberAccess" and n.get("memberName") == "NO_ERROR" for n in walk(node))


class ErrorCodes:
    """
    Functions that report failure through an error code, as Compound's ErrorReporter does.

    Such a function returns, as its first value, an unsigned integer made
    from a value of an enum named Error (or ending in Error), directly, by
    a call to another such function, or through a local set only from such
    values. The first member of the enum, NO_ERROR, is 0, so a call succeeds
    when it returns normally with a first value of 0.
    """

    def __init__(self, program: Program, contract: Dict[str, Any]) -> None:
        self.program = program
        self.contract = contract
        self.cache: Dict[Any, bool] = {}

    def coded(self, fn: Dict[str, Any], seen: FrozenSet[Any] = frozenset()) -> bool:
        key = fn.get("id")
        if key in self.cache:
            return self.cache[key]
        if key in seen:
            return False
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        result = False
        if returns and fn.get("body") is not None:
            kind = str((returns[0].get("typeDescriptions") or {}).get("typeString") or "")
            if re.fullmatch(r"uint\d*", kind):
                found = [n for n in walk(fn["body"]) if n.get("nodeType") == "Return"]
                result = bool(found) and all(self.value(n.get("expression"), fn, seen | {key}) for n in found)
        self.cache[key] = result
        return result

    def value(self, node: Optional[Dict[str, Any]], fn: Dict[str, Any], seen: FrozenSet[Any] = frozenset()) -> bool:
        node = node or {}
        kind = node.get("nodeType")
        if kind == "TupleExpression":
            parts = node.get("components") or []
            return bool(parts) and parts[0] is not None and self.value(parts[0], fn, seen)
        if kind == "FunctionCall":
            arguments = node.get("arguments") or []
            if node.get("kind") == "typeConversion":
                return len(arguments) == 1 and _is_error_enum(arguments[0])
            callee = node.get("expression") or {}
            decl = self.program.node(callee.get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "FunctionDefinition":
                return False
            if callee.get("nodeType") == "Identifier":
                decl = self.program.resolve_function(self.contract, decl)
            return self.coded(decl, seen)
        if kind == "Identifier":
            target = node.get("referencedDeclaration")
            sources = []
            for n in walk(fn.get("body") or {}):
                if n.get("nodeType") == "VariableDeclarationStatement":
                    ids = [d.get("id") if d else None for d in n.get("declarations") or []]
                    if target in ids:
                        if ids.index(target) != 0 or n.get("initialValue") is None:
                            return False
                        sources.append(n["initialValue"])
                elif n.get("nodeType") == "Assignment":
                    lhs = n.get("leftHandSide") or {}
                    parts = lhs.get("components") if lhs.get("nodeType") == "TupleExpression" else [lhs]
                    ids = [p.get("referencedDeclaration") if p and p.get("nodeType") == "Identifier" else None for p in parts or []]
                    if target in ids:
                        if ids.index(target) != 0 or n.get("operator") != "=":
                            return False
                        sources.append(n.get("rightHandSide") or {})
            return bool(sources) and all(self.value(s, fn, seen) for s in sources)
        return False

    def ends_in_failure(self, node: Optional[Dict[str, Any]], fn: Dict[str, Any]) -> bool:
        """Whether a branch ends by returning an error code other than NO_ERROR."""
        if not node:
            return False
        if node.get("nodeType") == "Block":
            statements = node.get("statements") or []
            return bool(statements) and self.ends_in_failure(statements[-1], fn)
        if node.get("nodeType") != "Return" or node.get("expression") is None:
            return False
        returned = node["expression"]
        if returned.get("nodeType") == "TupleExpression" and returned.get("components"):
            returned = returned["components"][0] or {}
        return self.value(returned, fn) and not _names_no_error(returned)
