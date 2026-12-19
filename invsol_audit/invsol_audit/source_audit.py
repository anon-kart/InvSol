from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .auditor import VERDICT_UNKNOWN, VERDICT_VERIFIED, Verdict
from .mining import Mined, mine
from .solast import Program, compile_units, walk
from .verify import DEFAULT_TIMEOUT_MS, SOLVER_STATS, SourceVerifier, stage_deadline


class SourceAudit:
    """
    Runs every check of the Static Code Auditor over the contract source.

    Loops are checked first, so their verified invariants can summarise the
    loops inside functions when contract invariants are checked. Loops are then
    checked again with the contract invariants assumed at entry to each public
    function, because many loop bounds only follow from a property the rest of
    the contract maintains.

    A refinement round usually asks again about most of the candidates of the
    round before. Checks of the same candidates under the same assumptions and
    the same loop summaries give the same verdicts, so they are kept and
    reused instead of being run again.
    """

    def __init__(
        self,
        program: Program,
        contract: str,
        source: bytes,
        checked: bool = True,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        arithmetic: str = "bv",
        slicing: bool = True,
    ) -> None:
        self.program = program
        self.contract = contract
        self.source = source
        self.checked = checked
        self.timeout_ms = timeout_ms
        self.arithmetic = arithmetic
        self.slicing = slicing
        self._mined: Optional[Mined] = None
        self._memo: Dict[Tuple[Any, ...], Any] = {}

    def _remember(self, key: Tuple[Any, ...], compute: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = compute()
        return copy.deepcopy(self._memo[key])

    def mined(self) -> Mined:
        if self._mined is None:
            try:
                self._mined = mine(self.program, self.contract, self.source)
            except Exception as exc:
                print(f"[SA] Structural candidates could not be read ({exc})")
                self._mined = Mined()
        return self._mined

    @classmethod
    def open(
        cls,
        path: str,
        contract: str,
        checked: bool = True,
        solc: Optional[str] = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        arithmetic: str = "bv",
        slicing: bool = True,
    ) -> Optional["SourceAudit"]:
        try:
            program = Program(compile_units(path, solc))
            program.contract(contract)
        except Exception as exc:
            print(f"[SA] Source-level auditor unavailable ({exc}); falling back to the summary encoder")
            return None
        return cls(program, contract, Path(path).read_bytes(), checked, timeout_ms, arithmetic, slicing)

    def verifier(self) -> SourceVerifier:
        verifier = SourceVerifier(
            self.program,
            self.contract,
            checked=self.checked,
            timeout_ms=self.timeout_ms,
            arithmetic=self.arithmetic,
            slicing=self.slicing,
        )
        verifier.source = self.source
        return verifier

    def settle_in_integers(
        self,
        ir: Dict[str, Any],
        loop_candidates: Dict[str, Sequence[Any]],
        loops: List[Verdict],
        contract: List[Verdict],
        post: List[Verdict],
        established: List[str],
    ) -> Tuple[List[Verdict], List[Verdict], List[Verdict]]:
        """
        Check again in integer arithmetic what bit-vector arithmetic left unknown.

        Wrapping arithmetic over bit-vectors forces the solver to convert
        between integers and bit-vectors, and many queries about plain
        overflow time out. The integer model wraps the same way with explicit
        ranges and settles them quickly. A proof there holds for every value,
        so it is kept. A counterexample is kept only when the contract uses
        no operator the integer model approximates.
        """
        open_loops = {(v.loop_id, v.scope, v.invariant) for v in loops if v.status == VERDICT_UNKNOWN}
        open_contract = [v.invariant for v in contract if v.status == VERDICT_UNKNOWN]
        open_post: Dict[str, List[str]] = {}
        for v in post:
            if v.status == VERDICT_UNKNOWN and v.loop_id.endswith("::post"):
                open_post.setdefault(v.loop_id.split("::")[0], []).append(v.invariant)
        if not (open_loops or open_contract or open_post):
            return loops, contract, post
        exact = SourceVerifier(
            self.program,
            self.contract,
            checked=self.checked,
            timeout_ms=self.timeout_ms,
            arithmetic="int",
            slicing=self.slicing,
        )
        exact.source = self.source
        trust_refutations = not uses_bit_operations(self.program, self.contract)

        def better(old: Verdict, new: Optional[Verdict]) -> Verdict:
            if new is None or new.status == VERDICT_UNKNOWN:
                return old
            if new.status != VERDICT_VERIFIED and not trust_refutations:
                return old
            new.origin = new.origin or old.origin
            new.detail = f"{new.detail} (integer arithmetic)"
            return new

        if open_loops:
            wanted = {(loop, expr) for loop, _, expr in open_loops}
            retry: Dict[str, List[Any]] = {}
            for fn, items in loop_candidates.items():
                kept = [item for item in items if any(expr == _expr_of(item) for _, expr in wanted)]
                if kept:
                    retry[fn] = kept
            found = {(v.loop_id, v.scope, v.invariant): v for v in exact.verify_loops(retry, ir, assume=established)}
            loops = [better(v, found.get((v.loop_id, v.scope, v.invariant))) if v.status == VERDICT_UNKNOWN else v for v in loops]
        if open_contract:
            found = {v.invariant: v for v in exact.verify_contract_invariants(list(established) + open_contract)}
            contract = [better(v, found.get(v.invariant)) if v.status == VERDICT_UNKNOWN else v for v in contract]
        if open_post:
            found = {(v.loop_id, v.invariant): v for v in exact.verify_function_conditions({}, open_post, assume=established)}
            post = [better(v, found.get((v.loop_id, v.invariant))) if v.status == VERDICT_UNKNOWN else v for v in post]
        return loops, contract, post

    def run(
        self,
        ir: Dict[str, Any],
        loop_candidates: Dict[str, Sequence[Any]],
        contract_candidates: Sequence[str],
        post_candidates: Dict[str, Sequence[str]],
        origins: Optional[Dict[Tuple[str, str], str]] = None,
    ) -> Dict[str, List[Verdict]]:
        before = dict(SOLVER_STATS)
        clock = time.perf_counter()
        spent: Dict[str, float] = {}

        def lap(stage: str) -> None:
            nonlocal clock
            now = time.perf_counter()
            spent[stage] = spent.get(stage, 0.0) + now - clock
            clock = now

        verifier = self.verifier()

        def check_loops() -> Tuple[List[Verdict], Dict[int, List[str]], List[Any]]:
            found = verifier.verify_loops(loop_candidates, ir)
            return found, verifier.loop_invariants, verifier.out_of_scope

        with stage_deadline(0.25):
            loops, verifier.loop_invariants, verifier.out_of_scope = self._remember(
                ("loops", _canonical(loop_candidates)), check_loops
            )
        lap("loops")
        contract: List[Verdict] = []
        contract_candidates = list(contract_candidates)
        contract_candidates += [t for t in verifier.solvency_candidates() if t not in contract_candidates]
        if contract_candidates:
            summaries = _fingerprint(verifier.loop_invariants)

            def check_contract() -> Tuple[List[Verdict], List[str]]:
                found = verifier.verify_contract_invariants(list(contract_candidates))
                return found, list(verifier.contract_invariants)

            with stage_deadline(0.35):
                contract, kept = self._remember(("contract", tuple(contract_candidates), summaries), check_contract)
            verifier.contract_invariants = kept
        established = list(verifier.contract_invariants)
        lap("contract")
        open_functions = {_function_of(v.loop_id) for v in loops if v.status != VERDICT_VERIFIED}
        if established and open_functions:
            again = self.verifier()
            retry = {fn: items for fn, items in loop_candidates.items() if fn in open_functions}
            with stage_deadline(0.2):
                loops = _keep_stronger(loops, again.verify_loops(retry, ir, assume=established))
            for node, texts in again.loop_invariants.items():
                known = verifier.loop_invariants.setdefault(node, [])
                known.extend(t for t in texts if t not in known)
        lap("loops")
        skipped = {(loop, expr) for loop, expr, _ in verifier.out_of_scope}
        if skipped:
            print(f"[SA] {len(skipped)} loop candidates name a variable outside the loop's scope and were not checked")
        context = (tuple(established), _fingerprint(verifier.loop_invariants))
        with stage_deadline(0.3):
            pre = self._remember(("pre",) + context, lambda: verifier.verify_entry_requires(self.source, assume=established))
        post = []
        with stage_deadline(0.7):
            for name in sorted(post_candidates, key=lambda n: (verifier.size_of(n), n)):
                texts = list(post_candidates[name])
                post.extend(self._remember(
                    ("post", name, tuple(texts)) + context,
                    lambda: verifier.verify_function_conditions({}, {name: texts}, assume=established),
                ))
        lap("functions")
        if self.arithmetic == "bv":
            loops, contract, post = self.settle_in_integers(ir, loop_candidates, loops, contract, post, established)
            lap("integers")
        if not self.checked:
            post = post + self._remember(("wrap",) + context, lambda: verifier.verify_wraparound(assume=established))
            lap("wraparound")
        post = post + self._remember(
            ("independent",) + context, lambda: verifier.verify_independence(assume=established)
        )
        lap("independence")
        post = post + self._remember(("block",) + context, lambda: verifier.verify_block_values(assume=established))
        lap("block values")
        post = post + self._remember(("order",) + context, lambda: verifier.verify_order(assume=established))
        lap("order")
        labels = origins or {}
        for verdict in contract:
            verdict.origin = verdict.origin or labels.get(("contract", verdict.invariant), "")
        for verdict in post:
            function = verdict.loop_id.split("::")[0]
            verdict.origin = verdict.origin or labels.get((function, verdict.invariant), "")
        print(
            f"[SA] {int(SOLVER_STATS['queries'] - before['queries'])} solver queries in "
            f"{SOLVER_STATS['seconds'] - before['seconds']:.1f}s, "
            f"{int(SOLVER_STATS['unknown'] - before['unknown'])} returned unknown"
        )
        skipped = int(SOLVER_STATS["skipped"] - before["skipped"])
        if skipped:
            print(f"[SA] The time budget ran out; {skipped} queries were answered unknown without solving")
        memout = int(SOLVER_STATS["memout"] - before["memout"])
        if memout:
            print(f"[SA] {memout} queries reached the solver memory bound and were answered unknown")
        print(
            f"[SA] Decided queries that took more than 1s: "
            f"{int(SOLVER_STATS['decided_over_1s'] - before['decided_over_1s'])}, more than 2s: "
            f"{int(SOLVER_STATS['decided_over_2s'] - before['decided_over_2s'])}"
        )
        print("[SA] Time by check: " + ", ".join(f"{stage} {seconds:.1f}s" for stage, seconds in spent.items()))
        return {"loops": loops, "contract": contract, "pre": pre, "post": post}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _fingerprint(loop_invariants: Dict[Any, Sequence[str]]) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    return tuple(sorted((str(node), tuple(texts)) for node, texts in loop_invariants.items()))


BIT_OPERATORS = {"&", "|", "^", "<<", ">>", "**", "&=", "|=", "^=", "<<=", ">>="}


def uses_bit_operations(program: Any, contract: str) -> bool:
    """
    Whether the contract computes with operators the integer model approximates.

    Integer arithmetic gives bitwise operators, shifts by a variable and
    powers a fresh value within bounds, so a counterexample may rest on a
    value the EVM would never produce.
    """
    for fn in program.functions(program.contract(contract)):
        for node in walk(fn):
            if node.get("nodeType") in ("BinaryOperation", "Assignment") and node.get("operator") in BIT_OPERATORS:
                return True
            if node.get("nodeType") == "UnaryOperation" and node.get("operator") == "~":
                return True
    return False


def _function_of(loop_id: str) -> str:
    name = (loop_id or "").split("#")[0]
    return name.split(".", 1)[1] if "." in name else name


def _expr_of(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("expr") or "")
    return str(getattr(item, "expr", item))


def _keep_stronger(first: List[Verdict], second: List[Verdict]) -> List[Verdict]:
    by_key = {(v.loop_id, v.scope, v.invariant): v for v in second}
    out: List[Verdict] = []
    for verdict in first:
        better = by_key.get((verdict.loop_id, verdict.scope, verdict.invariant))
        if better is not None and (better.status == VERDICT_VERIFIED or verdict.status != VERDICT_VERIFIED):
            out.append(better)
        else:
            out.append(verdict)
    return out
