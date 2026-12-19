from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

PREDICATE = re.compile(r"^line (\d+): (.+) is (true|false)$")
IF_HEAD = re.compile(r"\bif\s*\(\s*")
UNITS = re.compile(r"\b(?:wei|gwei|szabo|finney|ether|seconds|minutes|hours|days|weeks|years)\b")
CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
CASTS = {"address", "payable", "uint", "uint256", "int", "int256", "old"}
ORIGIN = "refinement:conditional_splitting"
MAX_PER_CANDIDATE = 2
MAX_PER_ROUND = 60


@dataclass
class Repairs:
    """
    Candidates rewritten from refuted ones, waiting for the next round.

    A refuted candidate often held on every recorded execution because the
    fuzzer never took one side of a branch. Its counterexample names the
    branch and the side that breaks it, so the candidate is kept for the
    other side only. This is LoopSynth's conditional splitting, with the
    condition taken from the solver's path predicates instead of from the
    loop body.
    """

    post: Dict[str, Dict[str, str]] = field(default_factory=dict)
    loop: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    seen: Set[Tuple[str, str]] = field(default_factory=set)

    def __len__(self) -> int:
        return sum(len(v) for v in self.post.values()) + sum(len(v) for v in self.loop.values())

    def add_post(self, function: str, expr: str) -> bool:
        key = (f"post:{function}", _normal(expr))
        if key in self.seen:
            return False
        self.seen.add(key)
        self.post.setdefault(function, {})[expr] = ORIGIN
        return True

    def add_loop(self, method: str, loop_id: str, expr: str) -> bool:
        key = (f"loop:{loop_id}", _normal(expr))
        if key in self.seen:
            return False
        self.seen.add(key)
        self.loop.setdefault(method, []).append(
            {"expr": expr, "scope": "loop", "loop_id": loop_id, "origin": ORIGIN}
        )
        return True

    def merge_post(self, candidates: Dict[str, List[str]], origins: Dict[tuple, str]) -> int:
        added = 0
        for function, exprs in self.post.items():
            present = candidates.setdefault(function, [])
            for expr, origin in exprs.items():
                if expr not in present:
                    present.append(expr)
                    added += 1
                origins.setdefault((function, expr), origin)
        return added

    def merge_loop(self, candidates: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
        merged = {method: list(items) for method, items in candidates.items()}
        for method, items in self.loop.items():
            present = {(c.get("loop_id") or "", _normal(c.get("expr") or "")) for c in merged.get(method, [])}
            for item in items:
                if (item["loop_id"], _normal(item["expr"])) not in present:
                    merged.setdefault(method, []).append(dict(item))
        return merged


def _normal(expr: str) -> str:
    return re.sub(r"\s+", "", expr or "")


def strip_old(text: str) -> str:
    """The expression with every old(...) wrapper removed."""
    out = text or ""
    while True:
        start = out.find("old(")
        if start < 0 or (start > 0 and (out[start - 1].isalnum() or out[start - 1] == "_")):
            return out
        depth = 0
        for index in range(start + 3, len(out)):
            if out[index] == "(":
                depth += 1
            elif out[index] == ")":
                depth -= 1
                if depth == 0:
                    out = out[:start] + out[start + 4:index] + out[index + 1:]
                    break
        else:
            return out


def _canonical(expr: str) -> Set[str]:
    flat = _normal(strip_old(expr)).strip("()")
    forms = {flat}
    for op in ("==", "!="):
        if flat.count(op) == 1:
            left, right = flat.split(op)
            forms.add(f"{right}{op}{left}")
    return forms


def usable_condition(text: str) -> bool:
    """Whether a branch condition can be written in the invariant language."""
    if not text or "==>" in text or "?" in text or UNITS.search(text):
        return False
    return all(name in CASTS for name in CALL.findall(text))


def branch_conditions(predicates: str, source: bytes) -> List[Tuple[str, bool]]:
    """
    The if conditions on a counterexample's path, with the value they took.

    The path predicates also list require statements and loop guards; those
    are already assumed by the auditor or bound the loop, so only conditions
    that open an if statement, in the function or in one of its modifiers,
    are returned.
    """
    lines = (source or b"").decode("utf-8", "replace").split("\n")
    found: List[Tuple[str, bool]] = []
    for item in filter(None, (part.strip() for part in (predicates or "").split(" ; "))):
        match = PREDICATE.match(item)
        if not match:
            continue
        number, text, value = int(match.group(1)), match.group(2).strip(), match.group(3) == "true"
        if not 1 <= number <= len(lines):
            continue
        line = " ".join(lines[number - 1].split())
        head = " ".join(text.split())[:32]
        if not any(line[m.end():].startswith(head) for m in IF_HEAD.finditer(line)):
            continue
        if usable_condition(text) and (text, value) not in found:
            found.append((text, value))
    return found


def split_on(expr: str, condition: str, value: bool, *, at_entry: bool) -> Optional[str]:
    """
    The candidate restricted to the side of the branch the counterexample avoided.

    A postcondition reads its condition in the state the function started in,
    so the condition is wrapped in old(); a loop invariant reads it at the
    loop head. Splits that only restate their own condition, and splits of
    call-outcome facts, which hold vacuously when the call is skipped, are
    not returned.
    """
    if not expr or "==>" in expr or "succeeded(" in expr:
        return None
    if _canonical(expr) & _canonical(condition):
        return None
    guard = f"old({condition})" if at_entry else f"({condition})"
    if value:
        guard = f"!({guard})"
    return f"{guard} ==> ({expr})"


def _owner(verdict: Any) -> Tuple[str, str, str]:
    loop_id = str(getattr(verdict, "loop_id", "") or "")
    scope = str(getattr(verdict, "scope", "") or "")
    if loop_id.endswith("::post"):
        return "post", loop_id[: -len("::post")], ""
    if "#" in loop_id and scope != "post":
        return "loop", loop_id.split("#")[0].split(".")[-1], loop_id
    return "", "", ""


def repairs_from_verdicts(
    verdicts: Iterable[Any],
    source: bytes,
    repairs: Optional[Repairs] = None,
    *,
    limit: int = MAX_PER_ROUND,
) -> Tuple[Repairs, int]:
    """
    Split each refuted postcondition or loop invariant on the branch its
    counterexample took, and return the repairs with the number that are new.
    """
    repairs = repairs if repairs is not None else Repairs()
    added = 0
    for verdict in verdicts:
        if added >= limit:
            break
        if getattr(verdict, "status", "") != "refuted":
            continue
        kind, function, loop_id = _owner(verdict)
        if not kind:
            continue
        predicates = str((getattr(verdict, "counterexample", None) or {}).get("path_predicates") or "")
        made = 0
        for condition, value in branch_conditions(predicates, source):
            if made >= MAX_PER_CANDIDATE:
                break
            expr = split_on(getattr(verdict, "invariant", "") or "", condition, value, at_entry=kind == "post")
            if expr is None:
                continue
            fresh = repairs.add_post(function, expr) if kind == "post" else repairs.add_loop(function, loop_id, expr)
            made += 1
            added += fresh
    return repairs, added
