from __future__ import annotations

import re

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .encode import LoopModel, VerificationCondition, build_conditions, build_loop_model
from .encode import build_function_condition, build_function_model
from .expr import ParseError, parse_expression

VERDICT_VERIFIED = "verified"
VERDICT_REFUTED = "refuted"
VERDICT_UNKNOWN = "unknown"
VERDICT_UNSUPPORTED = "unsupported"
REENTRY_DETAIL = "broken by a call back into the contract"


@dataclass
class Verdict:
    """
    The outcome for one candidate invariant.

    An invariant counts as verified only when both establishment and
    preservation are discharged. Anything the encoder or solver could not settle
    is reported as unknown rather than assumed to hold.
    """

    loop_id: str
    invariant: str
    status: str
    detail: str = ""
    counterexample: Dict[str, str] = field(default_factory=dict)
    conditions: List[Dict[str, Any]] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=list)
    scope: str = ""
    origin: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "loop_id": self.loop_id,
            "invariant": self.invariant,
            "status": self.status,
            "detail": self.detail,
            "counterexample": self.counterexample,
            "conditions": self.conditions,
            "assumptions": self.assumptions,
            "scope": self.scope,
            "origin": self.origin,
        }


def z3_available() -> bool:
    try:
        import z3  # noqa: F401
    except ImportError:
        return False
    return True


def solve(smt: str) -> Tuple[str, Dict[str, str]]:
    """
    Ask the solver whether the negated goal is satisfiable.

    A satisfying assignment means the invariant can be violated, and the model
    is returned as the counterexample. Unsatisfiable means it holds.
    """
    if not smt.strip():
        return VERDICT_UNSUPPORTED, {}

    try:
        import z3
    except ImportError:
        return VERDICT_UNKNOWN, {}

    solver = z3.Solver()
    try:
        solver.from_string(smt)
    except Exception as exc:  # z3 raises bare exceptions on malformed input
        return VERDICT_UNSUPPORTED, {"error": str(exc)}

    result = solver.check()
    if result == z3.unsat:
        return VERDICT_VERIFIED, {}
    if result == z3.sat:
        model = solver.model()
        assignment = {str(d.name()): str(model[d]) for d in model.decls()}
        return VERDICT_REFUTED, assignment
    return VERDICT_UNKNOWN, {}


def check_invariant(model: LoopModel, invariant: str) -> Verdict:
    conditions = build_conditions(model, invariant)

    records: List[Dict[str, Any]] = []
    assumptions: List[str] = []
    counterexample: Dict[str, str] = {}
    statuses: List[str] = []

    for condition in conditions:
        status, assignment = solve(condition.smt)
        statuses.append(status)
        assumptions.extend(condition.assumptions)
        records.append({**condition.to_dict(), "status": status})
        if status == VERDICT_REFUTED and not counterexample:
            counterexample = assignment
            counterexample["failing_condition"] = condition.kind

    if VERDICT_REFUTED in statuses:
        failing = [c["kind"] for c in records if c["status"] == VERDICT_REFUTED]
        return Verdict(
            loop_id=model.loop_id,
            invariant=invariant,
            status=VERDICT_REFUTED,
            detail=f"failed {', '.join(failing)}",
            counterexample=counterexample,
            conditions=records,
            assumptions=sorted(set(assumptions)),
        )

    if VERDICT_UNSUPPORTED in statuses:
        return Verdict(
            loop_id=model.loop_id,
            invariant=invariant,
            status=VERDICT_UNSUPPORTED,
            detail="outside the supported fragment",
            conditions=records,
            assumptions=sorted(set(assumptions)),
        )

    if all(s == VERDICT_VERIFIED for s in statuses) and statuses:
        return Verdict(
            loop_id=model.loop_id,
            invariant=invariant,
            status=VERDICT_VERIFIED,
            detail="establishment and preservation both discharged",
            conditions=records,
            assumptions=sorted(set(assumptions)),
        )

    return Verdict(
        loop_id=model.loop_id,
        invariant=invariant,
        status=VERDICT_UNKNOWN,
        detail="solver did not settle every condition",
        conditions=records,
        assumptions=sorted(set(assumptions)),
    )


def checked_arithmetic(version: Optional[str]) -> bool:
    """
    Whether arithmetic reverts on overflow for this compiler version.

    Solidity 0.8.0 made overflow revert by default. Before it, arithmetic wraps.
    An unknown version is treated as 0.8 or later.
    """
    match = re.match(r"\D*(\d+)\.(\d+)\.(\d+)", version or "")
    if not match:
        return True
    return tuple(int(part) for part in match.groups()) >= (0, 8, 0)


def audit_contract(
    ir: Dict[str, Any],
    relations: Dict[str, Sequence[Any]],
    checked: bool = True,
) -> List[Verdict]:
    """
    Check every loop-scoped relation against the loop it belongs to.
    """
    contract = ir.get("contract") or ir
    verdicts: List[Verdict] = []

    for fn in contract.get("functions") or []:
        name = fn.get("name") or ""
        candidates = list(relations.get(name) or [])
        if not candidates:
            continue

        for loop in fn.get("loops") or []:
            loop_id = loop.get("loop_id") or ""
            try:
                model = build_loop_model(loop, checked=checked)
            except ParseError as exc:
                # One loop the encoder cannot express must not take the rest of
                # the contract with it. Record why and carry on.
                verdicts.append(
                    Verdict(
                        loop_id=loop_id,
                        invariant="",
                        status=VERDICT_UNKNOWN,
                        detail=f"loop could not be encoded: {exc}",
                    )
                )
                continue

            for relation in candidates:
                scope = _field(relation, "scope")
                if scope != "loop":
                    continue
                owner = _field(relation, "loop_id")
                if owner and loop_id and owner != loop_id:
                    continue
                verdicts.append(check_invariant(model, _field(relation, "expr")))

    return verdicts


def _field(relation: Any, name: str) -> str:
    if isinstance(relation, dict):
        return str(relation.get(name) or "")
    return str(getattr(relation, name, "") or "")


def _direct_writes(fn: Dict[str, Any]) -> Set[str]:
    out = {str(n) for n in fn.get("writes") or [] if n}
    out |= {str(t["var"]) for t in fn.get("storage_writes") or [] if t.get("var")}
    out |= {str(e["var"]) for e in fn.get("length_effects") or [] if e.get("var")}
    return out


def may_write(ir: Dict[str, Any]) -> Dict[str, Optional[Set[str]]]:
    """
    Every state variable each function can change, by any route.

    A function changes what it assigns itself, what its modifiers assign, and
    what any internal function it calls assigns, transitively. A function that
    makes an external call, directly or through a callee or modifier, can be
    re-entered, and the reentrant call can change anything, so its entry is
    None. A modifier with no recorded effects is also treated as None, because
    nothing is known about it.
    """
    contract = ir.get("contract") or ir
    functions = [f for f in contract.get("functions") or [] if not f.get("synthetic")]
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for fn in functions:
        by_name.setdefault(fn.get("name") or "", []).append(fn)
    modifiers = contract.get("modifier_effects")

    def closure(fn: Dict[str, Any]) -> Optional[Set[str]]:
        writes: Set[str] = set()
        seen: Set[int] = set()
        stack = [("function", fn)]
        while stack:
            kind, item = stack.pop()
            if kind == "function":
                if id(item) in seen:
                    continue
                seen.add(id(item))
                if item.get("external_calls"):
                    return None
                writes |= _direct_writes(item)
                for name in item.get("modifiers") or []:
                    stack.append(("modifier", name))
                for name in item.get("internal_calls") or []:
                    for callee in by_name.get(name, []):
                        stack.append(("function", callee))
            else:
                if modifiers is None or item not in modifiers:
                    return None
                effect = modifiers[item]
                if effect.get("external"):
                    return None
                writes |= set(effect.get("writes") or [])
                for name in effect.get("calls") or []:
                    for callee in by_name.get(name, []):
                        stack.append(("function", callee))
        return writes

    return {fn.get("name") or "": closure(fn) for fn in functions}


def _state_names(ir: Dict[str, Any]) -> Set[str]:
    state = (ir.get("contract") or ir).get("state") or {}
    names = {v.get("name") for v in state.get("variables") or [] if v.get("name")}
    names |= {m.get("name") for m in state.get("mappings") or [] if m.get("name")}
    return {str(n) for n in names}


def _function_model(fn: Dict[str, Any], writes: Optional[Set[str]], everything: Set[str]):
    model = build_function_model(fn)
    if writes is None:
        model.writes = set(everything) | model.writes
        model.notes.append("may be re-entered or runs code whose effects are unknown, so any state may change")
    else:
        model.writes = set(writes) | model.writes
    return model


def audit_function_postconditions(
    ir: Dict[str, Any],
    candidates: Dict[str, Sequence[str]],
) -> List[Verdict]:
    """
    Check two-state postconditions such as x == old(x) for each function.

    Only a property over state the function cannot change is verified; any
    other comes back unknown, because written values are not modelled.
    """
    contract = ir.get("contract") or ir
    writes = may_write(ir)
    everything = _state_names(ir)
    verdicts: List[Verdict] = []
    for fn in contract.get("functions") or []:
        name = fn.get("name") or ""
        if fn.get("synthetic") or fn.get("overridden") or name not in candidates:
            continue
        model = _function_model(fn, writes.get(name), everything)
        for invariant in candidates[name]:
            try:
                parse_expression(invariant)
            except ParseError as exc:
                verdicts.append(Verdict(loop_id=f"{name}::post", invariant=invariant,
                                        status=VERDICT_UNSUPPORTED, detail=str(exc)))
                continue
            condition = build_function_condition(model, invariant)
            if not condition.smt:
                verdicts.append(Verdict(loop_id=f"{name}::post", invariant=invariant,
                                        status=VERDICT_UNKNOWN, detail="could not encode"))
                continue
            status, _ = solve(condition.smt)
            verdicts.append(
                Verdict(
                    loop_id=f"{name}::post",
                    invariant=invariant,
                    status=VERDICT_VERIFIED if status == VERDICT_VERIFIED else VERDICT_UNKNOWN,
                    detail="holds for every execution of this function" if status == VERDICT_VERIFIED
                    else "the function may change the state it mentions",
                    assumptions=condition.assumptions,
                )
            )
    return verdicts


def audit_contract_invariants(
    ir: Dict[str, Any],
    invariants: Sequence[str],
    checked: bool = True,
) -> List[Verdict]:
    """
    Check each contract-level invariant against every function that can run.

    An invariant is only established for the contract if no function breaks it,
    so each is checked at the entry and exit of every state-changing function.
    A function that writes none of the locations mentioned preserves it, which
    is what makes the check compositional: the loops inside that function need
    not be examined again.
    """
    contract = ir.get("contract") or ir
    verdicts: List[Verdict] = []
    writes = may_write(ir)
    everything = _state_names(ir)

    functions = [
        fn
        for fn in contract.get("functions") or []
        if not fn.get("synthetic")
        and not fn.get("overridden")
        and (fn.get("mutability") or "") not in {"view", "pure"}
        and (fn.get("visibility") or "") in {"public", "external"}
        and (fn.get("name") or "") not in {"", "constructor"}
    ]

    for invariant in invariants:
        # Some templates state properties the solver fragment cannot express,
        # such as pairwise distinctness or membership of an observed key set.
        # Those get one verdict saying so, rather than an identical unknown
        # against every function.
        try:
            parse_expression(invariant)
        except ParseError as exc:
            verdicts.append(
                Verdict(
                    loop_id="contract",
                    invariant=invariant,
                    status=VERDICT_UNSUPPORTED,
                    detail=f"outside the checkable fragment: {exc}",
                )
            )
            continue

        if not checked and re.search(r"[-+*]", invariant):
            verdicts.append(
                Verdict(
                    loop_id="contract",
                    invariant=invariant,
                    status=VERDICT_UNKNOWN,
                    detail="arithmetic wraps before Solidity 0.8 and is not modelled at function level",
                )
            )
            continue

        for fn in functions:
            model = _function_model(fn, writes.get(fn.get("name") or ""), everything)
            condition = build_function_condition(model, invariant)
            if not condition.smt:
                verdicts.append(
                    Verdict(
                        loop_id=condition.loop_id,
                        invariant=invariant,
                        status=VERDICT_UNKNOWN,
                        detail=condition.assumptions[0] if condition.assumptions else "",
                        assumptions=condition.assumptions,
                    )
                )
                continue

            status, counterexample = solve(condition.smt)
            if status == VERDICT_VERIFIED:
                outcome = VERDICT_VERIFIED
                detail = "preserved by this function"
            else:
                # A write whose stored value is unmodelled leaves the exit state
                # unconstrained, so a counterexample here is not a real
                # violation, only a failure to rule one out.
                outcome = VERDICT_UNKNOWN
                detail = "this function may write the state it mentions"

            verdicts.append(
                Verdict(
                    loop_id=condition.loop_id,
                    invariant=invariant,
                    status=outcome,
                    detail=detail,
                    counterexample=counterexample if outcome != VERDICT_VERIFIED else {},
                    assumptions=condition.assumptions,
                )
            )

    return verdicts


def summarise(verdicts: Sequence[Verdict]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    for verdict in verdicts:
        counts[verdict.status] = counts.get(verdict.status, 0) + 1

    checked = len(verdicts)
    verified = counts.get(VERDICT_VERIFIED, 0)
    decided = verified + counts.get(VERDICT_REFUTED, 0)

    return {
        "checked": checked,
        "counts": counts,
        "precision": round(verified / decided, 4) if decided else None,
        "solver": "z3" if z3_available() else "unavailable",
    }


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Verify candidate loop invariants.")
    ap.add_argument("ir")
    ap.add_argument("relations")
    ap.add_argument("-o", "--out")
    args = ap.parse_args(argv)

    ir = json.loads(Path(args.ir).read_text(encoding="utf-8"))
    relations = json.loads(Path(args.relations).read_text(encoding="utf-8"))

    if not z3_available():
        print("z3 is not installed; every condition will be reported as unknown.")
        print("Install it with: pip install z3-solver")

    verdicts = audit_contract(ir, relations)
    report = {
        "summary": summarise(verdicts),
        "verdicts": [v.to_dict() for v in verdicts],
    }

    text = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"checked {len(verdicts)} invariants -> {args.out}")
    else:
        print(text)

    for status, count in sorted(report["summary"]["counts"].items()):
        print(f"  {status:12s} {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
