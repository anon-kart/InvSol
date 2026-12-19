from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auditor import REENTRY_DETAIL, VERDICT_VERIFIED, check_invariant, may_write, solve
from .encode import Encoder
from .encode import build_loop_model
from .expr import ParseError

GHOSTS = ("iterations",)
QUANTIFIED = re.compile(r"^\\?forall\s+\w+\s*:\s*uint\w*\s*;\s*(.+)$", re.S)


SECURITY_TERMS = re.compile(r"\b(msg\.sender|tx\.origin|destroyed\(\))|\b[A-Z][A-Za-z0-9_]*\.[A-Z][A-Z0-9_]*\b")
PREVIOUS_STATE = re.compile(r"\b(old|entry)\s*\(")
ARITHMETIC = re.compile(r"\bsum\s*\(|[^=!<>]\s*[-+*/%]\s*[^=>]")
QUANTIFIER_PREFIX = re.compile(r"^\\?(forall|exists)\s+\w+\s*:\s*[\w\[\]]+\s*;\s*")
ORDER = re.compile(r"(?<![=!<>])(<=|>=|<|>)(?!=)")


def invariant_class(expr: str) -> str:
    """
    The Table VI class of an invariant.

    Security invariants guard who may act, which phase the contract is in,
    or whether it may be destroyed.
    State invariants relate a value to the one before the call. Arithmetic
    invariants state a computed relation, such as a sum or an overflow guard.
    Boundary invariants keep a single value within limits. The checks run in
    that order and the first match decides.
    """
    body = (expr or "").strip()
    while QUANTIFIER_PREFIX.match(body):
        body = QUANTIFIER_PREFIX.sub("", body, count=1)
    if SECURITY_TERMS.search(body):
        return "security"
    if PREVIOUS_STATE.search(body) and not ARITHMETIC.search(PREVIOUS_STATE.sub("(", body)):
        return "state"
    if ARITHMETIC.search(body.replace("==>", " => ")):
        return "arithmetic"
    if ORDER.search(body.replace("==>", " => ")):
        return "boundary"
    return "state"


TRACE_BACKED = ("inference:trace", "inference:composed", "template")
DISTINCT_PAIR = re.compile(r"(\w+)\[(\w+)\]\s*!=\s*\1\[(\w+)\]")
CALL_OUTCOME = re.compile(r"^\s*succeeded\((\d+)\)\s*$")
NO_WRAP = re.compile(r"^\s*nowrap\((\d+)\)\s*$")
INDEPENDENT = re.compile(r"^\s*independent\((\d+)\)\s*$")
TIME_FREE = re.compile(r"^\s*timefree\((\d+)\)\s*$")
BLOCK_FREE = re.compile(r"^\s*blockfree\((\d+)\)\s*$")
ORDER_FREE = re.compile(r"^\s*orderfree\((\w*)\)\s*$")
SOLVENT = re.compile(r"^\s*sum\(\s*\w+\s*\)\s*<=\s*this\.balance\s*$")
CHECKED_EVERYWHERE = (NO_WRAP, INDEPENDENT, TIME_FREE, BLOCK_FREE, ORDER_FREE, SOLVENT)
LENGTH_BOUND = re.compile(r"^\s*[A-Za-z_]\w*(\.\w+)*\.length\s*<=\s*\d+\s*$")
BROKEN_BY = re.compile(r"(?:not preserved by|external call in|established by) (\w+)")
REENTRY_TEMPLATE = "ReentrancyGuardedState"
MONOTONE = re.compile(r"^\s*([A-Za-z_]\w*)\s*(>=|<=)\s*old\(\s*\1\s*\)\s*$")


def trace_backed(origin: str) -> bool:
    """Whether a candidate held on every execution TestCrafter recorded."""
    return any(part.strip().startswith(TRACE_BACKED) for part in (origin or "").split("+"))


def overwrites(ir: Dict[str, Any], source: bytes, function: str, name: str) -> bool:
    """
    Whether a function sets a variable outright rather than stepping it.

    A setter such as MinSum = _val, or a reset such as lastBlock =
    block.number, replaces the old value instead of adding to it or taking
    from it. A monotonic relation it breaks says that the variable is a
    setting, not that a counter went wrong, so it is not reported.
    """
    fn = next((f for f in ((ir.get("contract") or ir).get("functions") or []) if f.get("name") == function), None)
    if fn is None or not fn.get("body_src"):
        return False
    start, length = (int(x) for x in str(fn["body_src"]).split(":")[:2])
    body = source[start : start + length].decode("utf-8", "replace")
    word = re.escape(name)
    if re.search(rf"\b{word}\s*([-+*/]=|\+\+|--)|(\+\+|--)\s*{word}\b", body):
        return False
    assigned = re.findall(rf"\b{word}\s*=(?!=)([^;]*);", body)
    return bool(assigned) and not any(re.search(rf"\b{word}\b", rhs) for rhs in assigned)


def vulnerability_class(expr: str, kind: str, scope: str) -> str:
    """
    The Table XI vulnerability class a violated invariant points to.

    The class follows from what the invariant constrains: who may act, a
    computed value, a loop bound, the uniqueness of processed items, or the
    state a function leaves behind. A function that a single receiver can
    stop, or an array that grows past what one call can go through, points
    to denial of service; a payment decided by the block time to time
    manipulation, one decided by other block values to bad randomness, and
    one that depends on the order of two calls in a block to front running.
    Ether leaving the contract while what it owes its users stays, which
    lets a caller take out more than was credited to them, points to access
    control. A violated contract invariant that the
    constructor already fails is a state initialisation problem.
    """
    if CALL_OUTCOME.match(expr or ""):
        return "unchecked low-level call"
    if NO_WRAP.match(expr or ""):
        return "arithmetic"
    if INDEPENDENT.match(expr or ""):
        return "denial of service"
    if TIME_FREE.match(expr or ""):
        return "time manipulation"
    if BLOCK_FREE.match(expr or ""):
        return "bad randomness"
    if ORDER_FREE.match(expr or ""):
        return "front running"
    if SOLVENT.match(expr or ""):
        return "access control"
    if scope == "contract" and LENGTH_BOUND.match(expr or ""):
        return "denial of service"
    if DISTINCT_PAIR.search(expr or ""):
        return "logic flaw"
    if kind == "security":
        return "access control"
    if kind == "arithmetic":
        return "arithmetic"
    if kind == "boundary" and scope in ("loop", "post"):
        return "off-by-one"
    if kind == "boundary":
        return "logic flaw"
    return "state consistency"


def violations(ir: Dict[str, Any], audit: Dict[str, Any], source: bytes) -> List[Dict[str, Any]]:
    """
    Candidates the traces supported but the solver refuted.

    Every execution TestCrafter recorded satisfied these, so the contract was
    probably written to keep them, yet the solver found a path that breaks
    them. Each comes with the solver's counterexample and the check that
    failed, which is what a developer needs to reproduce the problem. Guesses
    made by LoopSynth are left out, since nothing observed supports them, and
    so are Daikon's, which fits generic forms to few samples and would turn
    every thin trace into an alarm. The exception is a postcondition the
    function keeps when it runs alone but loses when a call back into the
    contract comes between its external call and its own update: whatever
    proposed it, that is a reentrancy problem. So is an unchecked operation
    that a run can wrap and still return, checked as nowrap(offset) for
    every unchecked +, - and * rather than proposed from traces, a payment
    that lets its receiver stop the function, checked as
    independent(offset), payments decided by block values, checked as
    timefree(offset) and blockfree(offset), payments that depend on the
    order of two calls, checked as orderfree(g), and ether paid out while
    the users' credited total stays, checked as sum(M) <= this.balance.
    ReentrancyGuardedState claims
    only that re-entry leaves state as one run leaves it, so its candidates
    count only when re-entry is what breaks them.
    """
    loops = _loops_by_function(ir)
    loop_src = {loop.get("loop_id") or "": loop.get("src") for items in loops.values() for loop in items}
    out: List[Dict[str, Any]] = []
    seen = set()
    for section in ("verdicts", "function_post", "cross_function"):
        for verdict in audit.get(section) or []:
            reentered = REENTRY_DETAIL in (verdict.get("detail") or "")
            origin = verdict.get("origin") or ""
            invariant = verdict.get("invariant") or ""
            wraps = any(pattern.match(invariant) for pattern in CHECKED_EVERYWHERE)
            if verdict.get("status") != "refuted" or not (reentered or wraps or trace_backed(origin)):
                continue
            if REENTRY_TEMPLATE in origin and not reentered:
                continue
            loop_id = verdict.get("loop_id") or ""
            if section == "verdicts":
                scope = "post" if verdict.get("scope") == "post" else "loop"
                function = _function_of(loop_id)
                line = _line_of(source, loop_src.get(loop_id))
            elif section == "function_post":
                scope, function, line, loop_id = "post", loop_id.split("::")[0], None, ""
            else:
                scope, function, line, loop_id = "contract", "", None, ""
            expr = verdict.get("invariant") or ""
            key = (scope, loop_id or function, _normal(expr))
            if key in seen:
                continue
            seen.add(key)
            counterexample = dict(verdict.get("counterexample") or {})
            failing = counterexample.pop("failing_condition", "")
            kind = "arithmetic" if NO_WRAP.match(expr) else invariant_class(expr)
            outcome = CALL_OUTCOME.match(expr) or NO_WRAP.match(expr) or INDEPENDENT.match(expr) \
                or TIME_FREE.match(expr) or BLOCK_FREE.match(expr)
            if outcome and line is None:
                line = _line_of(source, f"{outcome.group(1)}:0:0")
            breaking = BROKEN_BY.search(verdict.get("detail") or "")
            broken_by = function or str(counterexample.get("function") or "") or (breaking.group(1) if breaking else "")
            paid_before_update = bool(SOLVENT.match(expr)) and "external call" in (verdict.get("detail") or "")
            monotone = MONOTONE.match(expr)
            if scope == "contract" and monotone and broken_by and overwrites(ir, source, broken_by, monotone.group(1)):
                continue
            out.append(
                {
                    "scope": scope,
                    "function": function,
                    "loop_id": loop_id,
                    "line": line,
                    "expr": expr,
                    "source": verdict.get("origin") or "",
                    "class": kind,
                    "vulnerability": "reentrancy" if reentered or paid_before_update
                    else vulnerability_class(expr, kind, scope),
                    "failed": failing or verdict.get("detail") or "",
                    "detail": verdict.get("detail") or "",
                    "broken_by": broken_by,
                    "counterexample": counterexample,
                }
            )
    return out


def _function_of(loop_id: str) -> str:
    match = re.match(r"^[^.]*\.([^#]*)#", loop_id or "")
    return match.group(1) if match else ""


def _line_of(source: bytes, src: Optional[str]) -> Optional[int]:
    if not src:
        return None
    try:
        offset = int(str(src).split(":")[0])
    except ValueError:
        return None
    return source.count(b"\n", 0, offset) + 1


def _normal(expr: str) -> str:
    return re.sub(r"\s+", "", expr or "")


def _loops_by_function(ir: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    contract = ir.get("contract") or ir
    found: Dict[str, List[Dict[str, Any]]] = {}
    for fn in contract.get("functions") or []:
        if fn.get("synthetic") or not fn.get("loops"):
            continue
        found.setdefault(fn.get("name") or "", []).extend(fn["loops"])
    return found


def read_loopsynth(directory: Path) -> Dict[str, Dict[str, List[str]]]:
    """
    Read the candidates LoopSynth proposed, grouped by method and strategy.
    """
    found: Dict[str, Dict[str, List[str]]] = {}
    if not directory.exists():
        return found
    for path in sorted(directory.glob("*.strategies.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        method = data.get("method") or path.name.split(".")[0]
        for strategy, entry in (data.get("strategies") or {}).items():
            mutations = [m for m in (entry or {}).get("mutations") or [] if isinstance(m, str) and m.strip()]
            found.setdefault(method, {}).setdefault(strategy, []).extend(mutations)
    return found


def _verify_on_loops(
    expr: str,
    loops: List[Dict[str, Any]],
    checked: bool,
    cache: Dict[Tuple[str, str], str],
) -> List[str]:
    verified: List[str] = []
    for loop in loops:
        loop_id = loop.get("loop_id") or ""
        key = (loop_id, _normal(expr))
        if key not in cache:
            try:
                cache[key] = check_invariant(build_loop_model(loop, checked=checked), expr).status
            except (ParseError, ValueError, KeyError, TypeError) as exc:
                cache[key] = f"error: {exc}"
        if cache[key] == VERDICT_VERIFIED:
            verified.append(loop_id)
    return verified


def type_implied(expr: str) -> bool:
    """
    Whether an invariant follows from the value ranges of the types alone.

    Statements such as 0 <= i or -1 <= i hold for any unsigned value, at any
    program point, so they say nothing about the contract. Every variable is
    taken to be unsigned, so a signed one is at worst treated as trivial and
    left out, never kept wrongly.
    """
    from .expr import parse_expression

    quantified = QUANTIFIED.match((expr or "").strip())
    if quantified:
        return type_implied(quantified.group(1))
    try:
        encoder = Encoder()
        term = encoder.term(parse_expression((expr or "").replace("==>", "=>")))
    except (ParseError, ValueError, KeyError, TypeError):
        return False
    lines = ["(set-logic QF_LIA)"]
    lines.extend(encoder.declarations())
    lines.extend(encoder.range_assumptions())
    lines.append(f"(assert (not {term}))")
    lines.append("(check-sat)")
    lines.append("(get-model)")
    try:
        status, _ = solve("\n".join(lines))
    except Exception:
        return False
    return status == VERDICT_VERIFIED


def _changeable_state(ir: Dict[str, Any]) -> Optional[set]:
    """
    State some entry point may change, or None when any of them may change
    anything.
    """
    contract = ir.get("contract") or ir
    writes = may_write(ir)
    out: set = set()
    for fn in contract.get("functions") or []:
        if fn.get("synthetic") or fn.get("overridden"):
            continue
        if (fn.get("visibility") or "") not in {"public", "external"}:
            continue
        if (fn.get("mutability") or "") in {"view", "pure"} or (fn.get("name") or "") in {"", "constructor"}:
            continue
        written = writes.get(fn.get("name") or "")
        if written is None:
            return None
        out |= written
    return out


def _only_fixed(expr: str, changeable: Optional[set]) -> bool:
    """
    Whether an invariant mentions only state no entry point can change.

    Such a fact follows from the deployed values, which are reported once as
    x == value, so repeating it per function or as a relation between two
    fixed values adds nothing.
    """
    if changeable is None:
        return False
    names = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", expr)) - {"old", "length", "sum"}
    return bool(names) and not (names & changeable)


def fixed_after_deployment(ir: Dict[str, Any], calls: List[Dict[str, Any]]) -> List[str]:
    """
    State no function can change, equal to its value right after deployment.

    When no public or external function can write a variable by any route,
    and none can be re-entered, the variable keeps the value the constructor
    gave it for the life of the deployed contract. The value is read from the
    state recorded before the first call after deployment, and every later
    recorded state must agree with it.
    """
    contract = ir.get("contract") or ir
    entries = [
        f for f in contract.get("functions") or []
        if not f.get("synthetic") and not f.get("overridden")
        and (f.get("visibility") or "") in {"public", "external"}
        and (f.get("mutability") or "") not in {"view", "pure"}
        and (f.get("name") or "") not in {"", "constructor"}
    ]
    writes = may_write(ir)
    changed: set = set()
    for fn in entries:
        written = writes.get(fn.get("name") or "")
        if written is None:
            return []
        changed |= written
    seen: Dict[str, set] = {}
    for call in calls:
        if call.get("function") == "constructor":
            continue
        for phase in ("pre", "post"):
            for name, value in ((call.get(phase) or {}).get("values") or {}).items():
                seen.setdefault(name, set()).add(value)
    out: List[str] = []
    for name, values in sorted(seen.items()):
        base = name[: -len("_length")] if name.endswith("_length") else name
        if base in changed or len(values) != 1:
            continue
        label = f"{base}.length" if name.endswith("_length") else name
        out.append(f"{label} == {next(iter(values))}")
    return out


def final_report(
    ir: Dict[str, Any],
    audit: Dict[str, Any],
    relations: Dict[str, List[Dict[str, Any]]],
    loopsynth_dir: Path,
    source: bytes,
    checked: bool,
    solc: str = "",
    calls: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Collect the invariants InvSol reports for one contract.

    Only invariants the solver has verified are reported. Loop relations come
    from the audit already run on them; LoopSynth candidates are checked here
    against every loop of the method they were proposed for; contract-level
    invariants are those preserved by every state-changing function.
    Unverified postconditions are kept apart, so they can be inspected but
    are never scored as InvSol output.
    """
    contract = ir.get("contract") or ir
    loops = _loops_by_function(ir)
    loop_src = {
        loop.get("loop_id") or "": loop.get("src")
        for items in loops.values()
        for loop in items
    }

    reported: List[Dict[str, Any]] = []
    seen = set()
    changeable = _changeable_state(ir)

    dropped = {"type_implied": 0}

    def add(record: Dict[str, Any]) -> None:
        key = (record["scope"], record.get("loop_id") or record.get("function") or "", _normal(record["expr"]))
        if key in seen:
            return
        if record["scope"] in {"loop", "post", "contract"} and type_implied(record["expr"]):
            seen.add(key)
            dropped["type_implied"] += 1
            return
        seen.add(key)
        record["uses_ghost"] = any(re.search(rf"\b{g}\b", record["expr"]) for g in GHOSTS)
        reported.append(record)

    for verdict in audit.get("verdicts") or []:
        if verdict.get("status") != VERDICT_VERIFIED or not verdict.get("invariant"):
            continue
        loop_id = verdict.get("loop_id") or ""
        add(
            {
                "scope": "post" if verdict.get("scope") == "post" else "loop",
                "function": _function_of(loop_id),
                "loop_id": loop_id,
                "line": _line_of(source, loop_src.get(loop_id)),
                "expr": verdict["invariant"],
                "source": verdict.get("origin") or "inference",
            }
        )

    strategies: Dict[str, Dict[str, int]] = dict(audit.get("strategies") or {})
    cache: Dict[Tuple[str, str], str] = {}
    already_checked = bool(audit.get("loopsynth_checked"))
    for method, by_strategy in ({} if already_checked else read_loopsynth(loopsynth_dir)).items():
        method_loops = loops.get(method) or []
        for strategy, candidates in by_strategy.items():
            tally = strategies.setdefault(strategy, {"candidates": 0, "verified": 0})
            for expr in dict.fromkeys(candidates):
                tally["candidates"] += 1
                verified_on = _verify_on_loops(expr, method_loops, checked, cache)
                if verified_on:
                    tally["verified"] += 1
                for loop_id in verified_on:
                    add(
                        {
                            "scope": "loop",
                            "function": method,
                            "loop_id": loop_id,
                            "line": _line_of(source, loop_src.get(loop_id)),
                            "expr": expr,
                            "source": f"loopsynth:{strategy}",
                        }
                    )

    function_src = {
        fn.get("name") or "": fn.get("src")
        for fn in contract.get("functions") or []
        if not fn.get("synthetic") and not fn.get("overridden")
    }
    for verdict in audit.get("function_post") or []:
        if verdict.get("status") != VERDICT_VERIFIED:
            continue
        checked_everywhere = any(pattern.match(verdict["invariant"]) for pattern in CHECKED_EVERYWHERE)
        if _only_fixed(verdict["invariant"], changeable) or checked_everywhere:
            continue
        name = (verdict.get("loop_id") or "").split("::")[0]
        add(
            {
                "scope": "post",
                "function": name,
                "loop_id": "",
                "line": _line_of(source, function_src.get(name)),
                "expr": verdict["invariant"],
                "source": verdict.get("origin") or "daikon",
            }
        )

    for verdict in audit.get("function_pre") or []:
        if verdict.get("status") != VERDICT_VERIFIED:
            continue
        name = (verdict.get("loop_id") or "").split("::")[0]
        add(
            {
                "scope": "pre",
                "function": name,
                "loop_id": "",
                "line": _line_of(source, function_src.get(name)),
                "expr": verdict["invariant"],
                "source": verdict.get("origin") or "require",
            }
        )

    public = {
        fn.get("name") or ""
        for fn in contract.get("functions") or []
        if not fn.get("synthetic") and not fn.get("overridden")
        and (fn.get("visibility") or "") in {"public", "external"}
        and (fn.get("name") or "") != "constructor"
    }
    from_ir = [] if audit.get("auditor") == "source" else contract.get("access_dependencies") or []
    for dependency in from_ir:
        name = dependency.get("function") or ""
        condition = (dependency.get("condition") or "").strip()
        if not condition or name not in public or not str(dependency.get("source") or "").startswith("modifier:"):
            continue
        # A modifier's checks run before the body, so every execution that
        # completes started in a state where they held.
        add(
            {
                "scope": "pre",
                "function": name,
                "loop_id": "",
                "line": _line_of(source, function_src.get(name)),
                "expr": condition,
                "source": dependency["source"],
            }
        )

    for expr in fixed_after_deployment(ir, calls or []):
        add({"scope": "contract", "function": "", "loop_id": "", "line": None, "expr": expr, "source": "unwritten"})

    sources = audit.get("contract_sources") or {}
    for expr in audit.get("contract_invariants") or []:
        if _only_fixed(expr, changeable):
            continue
        add({"scope": "contract", "function": "", "loop_id": "", "line": None, "expr": expr,
             "source": sources.get(expr, "template")})

    proved_posts = {
        (_function_of(v.get("loop_id") or ""), _normal(v.get("invariant") or ""))
        for v in audit.get("verdicts") or []
        if v.get("scope") == "post" and v.get("status") == VERDICT_VERIFIED
    }
    categories = {
        loop.get("loop_id") or "": loop.get("category") or "simple"
        for items in loops.values()
        for loop in items
    }
    by_class: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    for record in reported:
        record["class"] = invariant_class(record["expr"])
        by_class[record["class"]] = by_class.get(record["class"], 0) + 1
        if record.get("loop_id") and record["loop_id"] in categories:
            record["loop_category"] = categories[record["loop_id"]]
            by_category[record["loop_category"]] = by_category.get(record["loop_category"], 0) + 1

    unchecked = [
        {"function": fn, "expr": rel.get("expr"), "origin": rel.get("origin")}
        for fn, items in (relations or {}).items()
        for rel in items
        if rel.get("scope") == "post" and (fn, _normal(rel.get("expr") or "")) not in proved_posts
    ]

    return {
        "contract": contract.get("name") or "",
        "solc": solc,
        "checked_arithmetic": checked,
        "reported": reported,
        "counts": {
            "reported": len(reported),
            "loop": sum(1 for r in reported if r["scope"] == "loop"),
            "pre": sum(1 for r in reported if r["scope"] == "pre"),
            "post": sum(1 for r in reported if r["scope"] == "post"),
            "contract": sum(1 for r in reported if r["scope"] == "contract"),
            "uses_ghost": sum(1 for r in reported if r["uses_ghost"]),
            "dropped_type_implied": dropped["type_implied"],
            "by_class": by_class,
            "by_loop_category": by_category,
        },
        "strategies": strategies,
        "unchecked_postconditions": unchecked,
        "violations": violations(ir, audit, source),
    }
