from __future__ import annotations

import re
from typing import Any, Dict, List, Set, Tuple

PPT = re.compile(r"^(?P<contract>[\w$]+)\.(?P<function>[\w$]+)\([^)]*\):::(?P<kind>ENTER|EXIT\d*)\s*$")
SENDER = "msg_sender"
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
NUMBER = re.compile(r"\b(\d+)L\b")
ALLOWED = re.compile(r"^[A-Za-z0-9_\s()+\-*<>=!.]+$")
SKIP_WORDS = (
    "this_invocation_nonce",
    " one of ",
    "has only one value",
    "null",
    "[",
    " in ",
    "sorted",
    "elements",
    "subsequence",
    "%",
    "==>",
    "<==>",
    "**",
    "^",
    "Contract",
)


def _state_shape(ir: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    contract = ir.get("contract") or ir
    state = contract.get("state") or {}
    fixed = set(contract.get("fixed_state") or [])
    scalars: Set[str] = set()
    arrays: Set[str] = set()
    for variable in state.get("variables") or []:
        name = variable.get("name") or ""
        sol_type = str(variable.get("type") or "")
        if not name or "mapping" in sol_type or name in fixed:
            continue
        if sol_type.endswith("[]"):
            arrays.add(name)
        elif "[" in sol_type:
            # A fixed-size array's length is part of its type.
            continue
        elif not sol_type.startswith("struct"):
            scalars.add(name)
    return scalars, arrays


def _arguments(ir: Dict[str, Any]) -> Dict[str, Set[str]]:
    contract = ir.get("contract") or ir
    out: Dict[str, Set[str]] = {}
    for fn in contract.get("functions") or []:
        names = {p.get("name") for p in fn.get("params") or [] if p.get("name")}
        out.setdefault(fn.get("name") or "", set()).update(names)
    return out


def translate(line: str, scalars: Set[str], arrays: Set[str], arguments: Set[str] = frozenset()) -> str:
    """
    Turn one Daikon invariant into InvSol's expression syntax, or return "".

    Only invariants over scalar state, array lengths and constants are kept.
    Anything naming a concrete mapping key, an array element, the harness's
    invocation counter, or a set of observed values describes the test run
    rather than the contract, and is dropped.
    """
    text = line.strip()
    if not text or any(word in text for word in SKIP_WORDS) or "!=" in text:
        return ""
    text = NUMBER.sub(r"\1", text)
    if not ALLOWED.match(text):
        return ""
    names = set(IDENT.findall(text)) - {"orig"}
    if not names:
        return ""
    for name in names:
        if name in scalars or name in arguments or name == SENDER:
            continue
        if name.endswith("_length") and name[: -len("_length")] in arrays:
            continue
        return ""
    for array in arrays:
        text = re.sub(rf"\b{re.escape(array)}_length\b", f"{array}.length", text)
    text = re.sub(rf"\b{SENDER}\b", "msg.sender", text)
    for name in arguments:
        text = re.sub(rf"\borig\(\s*{re.escape(name)}\s*\)", name, text)
    text = re.sub(r"\borig\(\s*msg\.sender\s*\)", "msg.sender", text)
    text = re.sub(r"\borig\(", "old(", text)
    return "" if _trivial(text) else text


COMPARISON = re.compile(r"==|!=|<=|>=|<|>")


def _trivial(expr: str) -> bool:
    """
    Whether an invariant compares a term with itself.

    Daikon reports that an argument still has its entry value, as
    amount == orig(amount). An argument is read at its entry value, so the
    translation turns this into amount == amount, which says nothing.
    """
    found = COMPARISON.findall(expr)
    if len(found) != 1 or found[0] not in ("==", "<=", ">="):
        return False
    left, right = COMPARISON.split(expr)
    return re.sub(r"\s+", "", left) == re.sub(r"\s+", "", right)


def _evaluate(expr: str, values: Dict[str, int]):
    import ast

    tree = ast.parse(re.sub(r"\b(\w+)\.length\b", r"\1_length", expr).replace("&&", " and ").replace("||", " or "), mode="eval")

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in values:
                raise KeyError(node.id)
            return int(values[node.id])
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            left, right = ev(node.left), ev(node.right)
            return left + right if isinstance(node.op, ast.Add) else left - right if isinstance(node.op, ast.Sub) else left * right
        if isinstance(node, ast.BoolOp):
            results = [ev(v) for v in node.values]
            return all(results) if isinstance(node.op, ast.And) else any(results)
        if isinstance(node, ast.Compare):
            left = ev(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = ev(comparator)
                ok = {
                    ast.Eq: left == right, ast.NotEq: left != right, ast.Lt: left < right,
                    ast.LtE: left <= right, ast.Gt: left > right, ast.GtE: left >= right,
                }[type(op)]
                if not ok:
                    return False
                left = right
            return True
        raise ValueError(ast.dump(node))

    return ev(tree)


def holds_on(expr: str, states: List[Dict[str, int]]) -> bool:
    """
    Whether an invariant is true in every recorded state that names its variables.
    """
    checked = 0
    for values in states:
        try:
            if not _evaluate(expr, values):
                return False
            checked += 1
        except KeyError:
            continue
        except (ValueError, SyntaxError, ZeroDivisionError):
            return False
    return checked > 0


def contract_states(calls: List[Dict[str, Any]]) -> List[Dict[str, int]]:
    """
    Every recorded contract state: each state after a call, and each state
    before a call except before the constructor, when the contract has no
    state yet.
    """
    states: List[Dict[str, int]] = []
    for call in calls:
        if call.get("function") != "constructor":
            states.append((call.get("pre") or {}).get("values") or {})
        states.append((call.get("post") or {}).get("values") or {})
    return [s for s in states if s]


def read_daikon(text: str, ir: Dict[str, Any], calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Split Daikon's output into function postconditions and contract candidates.

    A two-state invariant at a function's exit (one mentioning old), or one
    that relates the exit state to an argument or the caller, is a
    postcondition of that function. An invariant without old is a candidate
    contract invariant when it is true in every recorded state, including the
    state right after deployment; the auditor then decides whether every
    function preserves it.
    """
    scalars, arrays = _state_shape(ir)
    arguments = _arguments(ir)
    single: List[str] = []
    post: Dict[str, List[str]] = {}
    current = None
    for raw in text.splitlines():
        if raw.startswith("====="):
            current = None
            continue
        match = PPT.match(raw.strip())
        if match:
            current = (match.group("function"), match.group("kind"))
            continue
        if current is None:
            continue
        function, kind = current
        given = arguments.get(function, set())
        expr = translate(raw, scalars, arrays, given)
        if not expr:
            continue
        mentions_call = "msg.sender" in expr or any(re.search(rf"\b{re.escape(n)}\b", expr) for n in given)
        if mentions_call:
            if kind != "ENTER" and function != "constructor":
                items = post.setdefault(function, [])
                if expr not in items:
                    items.append(expr)
            continue
        if "old(" in expr:
            # A constructor starts from no state at all, and a contract may
            # have several in its inheritance chain under the same name, so
            # its two-state facts say nothing about the deployed contract.
            if kind != "ENTER" and function != "constructor":
                items = post.setdefault(function, [])
                if expr not in items:
                    items.append(expr)
        elif expr not in single:
            single.append(expr)

    states = contract_states(calls)
    contract = [expr for expr in single if holds_on(expr, states)]
    return {"post": post, "contract": contract}
