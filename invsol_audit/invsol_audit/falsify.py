from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .expr import Binary, Call, Index, Member, Not, Num, ParseError, Var, parse_expression


class Unknown(Exception):
    pass


def _number(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    if text in ("true", "false"):
        return int(text == "true")
    try:
        return int(text, 16) if text.startswith("0x") else int(text)
    except ValueError as exc:
        raise Unknown(text) from exc


def evaluate(node: Any, values: Dict[str, Any]) -> Any:
    if isinstance(node, Num):
        return node.value
    if isinstance(node, Var):
        if node.name in ("true", "false"):
            return node.name == "true"
        if node.name not in values:
            raise Unknown(node.name)
        return _number(values[node.name])
    if isinstance(node, Member):
        if isinstance(node.base, Var):
            key = f"{node.base.name}.{node.field}"
            if key in values:
                return _number(values[key])
        raise Unknown("member")
    if isinstance(node, (Call, Index)):
        raise Unknown("call or index")
    if isinstance(node, Not):
        return not evaluate(node.operand, values)
    if isinstance(node, Binary):
        op = node.op
        if op == "&&":
            return bool(evaluate(node.left, values)) and bool(evaluate(node.right, values))
        if op == "||":
            return bool(evaluate(node.left, values)) or bool(evaluate(node.right, values))
        if op == "=>":
            return (not evaluate(node.left, values)) or bool(evaluate(node.right, values))
        a, b = evaluate(node.left, values), evaluate(node.right, values)
        table = {
            "==": lambda: a == b,
            "!=": lambda: a != b,
            "<": lambda: a < b,
            "<=": lambda: a <= b,
            ">": lambda: a > b,
            ">=": lambda: a >= b,
            "+": lambda: a + b,
            "-": lambda: a - b,
            "*": lambda: a * b,
        }
        if op not in table:
            raise Unknown(op)
        return table[op]()
    raise Unknown(type(node).__name__)


def contradicted(expr: str, samples: Iterable[Dict[str, Any]]) -> bool:
    """Whether some recorded state makes the candidate false."""
    try:
        tree = parse_expression((expr or "").replace("==>", "=>"))
    except ParseError:
        return False
    for values in samples:
        try:
            if not evaluate(tree, values):
                return True
        except (Unknown, ZeroDivisionError, TypeError):
            continue
    return False


def loop_samples(summary: Dict[str, Any]) -> Dict[str, Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]]:
    """
    States recorded at the head of each loop, and states recorded on exit.

    The probe sits on the first line of the body, so every iteration it logs is
    a state at the loop head where the guard held. The iteration counter is
    exposed as iterations, the ghost the inference stage uses.
    """
    out: Dict[str, Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]] = {}
    for loop in summary.get("loops") or []:
        heads: List[Dict[str, Any]] = []
        exits: List[Dict[str, Any]] = []
        for run in loop.get("samples") or []:
            for iteration in run.get("iterations") or []:
                values = dict(iteration.get("values") or {})
                if iteration.get("index") is not None:
                    values["iterations"] = iteration["index"]
                heads.append(values)
            if run.get("exit"):
                exits.append(dict(run["exit"]))
        out[str(loop.get("loop_id") or "")] = (heads, exits)
    return out


def drop_contradicted(
    candidates: Dict[str, List[Dict[str, Any]]],
    summary: Dict[str, Any],
    loops_of: Dict[str, List[str]],
    only_origin: str = "loopsynth:",
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """
    The rapid falsifiability check run before the solver.

    A candidate with no loop named is expanded to every loop of its function,
    and kept for each loop whose recorded states do not contradict it. Only
    candidates whose origin starts with only_origin are tested, because the
    inference stage already derived its relations from these same traces.
    """
    samples = loop_samples(summary)
    kept: Dict[str, List[Dict[str, Any]]] = {}
    dropped: List[Dict[str, Any]] = []
    for function, items in candidates.items():
        for item in items:
            origin = str(item.get("origin") or "")
            if not origin.startswith(only_origin):
                kept.setdefault(function, []).append(item)
                continue
            targets = [item.get("loop_id")] if item.get("loop_id") else loops_of.get(function) or [""]
            for loop_id in targets:
                heads, exits = samples.get(loop_id or "", ([], []))
                states = exits if item.get("scope") == "post" else heads
                if loop_id and contradicted(str(item.get("expr") or ""), states):
                    dropped.append(dict(item, loop_id=loop_id))
                    continue
                kept.setdefault(function, []).append(dict(item, loop_id=loop_id or ""))
    return kept, dropped
