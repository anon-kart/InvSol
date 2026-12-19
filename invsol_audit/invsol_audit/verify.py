from __future__ import annotations

import os
import re
import select
import signal
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import z3

from .auditor import (
    REENTRY_DETAIL,
    VERDICT_REFUTED,
    VERDICT_UNKNOWN,
    VERDICT_UNSUPPORTED,
    VERDICT_VERIFIED,
    Verdict,
)
from .expr import Binary, Call, Index, Member, Not, Num, ParseError, Var, parse_expression
from .errorcodes import ErrorCodes
from .solast import Program, load_units, walk
from .symexec import (
    ADDRESS,
    ADDRESS_GLOBALS,
    DESTROYED,
    GLOBAL_TYPES,
    PAID,
    REALISTIC_BOUND,
    UINT256,
    Arr,
    Engine,
    Frame,
    Map,
    Payment,
    Ref,
    State,
    Struct,
    Unsupported,
    assembly_effects,
    conj,
    is_constant_decl,
    element,
    MEMORY,
    is_legacy_option,
    over_memory,
    points_to_storage,
    resident_mb,
    scalar_type,
    to_bool,
    to_int,
)

QUANTIFIER = re.compile(r"^\\?(forall|exists)\s+(\w+)\s*:\s*([\w\[\]]+)\s*;\s*(.+)$", re.S)
NESTED_QUANTIFIER = re.compile(r"^([^\\]*?)\s*=>\s*(\\?(?:forall|exists)\s.*)$", re.S)
LOOP_KINDS = ("ForStatement", "WhileStatement", "DoWhileStatement")
DEFAULT_TIMEOUT_MS = 3000
FRAME_BLOCKERS = {"balance", "msg", "block", "tx", "this", "now", "old", "entry", "succeeded", "iterations", "result"}


def _strip_parens(text: str) -> str:
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and index < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


SOLVER_STATS: Dict[str, float] = {
    "queries": 0,
    "seconds": 0.0,
    "unknown": 0,
    "skipped": 0,
    "memout": 0,
    "decided_over_1s": 0,
    "decided_over_2s": 0,
}
SOLVER_DEADLINE: Dict[str, Optional[float]] = {"at": None}


def set_deadline(at: Optional[float]) -> None:
    """
    Stop solving at a wall-clock time.

    A query asked after the deadline is answered unknown without calling the
    solver, and a query asked shortly before it gets only the time left. An
    unknown answer is never reported, so stopping early loses invariants but
    never reports a wrong one.
    """
    SOLVER_DEADLINE["at"] = at


ENTRY_BOUND = "values read from storage start below 2^128"
NO_RUN_LIMIT_MS = 3000
NO_RUN_DETAIL = "no run of the function that returns normally was found, so this would hold only because there is none"


def implication_condition(text: str) -> Optional[str]:
    """The condition of a top-level implication written with ==> or =>, or None if the text is not one."""
    if text.lstrip().startswith("\\forall"):
        return None
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif depth == 0:
            if text.startswith("==>", i):
                return text[:i].strip()
            if text.startswith("=>", i) and (i == 0 or text[i - 1] not in "<>=!"):
                return text[:i].strip()
    return None


def solve_apart(solver: Any, limit_ms: int, room_mb: float) -> str:
    """
    Run one solver query in a forked copy of the process.

    z3 stops a query that passes its memory bound by failing an allocation,
    and after that the solver in the same process no longer decides even
    simple queries. The copy sets the bound, runs the query and sends back
    only the answer: sat, unsat, unknown, or memout when the bound was
    reached. The solver in this process is left as it was. The bound is the
    memory z3 already holds plus the room left under the process limit.
    """
    held = z3.Z3_get_estimated_alloc_size() / 2**20 if hasattr(z3, "Z3_get_estimated_alloc_size") else 0.0
    bound = max(1, int(held + room_mb))
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        answer = b"unknown"
        try:
            os.close(read_end)
            z3.set_param("memory_max_size", bound)
            result = solver.check()
            if result == z3.unknown:
                reason = solver.reason_unknown()
                answer = b"memout" if "memout" in reason or "memory" in reason else b"unknown"
            else:
                answer = str(result).encode()
        except z3.Z3Exception as exc:
            answer = b"memout" if "memory" in str(exc) else b"unknown"
        except BaseException:
            answer = b"unknown"
        finally:
            try:
                os.write(write_end, answer)
            finally:
                os._exit(0)
    os.close(write_end)
    answer = b""
    try:
        ready, _, _ = select.select([read_end], [], [], limit_ms / 1000 + 10)
        if ready:
            answer = os.read(read_end, 16)
    finally:
        os.close(read_end)
        if not answer:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os.waitpid(pid, 0)
    return answer.decode() or "unknown"


@contextmanager
def stage_deadline(share: float):
    """Give one stage of the audit at most this share of the time left before the deadline."""
    at = SOLVER_DEADLINE["at"]
    if at is not None:
        SOLVER_DEADLINE["at"] = min(at, time.time() + share * max(0.0, at - time.time()))
    try:
        yield
    finally:
        SOLVER_DEADLINE["at"] = at
BUILTIN_NAMES = {
    "msg", "block", "tx", "this", "iterations", "result", "true", "false",
    "old", "entry", "sum", "forall", "exists", "uint", "int", "address", "bool",
}
IDENTIFIER = re.compile(r"(?<![\w.\\])([A-Za-z_]\w*)\b(?!\s*\()")
BINDER = re.compile(r"\\?(?:forall|exists)\s+([A-Za-z_]\w*)\s*:")


PATH_PREDICATES = "path_predicates"
MAX_PATH_PREDICATES = 12


def weakest_precondition(path: Sequence[Any], goal: Any) -> Any:
    """
    Path composition: the weakest precondition of the goal over a passive path.

    Symbolic execution leaves every path to the invariant site as a sequence of
    assumptions in program order, with branches merged under guard symbols, so
    one sequence stands for all paths. For a passive program the weakest
    precondition of an assumption P followed by the rest is P => wp(rest), so
    the composition runs backwards from the goal. The verification condition
    holds exactly when the result is valid.
    """
    condition = goal
    for fact in reversed(list(path)):
        condition = z3.Implies(fact, condition)
    return condition


def _names_outside(text: str, visible: Iterable[str]) -> set:
    """Plain names in an invariant that the loop cannot see."""
    known = set(visible) | BUILTIN_NAMES | set(BINDER.findall(text or ""))
    known |= {f"{name}_length" for name in visible}
    found = set(IDENTIFIER.findall(normalise(text or "")))
    return {
        name for name in found
        if name not in known and not name[0].isupper() and not re.match(r"^u?int\d+$|^bytes\d*$", name)
    }


def normalise(text: str) -> str:
    text = text.replace("==>", "=>").replace("\\old(", "old(").replace("\\result", "result")
    return _strip_parens(text)


def mentions_old(text: str) -> bool:
    return bool(re.search(r"\bold\s*\(", normalise(text)))


SIZE_LIMIT = 200000


@dataclass
class Scope:
    names: Dict[str, Tuple[Any, ...]]
    loop: Optional[int] = None
    result: Optional[Tuple[Any, ...]] = None


REENTRY_KEY = "re-entered"
REENTRY_CHOICE = re.compile(r"^re-entry (\d+) \(0 = none, (.*)\)$")
REENTRY_ARGUMENT = re.compile(r"^re-entry (\d+) into (\w+): ")


def reentries(counterexample: Dict[str, str]) -> Dict[str, str]:
    """For each external call the model re-enters at, the function it calls back into."""
    out: Dict[str, str] = {}
    for key, value in counterexample.items():
        match = REENTRY_CHOICE.match(key)
        if not match:
            continue
        names = dict(part.split(" = ", 1) for part in match.group(2).split(", ") if " = " in part)
        chosen = names.get(str(value).strip(), "")
        if chosen:
            out[match.group(1)] = chosen
    return out


def readable_reentries(counterexample: Dict[str, str]) -> Dict[str, str]:
    """
    A counterexample with each re-entry shown as the function it calls back into.

    The model assigns arguments to every function that could re-enter, but
    only those of the function it picked mean anything.
    """
    chosen = reentries(counterexample)
    out: Dict[str, str] = {}
    for key, value in counterexample.items():
        choice = REENTRY_CHOICE.match(key)
        if choice:
            if choice.group(1) in chosen:
                out[f"re-entry {choice.group(1)}"] = chosen[choice.group(1)]
            continue
        argument = REENTRY_ARGUMENT.match(key)
        if argument and chosen.get(argument.group(1)) != argument.group(2):
            continue
        out[key] = value
    return out


class Translator:
    """Turns an invariant written in the expression language into a formula."""

    def __init__(self, engine: Engine, scope: Scope) -> None:
        self.engine = engine
        self.scope = scope
        self.call_facts: List[Any] = []

    def formula(
        self,
        text: str,
        st: State,
        old: Optional[State] = None,
        entry: Optional[State] = None,
    ) -> Tuple[Any, List[Any]]:
        work = st.copy()
        mark = len(work.facts)
        bound: Dict[str, Any] = {}
        self.call_facts = []
        value = self._text(normalise(text), work, old, entry, bound)
        return to_bool(value), list(work.facts[mark:]) + self.call_facts

    def _never_stops(self, fn: Dict[str, Any], seen: Set[Any]) -> bool:
        """Whether a function and the internal functions it calls have no modifier, require, assert or revert."""
        if fn.get("id") in seen:
            return True
        if len(seen) > 16 or fn.get("modifiers"):
            return False
        seen.add(fn.get("id"))
        program = self.engine.program
        for n in walk(fn.get("body") or {}):
            kind = n.get("nodeType")
            if kind in ("RevertStatement", "Throw"):
                return False
            if kind != "FunctionCall":
                continue
            callee = n.get("expression") or {}
            if callee.get("nodeType") == "Identifier" and callee.get("name") in ("require", "assert", "revert"):
                if program.node(callee.get("referencedDeclaration")) is None:
                    return False
            decl = program.called(self.engine.contract, callee)
            if decl is not None:
                if not self._never_stops(decl, seen):
                    return False
        return True

    def view_call(self, name: str, args: Sequence[Any], st: State, old, entry, bound) -> Any:
        """
        The value of a view or pure function of the contract, as in totalSupply() or ownerOf(t).

        The function is run on a copy of the state the call is read in, and
        what the run learns about its result is kept as facts of the formula.
        Only functions that cannot stop with require, assert or revert are
        read, since the facts of a run that must pass a check would assume
        the check. Inside a quantifier the call is not supported, since those
        facts would fix the bound variable.
        """
        if bound:
            raise Unsupported(f"function {name}() inside a quantifier")
        found = [
            fn
            for fn in self.engine.program.functions(self.engine.contract)
            if fn.get("name") == name
            and fn.get("body") is not None
            and fn.get("stateMutability") in ("view", "pure")
            and not fn.get("_legacy")
            and len((fn.get("parameters") or {}).get("parameters") or []) == len(args)
            and len((fn.get("returnParameters") or {}).get("parameters") or []) == 1
        ]
        if len(found) != 1:
            raise Unsupported(f"function {name}() in an invariant")
        fn = self.engine.program.resolve_function(self.engine.contract, found[0])
        if not self._never_stops(fn, set()):
            raise Unsupported(f"function {name}() can revert")
        values = [self._node(a, st, old, entry, bound) for a in args]
        probe = st.copy()
        mark = len(probe.facts)
        caller = Frame(function=fn, contract=self.engine.contract)
        result = self.engine.content(probe, self.engine.invoke(probe, fn, values, caller))
        if not (z3.is_expr(result) and (z3.is_int(result) or z3.is_bool(result))):
            raise Unsupported(f"function {name}() does not return a single value")
        self.call_facts.extend(probe.facts[mark:])
        return result

    def _text(self, text: str, st: State, old, entry, bound) -> Any:
        match = QUANTIFIER.match(text)
        if match:
            kind, name, type_name, body = match.groups()
            var = self.engine.symbol(f"q_{name}", z3.IntSort())
            inner = dict(bound)
            inner[name] = var
            scratch = st.copy()
            mark = len(scratch.facts)
            formula = to_bool(self._text(_strip_parens(body), scratch, old, entry, inner))
            lemmas = list(scratch.facts[mark:])
            domain = var >= 0 if type_name.startswith("uint") else z3.BoolVal(True)
            if lemmas:
                st.assume(z3.ForAll([var], z3.Implies(domain, conj(lemmas))))
            if kind == "exists":
                return z3.Exists([var], z3.And(domain, formula))
            return z3.ForAll([var], z3.Implies(domain, formula))
        nested = NESTED_QUANTIFIER.match(text)
        if nested:
            premise = to_bool(self._text(_strip_parens(nested.group(1)), st, old, entry, bound))
            return z3.Implies(premise, to_bool(self._text(nested.group(2), st, old, entry, bound)))
        try:
            tree = parse_expression(text)
        except ParseError as exc:
            raise Unsupported(f"cannot parse {text!r}: {exc}") from exc
        return self._node(tree, st, old, entry, bound)

    def _library_constant(self, library: str, name: str) -> Optional[Dict[str, Any]]:
        """A constant with a value declared in the library of that name."""
        program = self.engine.program
        contract = program.contracts.get(library)
        if contract is None or contract.get("contractKind") != "library":
            return None
        for decl in contract.get("nodes") or []:
            if decl.get("name") == name and is_constant_decl(decl) and decl.get("value") is not None:
                return decl
        return None

    def _value(self, st: State, key: Tuple[Any, ...]) -> Any:
        if key[0] == "s":
            decl = self.engine.program.node(key[1])
            if decl is not None and is_constant_decl(decl) and decl.get("value") is not None:
                node = {"nodeType": "Identifier", "referencedDeclaration": key[1], "name": decl.get("name")}
                frame = Frame(function={}, contract=self.engine.contract)
                return self.engine.content(st, self.engine.eval(st, node, frame))
        if key not in st.vars:
            if key[0] == "s":
                return self.engine.read(st, Ref(key))
            raise Unsupported("variable is not in scope at this point")
        return self.engine.content(st, st.vars[key])

    def _node(self, node: Any, st: State, old, entry, bound) -> Any:
        if isinstance(node, Num):
            return z3.IntVal(node.value)
        if isinstance(node, Var):
            name = node.name
            if name in bound:
                return bound[name]
            if name == "true":
                return z3.BoolVal(True)
            if name == "false":
                return z3.BoolVal(False)
            if name == "this":
                return self.engine.this
            if name == "iterations" and self.scope.loop is not None:
                key = ("g", "iter", self.scope.loop)
                if key not in st.vars:
                    raise Unsupported("iterations is only defined inside the loop")
                return st.vars[key]
            if name == "result" and self.scope.result is not None:
                return self._value(st, self.scope.result)
            if name in self.scope.names:
                return self._value(st, self.scope.names[name])
            if name.endswith("_length") and name[: -len("_length")] in self.scope.names:
                base = self._value(st, self.scope.names[name[: -len("_length")]])
                if isinstance(base, Arr):
                    return base.length
            raise Unsupported(f"unknown name {name}")
        if isinstance(node, Member):
            if isinstance(node.base, Var) and node.base.name in ("msg", "block", "tx") and node.base.name not in self.scope.names:
                return self.engine.global_value(st, f"{node.base.name}.{node.field}")
            if node.field == "balance" and self._is_this(node.base):
                return st.vars.setdefault(("g", "balance"), self.engine.fresh_into(st, self.engine.type_from_string("uint256"), "balance_of_this"))
            if isinstance(node.base, Var) and node.base.name not in self.scope.names and node.base.name not in bound:
                constant = self._library_constant(node.base.name, node.field)
                if constant is not None:
                    return self._value(st, ("s", constant["id"]))
            base = self._node(node.base, st, old, entry, bound)
            if node.field == "length":
                if not isinstance(base, Arr):
                    raise Unsupported("length of a value that is not an array")
                return base.length
            if isinstance(base, Struct):
                return base.get(node.field)
            raise Unsupported(f"member {node.field}")
        if isinstance(node, Index):
            base = self._node(node.base, st, old, entry, bound)
            key = to_int(self._node(node.key, st, old, entry, bound))
            if not isinstance(base, (Arr, Map)):
                raise Unsupported("index into a value that is not an array or mapping")
            value = element(base, key)
            self.engine.element_facts(st, base, value, base.type.value if base.type.value and base.type.value.is_scalar else None, key)
            return value
        if isinstance(node, Call):
            name = node.name
            if name == "old":
                if old is None:
                    raise Unsupported("old() has no previous state here")
                return self._node(node.args[0], old, None, entry, bound)
            if name == "entry":
                if entry is None:
                    raise Unsupported("entry() has no entry state here")
                return self._node(node.args[0], entry, None, None, bound)
            if name == "sum":
                container = self._node(node.args[0], st, old, entry, bound)
                if not isinstance(container, (Arr, Map)) or container.total is None:
                    raise Unsupported("sum() of a value with no tracked total")
                return container.total
            if name in ("address", "payable", "uint256", "uint", "int256", "int"):
                return self._node(node.args[0], st, old, entry, bound)
            if re.fullmatch(r"u?int\d+", name) and len(node.args) == 1:
                target = scalar_type(name)
                if target is None:
                    raise Unsupported(f"conversion to {name}")
                return self.engine.wrap(to_int(self._node(node.args[0], st, old, entry, bound)), target)
            if name == "succeeded" and len(node.args) == 1:
                offset = z3.simplify(to_int(self._node(node.args[0], st, old, entry, bound)))
                if not z3.is_int_value(offset):
                    raise Unsupported("succeeded() needs the position of a call")
                return st.vars.get(("ok", offset.as_long()), z3.BoolVal(True))
            if name == "destroyed" and not node.args:
                return st.vars.get(DESTROYED, z3.BoolVal(False))
            if name == "ite" and len(node.args) == 3:
                condition = to_bool(self._node(node.args[0], st, old, entry, bound))
                a = self._node(node.args[1], st, old, entry, bound)
                b = self._node(node.args[2], st, old, entry, bound)
                if not (z3.is_expr(a) and z3.is_bool(a) and z3.is_expr(b) and z3.is_bool(b)):
                    a, b = to_int(a), to_int(b)
                return z3.If(condition, a, b)
            if name in ("max", "min") and len(node.args) == 2:
                a = to_int(self._node(node.args[0], st, old, entry, bound))
                b = to_int(self._node(node.args[1], st, old, entry, bound))
                return z3.If(a >= b, a, b) if name == "max" else z3.If(a <= b, a, b)
            return self.view_call(name, node.args, st, old, entry, bound)
        if isinstance(node, Not):
            return z3.Not(to_bool(self._node(node.operand, st, old, entry, bound)))
        if isinstance(node, Binary):
            op = node.op
            left = self._node(node.left, st, old, entry, bound)
            right = self._node(node.right, st, old, entry, bound)
            if op == "&&":
                return z3.And(to_bool(left), to_bool(right))
            if op == "||":
                return z3.Or(to_bool(left), to_bool(right))
            if op == "=>":
                return z3.Implies(to_bool(left), to_bool(right))
            if op in ("==", "!="):
                if z3.is_expr(left) and z3.is_bool(left) and z3.is_expr(right) and z3.is_bool(right):
                    return left == right if op == "==" else left != right
                left, right = to_int(left), to_int(right)
                return left == right if op == "==" else left != right
            left, right = to_int(left), to_int(right)
            table = {
                "<": lambda: left < right,
                "<=": lambda: left <= right,
                ">": lambda: left > right,
                ">=": lambda: left >= right,
                "+": lambda: left + right,
                "-": lambda: left - right,
                "*": lambda: left * right,
                "/": lambda: left / right,
                "%": lambda: left % right,
            }
            if op not in table:
                raise Unsupported(f"operator {op}")
            return table[op]()
        raise Unsupported(f"expression {type(node).__name__}")

    def _is_this(self, node: Any) -> bool:
        if isinstance(node, Var) and node.name == "this":
            return True
        return isinstance(node, Call) and node.name in ("address", "payable") and len(node.args) == 1 and self._is_this(node.args[0])


@dataclass(eq=False)
class Candidate:
    text: str
    scope: str
    two_state: bool = False
    aux: bool = False
    build: Optional[Callable[..., Tuple[Any, List[Any]]]] = None
    verdict: Optional[Verdict] = None
    origin: str = ""


@dataclass
class LoopSite:
    loop_id: str
    node: Dict[str, Any]
    function: Dict[str, Any]


def type_string_of(node: Dict[str, Any]) -> str:
    return str((node.get("typeDescriptions") or {}).get("typeString") or "")


def distinct(engine: Engine, keys: Arr) -> Any:
    """Every pair of positions below the length holds a different value."""
    j = engine.symbol("dj", z3.IntSort())
    k = engine.symbol("dk", z3.IntSort())
    inside = z3.And(j >= 0, k >= 0, j < keys.length, k < keys.length, j != k)
    return z3.ForAll([j, k], z3.Implies(inside, z3.Select(keys.elem, j) != z3.Select(keys.elem, k)))


def _model_values(model: Any, symbols: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, symbol in symbols.items():
        if not z3.is_expr(symbol) or not (z3.is_int(symbol) or z3.is_bool(symbol)):
            continue
        try:
            value = model.eval(symbol, model_completion=True)
        except Exception:
            continue
        out[name] = str(value)
    return out


class SourceVerifier:
    """
    The Static Code Auditor over the real function bodies.

    Loop invariants are proved inductive with a Houdini fixpoint: a candidate
    survives only if it holds on every path into the loop and is preserved by
    one pass through the body under the other survivors. Contract invariants
    must be established by the constructor and preserved by every public
    function, including at points where an external call can re-enter.
    """

    def __init__(
        self,
        program: Program,
        contract: str,
        checked: bool = True,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        inline_limit: int = 6,
        arithmetic: str = "bv",
        slicing: bool = True,
    ) -> None:
        self.program = program
        self.contract = program.contract(contract)
        self.name = contract
        self.checked = checked
        self.timeout_ms = timeout_ms
        self.inline_limit = inline_limit
        self.arithmetic = arithmetic
        self.slicing = slicing
        self.loop_invariants: Dict[int, List[str]] = {}
        self.contract_invariants: List[str] = []
        self.out_of_scope: List[Tuple[str, str, List[str]]] = []
        self._quantified_cache: Dict[int, Tuple[Any, bool]] = {}
        self._library_names: Optional[Dict[str, Tuple[Any, ...]]] = None
        self._sizes: Dict[Any, int] = {}
        self._symbol_cache: Dict[int, Tuple[Any, frozenset]] = {}
        self._consistent: Dict[Tuple[int, ...], Any] = {}
        self.source: Optional[bytes] = None
        self._writable: Any = False
        self._frames: Dict[Any, Tuple[frozenset, bool, bool]] = {}

    def engine_without_roots(self) -> Engine:
        return Engine(
            self.program,
            self.contract,
            checked=self.checked,
            inline_limit=self.inline_limit,
            arithmetic=self.arithmetic,
        )

    def engine(self) -> Engine:
        engine = self.engine_without_roots()
        engine.writable_roots = self.writable_roots()
        return engine

    def writable_roots(self) -> Optional[frozenset]:
        """
        State variables that some public function other than a constructor can write.

        Code reached through an external call changes storage only by calling
        back into these functions, so other state keeps its value across the
        call. Calls those functions make to other contracts add nothing to the
        set; a delegatecall, assembly or an unresolved location makes it None,
        and then all of storage is reset.
        """
        if self._writable is False:
            probe = self.engine_without_roots()
            probe.own_writes_only = True
            roots: Set[int] = set()
            everywhere = False
            for fn in self.entry_points():
                if fn.get("kind") == "constructor" or fn.get("isConstructor"):
                    continue
                state, everything_here, _ = probe.writes_of_entry(fn)
                everything = everything_here
                roots |= state
                everywhere = everywhere or everything
            self._writable = None if everywhere else frozenset(roots)
        return self._writable

    def prove(self, engine: Engine, premises: Iterable[Any], goal: Any) -> Tuple[str, Optional[Any]]:
        """
        Check one verification condition.

        The premises arrive in two parts. Contextual constraint expansion has
        already produced the guard definitions, modifiers, require and assert
        conditions and the effects of called functions; symbolic execution has
        turned every control-flow path to the invariant site into one passive
        program, in which each assignment is a fresh symbol and each branch a
        guarded fact. Before solving, the slicing pass keeps only the premises
        that matter to the goal, and path composition then computes the
        weakest precondition of the goal over what is left. The condition is
        proved when that weakest precondition is valid.

        Quantified premises, such as an assumed uniqueness invariant, and the
        definitions linking bit-vector results to integers can stop the solver
        from finishing, so it runs until the time limit and answers unknown.
        When that happens the query is tried once more without them; the
        integer reading of each bit-vector result stays. Dropping premises can
        only make a proof harder, so an unsat answer there is still a proof of
        the original query; a model found there is not used, because it may
        break a dropped premise.

        Facts that hold of every storage layout, such as an entry of a
        mapping of unsigned values lying between 0 and the mapping's total,
        are premises of every query. They are kept apart from the path, so a
        check that asks whether a path can complete does not read them as
        conditions the path imposes.

        A model of the sliced query is only used when the premises the slice
        left out can also hold. When the solver cannot decide that, the check
        is repeated without the bit-vector definitions of + - * and unsigned
        / %. For these the integer reading stated next to each definition
        fixes the result exactly, so leaving the definitions out does not
        change whether the rest can hold.
        """
        premises = list(premises)
        if self._assumed(premises, goal):
            return VERDICT_VERIFIED, None
        everything = list(engine.defs) + list(engine.layout_facts.values()) + premises
        kept, dropped = self.slice(everything, goal) if self.slicing else (everything, [])
        result, model = self._check(weakest_precondition(kept, goal))
        if result == z3.unknown:
            ground = [
                item for item in kept
                if not self._quantified(item) and item.get_id() not in engine.bitvector_definitions
            ]
            if len(ground) < len(kept) and self._check(weakest_precondition(ground, goal), want_model=False)[0] == z3.unsat:
                result = z3.unsat
        if result == z3.sat and dropped:
            consistent = self._satisfiable(dropped)
            if consistent == z3.unknown:
                plain = [item for item in dropped if item.get_id() not in engine.restated_definitions]
                if len(plain) < len(dropped):
                    consistent = self._satisfiable(plain)
            if consistent == z3.unsat:
                result = z3.unsat
            elif consistent != z3.sat:
                result = z3.unknown
        if result == z3.unsat:
            return VERDICT_VERIFIED, None
        if result == z3.sat:
            return VERDICT_REFUTED, model
        return VERDICT_UNKNOWN, None

    def counterexample(self, engine: Engine, model: Any, symbols: Dict[str, Any]) -> Dict[str, str]:
        """
        A counterexample as concrete EVM state.

        It gives the calldata arguments and storage values the model chose,
        and the path predicates: each branch, require or loop condition met on
        the way whose value the model decides, read as true or false. These
        tell the developer, and the next fuzzing round, which path breaks the
        invariant.
        """
        values = _model_values(model, symbols)
        chosen = reentries(values)
        values = readable_reentries(values)
        predicates: List[str] = []
        for cond, src in engine.branches:
            try:
                value = model.eval(cond, model_completion=False)
            except Exception:
                continue
            if not (z3.is_true(value) or z3.is_false(value)):
                continue
            text = f"{self.source_text(src)} is {'true' if z3.is_true(value) else 'false'}"
            if text not in predicates:
                predicates.append(text)
        if predicates:
            values[PATH_PREDICATES] = " ; ".join(predicates[:MAX_PATH_PREDICATES])
        if chosen:
            values[REENTRY_KEY] = ", ".join(chosen[k] for k in sorted(chosen, key=int))
        return values

    def source_text(self, src: str) -> str:
        parts = (src or "").split(":")
        if self.source is None or len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return f"condition at {src or '?'}"
        start, length = int(parts[0]), int(parts[1])
        text = " ".join(self.source[start:start + length].decode("utf-8", "replace").split())
        line = self.source[:start].count(b"\n") + 1
        return f"line {line}: {text}"

    @staticmethod
    def _assumed(premises: Sequence[Any], goal: Any) -> bool:
        """
        Whether the goal is one of the premises, or a conjunction of premises.

        Formulas are shared terms, so an invariant over state that nothing has
        written since it was assumed is the same term as the assumption. The
        solver would prove it too, but only after taking in every premise the
        slice keeps, which on a long path through inlined arithmetic can need
        more memory than the process has.
        """
        if z3.is_true(goal) or z3.is_false(goal):
            return False
        known = {item.get_id() for item in premises}
        parts = goal.children() if z3.is_and(goal) else [goal]
        return all(part.get_id() in known for part in parts)

    def _check(self, condition: Any, want_model: bool = True, limit_ms: Optional[int] = None) -> Tuple[Any, Optional[Any]]:
        """
        Decide whether the negated condition is satisfiable.

        Under a memory limit the query runs in a forked copy of the process,
        so a query that outgrows the memory left is answered unknown without
        harming the solver here. A satisfiable query whose model is wanted is
        then solved once more in this process, where it is known to fit.
        """
        limit = min(self.timeout_ms, limit_ms) if limit_ms else self.timeout_ms
        if over_memory():
            SOLVER_STATS["skipped"] += 1
            return z3.unknown, None
        if SOLVER_DEADLINE["at"] is not None:
            left_ms = int((SOLVER_DEADLINE["at"] - time.time()) * 1000)
            if left_ms < 50:
                SOLVER_STATS["skipped"] += 1
                return z3.unknown, None
            limit = min(limit, left_ms)
        started = time.perf_counter()
        memout = False
        solver = None
        try:
            solver = z3.Solver()
            solver.set("timeout", limit)
            solver.add(z3.Not(condition))
            if MEMORY["limit_mb"] is not None and hasattr(os, "fork"):
                room = max(64.0, MEMORY["limit_mb"] - resident_mb())
                answer = solve_apart(solver, limit, room)
                memout = answer == "memout"
                result = {"sat": z3.sat, "unsat": z3.unsat}.get(answer, z3.unknown)
                if result == z3.sat and want_model:
                    result = solver.check()
            else:
                result = solver.check()
        except z3.Z3Exception:
            result = z3.unknown
        spent = time.perf_counter() - started
        model = solver.model() if result == z3.sat and want_model else None
        SOLVER_STATS["queries"] += 1
        SOLVER_STATS["seconds"] += spent
        SOLVER_STATS["unknown"] += result == z3.unknown
        SOLVER_STATS["memout"] += memout
        if result != z3.unknown:
            SOLVER_STATS["decided_over_1s"] += spent > 1
            SOLVER_STATS["decided_over_2s"] += spent > 2
        return result, model

    def _never_holds(self, engine: Any, translator: Any, text: str, kind: str, initial: Any, end: Any) -> bool:
        """
        Whether the condition of an implication is false on every path that returns.

        Such an implication is verified only because nothing satisfies its
        condition, so it says nothing about the function. A condition the
        solver cannot settle counts as one that can hold.
        """
        condition = implication_condition(text)
        if condition is None:
            return False
        try:
            if kind == "pre":
                formula, facts = translator.formula(condition, initial)
            else:
                formula, facts = translator.formula(condition, end, initial)
        except Unsupported:
            return False
        premises = list(engine.defs) + list(engine.layout_facts.values()) + list(end.facts) + list(facts) + [formula]
        result, _ = self._check(z3.Not(z3.And(premises)), want_model=False)
        return result == z3.unsat

    def _no_run_returns(self, engine: Any, end: Any) -> bool:
        """
        Whether no path of the function both returns normally and is possible.

        Every condition then holds of such a run only because there is none,
        so it is not reported as verified. The answer is kept for each end
        state, so it is asked once for all the conditions checked on it, with
        a shorter time limit. A question the solver cannot settle counts as a
        path that is possible.
        """
        cache = self.__dict__.setdefault("_returns_cache", {})
        key = id(end)
        if key not in cache:
            premises = list(engine.defs) + list(engine.layout_facts.values()) + list(end.facts)
            result, _ = self._check(z3.Not(z3.And(premises)), want_model=False, limit_ms=NO_RUN_LIMIT_MS)
            cache[key] = (end, result == z3.unsat)
        return cache[key][1]

    def _satisfiable(self, premises: List[Any]) -> Any:
        """
        Whether the premises the slice dropped can hold together.

        They share no symbol with the kept ones, so a model of the sliced query
        extends to the full query exactly when the dropped premises are
        satisfiable on their own. The same dropped set recurs across the
        candidates checked at one site, so the answer is cached.
        """
        key = tuple(sorted(item.get_id() for item in premises))
        cached = self._consistent.get(key)
        if cached is not None:
            return cached[1]
        result, _ = self._check(z3.Not(z3.And(premises)), want_model=False)
        self._consistent[key] = (premises, result)
        return result

    def symbols(self, expr: Any) -> frozenset:
        key = expr.get_id()
        cached = self._symbol_cache.get(key)
        if cached is not None:
            return cached[1]
        found = set()
        stack = [expr]
        visited = set()
        while stack:
            node = stack.pop()
            ident = node.get_id()
            if ident in visited:
                continue
            visited.add(ident)
            if z3.is_quantifier(node):
                stack.append(node.body())
                continue
            if z3.is_app(node):
                decl = node.decl()
                if decl.kind() == z3.Z3_OP_UNINTERPRETED:
                    found.add(decl.name())
                stack.extend(node.children())
        symbols = frozenset(found)
        self._symbol_cache[key] = (expr, symbols)
        return symbols

    def slice(self, premises: List[Any], goal: Any) -> Tuple[List[Any], List[Any]]:
        """
        The constraint slicing pass.

        A premise is needed when it constrains something the goal depends on:
        a storage variable or its ghost total, a control predicate that guards
        a merged path, or an arithmetic subterm whose range or bit-vector
        reading feeds a needed value. Dependence is followed through the
        premises until nothing new is reached, so a fact about a value that
        only flows into the goal through another fact is still kept. Everything
        else describes storage, guards and arithmetic the goal never reads.
        """
        relevant = set(self.symbols(goal))
        pending = [(item, self.symbols(item)) for item in premises]
        kept_ids = set()
        changed = True
        while changed:
            changed = False
            rest = []
            for item, symbols in pending:
                if symbols & relevant:
                    kept_ids.add(item.get_id())
                    relevant |= symbols
                    changed = True
                else:
                    rest.append((item, symbols))
            pending = rest
        kept = [item for item in premises if item.get_id() in kept_ids]
        dropped = [item for item, _ in pending if not z3.is_true(item)]
        return kept, dropped

    def _quantified(self, expr: Any) -> bool:
        key = expr.get_id()
        cached = self._quantified_cache.get(key)
        if cached is not None:
            return cached[1]
        stack = [expr]
        visited = set()
        found = False
        while stack and not found:
            node = stack.pop()
            if node.get_id() in visited:
                continue
            visited.add(node.get_id())
            if z3.is_quantifier(node):
                found = True
            elif z3.is_app(node):
                stack.extend(node.children())
        self._quantified_cache[key] = (expr, found)
        return found

    def state_scope(self) -> Dict[str, Tuple[Any, ...]]:
        names: Dict[str, Tuple[Any, ...]] = {}
        for decl in self.program.state_variables(self.contract):
            if decl.get("name"):
                names[str(decl["name"])] = ("s", decl["id"])
        names.update({name: key for name, key in self._library_constants().items() if name not in names})
        return names

    def _library_constants(self) -> Dict[str, Tuple[Any, ...]]:
        """Constants of the libraries the contract calls, by name, leaving out names two libraries share."""
        if self._library_names is None:
            found: Dict[str, List[Tuple[Any, ...]]] = {}
            used = set()
            for fn in self.program.functions(self.contract):
                for n in walk(fn.get("body") or {}):
                    decl = self.program.node(n.get("referencedDeclaration"))
                    owner = self.program.owner(decl["id"]) if decl is not None and decl.get("nodeType") == "FunctionDefinition" else None
                    if owner is not None and owner.get("contractKind") == "library":
                        used.add(owner["id"])
            for library_id in used:
                for decl in self.program.node(library_id).get("nodes") or []:
                    if is_constant_decl(decl) and decl.get("value") is not None and decl.get("name"):
                        found.setdefault(str(decl["name"]), []).append(("s", decl["id"]))
            self._library_names = {name: keys[0] for name, keys in found.items() if len(keys) == 1}
        return self._library_names

    def function_scope(self, fn: Dict[str, Any]) -> Scope:
        names = self.state_scope()
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        for decl in ((fn.get("parameters") or {}).get("parameters") or []) + returns:
            if decl.get("name"):
                names[str(decl["name"])] = ("l", decl["id"])
        result = ("l", returns[0]["id"]) if len(returns) == 1 else None
        return Scope(names, result=result)

    def loop_scope(self, site: LoopSite) -> Scope:
        scope = self.function_scope(site.function)
        scope.loop = site.node["id"]
        target = site.node["id"]

        def add(decls: Iterable[Optional[Dict[str, Any]]]) -> None:
            for decl in decls:
                if decl and decl.get("name"):
                    scope.names[str(decl["name"])] = ("l", decl["id"])

        def contains(node: Any) -> bool:
            return isinstance(node, dict) and isinstance(node.get("id"), int) and target in self.program.descendants(node)

        def descend(node: Dict[str, Any]) -> None:
            if node.get("id") == target:
                init = node.get("initializationExpression") or {}
                if init.get("nodeType") == "VariableDeclarationStatement":
                    add(init.get("declarations") or [])
                return
            kind = node.get("nodeType")
            if kind in ("Block", "UncheckedBlock"):
                for statement in node.get("statements") or []:
                    if contains(statement):
                        descend(statement)
                        return
                    if statement.get("nodeType") == "VariableDeclarationStatement":
                        add(statement.get("declarations") or [])
                return
            if kind == "ForStatement":
                init = node.get("initializationExpression") or {}
                if init.get("nodeType") == "VariableDeclarationStatement":
                    add(init.get("declarations") or [])
            for value in node.values():
                if contains(value):
                    descend(value)
                    return

        body = site.function.get("body")
        if body is not None:
            descend(body)
        return scope

    def sites(self, ir: Optional[Dict[str, Any]] = None) -> List[LoopSite]:
        known: Dict[int, str] = {}
        if ir:
            contract = ir.get("contract") or ir
            for fn in contract.get("functions") or []:
                for loop in fn.get("loops") or []:
                    if isinstance(loop.get("node_id"), int) and loop.get("loop_id"):
                        known[loop["node_id"]] = loop["loop_id"]
        out: List[LoopSite] = []
        for fn in self.program.functions(self.contract) + [c for c in [self.program.constructor(self.contract)] if c]:
            if fn.get("body") is None:
                continue
            loops = [n for n in self._preorder(fn["body"]) if n.get("nodeType") in LOOP_KINDS]
            label = fn.get("name") or fn.get("kind") or "fn"
            for index, node in enumerate(loops):
                loop_id = known.get(node["id"]) or f"{self.name}.{label}#loop{index}"
                out.append(LoopSite(loop_id, node, fn))
        return out

    def _preorder(self, node: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []

        def visit(item: Any) -> None:
            if isinstance(item, dict):
                if "nodeType" in item:
                    out.append(item)
                for key, value in item.items():
                    if key in ("typeDescriptions", "typeName"):
                        continue
                    visit(value)
            elif isinstance(item, list):
                for value in item:
                    visit(value)

        visit(node)
        return out

    def _start(
        self,
        engine: Engine,
        fn: Optional[Dict[str, Any]],
        assume: Sequence[str] = (),
        prepare: Optional[Callable[[State], None]] = None,
    ) -> State:
        """
        A state at the start of a transaction into fn.

        Assumed invariants describe the state between transactions, so they
        are stated before the call context is bound; for a payable function
        that is before msg.value joins the balance.
        """
        st = State()
        engine.fresh_storage(st)
        for decl in self.program.state_variables(self.contract):
            value = st.vars.get(("s", decl["id"]))
            if value is None:
                continue
            name = str(decl.get("name"))
            if z3.is_expr(value):
                engine.entry_symbols[name] = value
            elif isinstance(value, Arr) and value.type.length is None:
                engine.entry_symbols[f"{name}_length"] = value.length
        if assume:
            translator = Translator(engine, Scope(self.state_scope()))
            for text in assume:
                try:
                    formula, facts = translator.formula(text, st)
                except Unsupported:
                    continue
                for fact in facts:
                    st.assume(fact)
                st.assume(formula)
        if prepare is not None:
            prepare(st)
        if fn is not None:
            engine.enter(st, fn)
        return st

    def _build(self, translator: Translator, text: str) -> Callable[..., Tuple[Any, List[Any]]]:
        def build(st: State, old: Optional[State] = None, entry: Optional[State] = None) -> Tuple[Any, List[Any]]:
            return translator.formula(text, st, old, entry)

        return build

    def verify_loops(
        self,
        relations: Dict[str, Sequence[Any]],
        ir: Optional[Dict[str, Any]] = None,
        assume: Sequence[str] = (),
    ) -> List[Verdict]:
        verdicts: List[Verdict] = []
        for site in self.sites(ir):
            fn_name = str(site.function.get("name") or "")
            texts: List[Tuple[str, str, str]] = []
            seen = set()
            visible = set(self.loop_scope(site).names)
            for relation in relations.get(fn_name) or []:
                scope = _field(relation, "scope")
                owner = _field(relation, "loop_id")
                if owner and owner != site.loop_id:
                    continue
                expr = _field(relation, "expr")
                outside = _names_outside(expr, visible)
                if outside:
                    self.out_of_scope.append((site.loop_id, expr, sorted(outside)))
                    continue
                key = (scope, re.sub(r"\s+", "", normalise(expr)))
                if scope in ("loop", "post") and expr and key not in seen:
                    seen.add(key)
                    texts.append((expr, scope, _field(relation, "origin")))
            if not texts:
                continue
            verdicts.extend(self.verify_loop(site, texts, assume if self.is_entry_point(site.function) else ()))
        return verdicts

    def function_size(self, fn: Dict[str, Any]) -> int:
        """
        The number of AST nodes a call may run: the body, its modifiers and the
        internal, super and library functions it reaches, each counted once.
        Used to check cheap functions first, so that a time budget that runs
        out leaves the costly ones open rather than the simple ones.
        """
        key = fn.get("id")
        if key in self._sizes:
            return self._sizes[key]
        seen: Set[Any] = set()
        stack = [fn]
        total = 0
        while stack and total < SIZE_LIMIT:
            current = stack.pop()
            if current.get("id") in seen:
                continue
            seen.add(current.get("id"))
            parts = [current.get("body") or {}]
            for invocation in current.get("modifiers") or []:
                decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
                if decl is not None and decl.get("nodeType") == "ModifierDefinition":
                    parts.append(self.program.resolve_modifier(self.contract, decl).get("body") or {})
            for part in parts:
                for n in walk(part):
                    total += 1
                    if n.get("nodeType") != "FunctionCall":
                        continue
                    callee = n.get("expression") or {}
                    decl = self.program.called(self.contract, callee)
                    if decl is None:
                        continue
                    owner = self.program.owner(decl["id"]) or {}
                    if callee.get("nodeType") == "Identifier":
                        stack.append(self.program.resolve_function(self.contract, decl))
                    elif owner.get("contractKind") == "library" or self._calls_super(callee):
                        stack.append(decl)
        self._sizes[key] = total
        return total

    @staticmethod
    def _calls_super(callee: Dict[str, Any]) -> bool:
        base = callee.get("expression") or {}
        return callee.get("nodeType") == "MemberAccess" and base.get("nodeType") == "Identifier" and base.get("name") == "super"

    def size_of(self, name: str) -> int:
        """function_size of the first function with this name, or 0 if there is none."""
        for fn in self.program.functions(self.contract):
            if fn.get("name") == name:
                return self.function_size(fn)
        return 0

    def is_entry_point(self, fn: Dict[str, Any]) -> bool:
        return fn.get("visibility") in ("public", "external") or fn.get("kind") in ("receive", "fallback")

    def verify_loop(self, site: LoopSite, texts: Sequence[Tuple[str, ...]], assume: Sequence[str] = ()) -> List[Verdict]:
        engine = self.engine()
        scope = self.loop_scope(site)
        translator = Translator(engine, scope)
        arrivals: List[Tuple[State, Frame]] = []
        engine.loop_hooks[site.node["id"]] = lambda st, fr: arrivals.append((st, fr))

        def fail_all(detail: str) -> List[Verdict]:
            return [
                Verdict(loop_id=site.loop_id, invariant=item[0], status=VERDICT_UNKNOWN, detail=detail,
                        scope=item[1], origin=item[2] if len(item) > 2 else "")
                for item in texts
            ]

        try:
            start = self._start(engine, site.function, assume)
            engine.run_entry(start, site.function)
        except Unsupported as exc:
            return fail_all(f"function could not be executed symbolically: {exc}")
        if not arrivals:
            return fail_all("no execution reaches this loop")

        entry: Optional[State] = None
        frame = arrivals[-1][1]
        for st, _ in arrivals:
            entry = engine.merge(entry, st)
        if entry is None:
            return fail_all("no execution reaches this loop")

        try:
            head = engine.havoc_loop(entry, site.node, frame)
            entry.vars[("g", "iter", site.node["id"])] = z3.IntVal(1)
            back, leaving, broke, _ = engine.iteration_body(head, site.node, frame)
        except Unsupported as exc:
            return fail_all(f"loop body could not be executed symbolically: {exc}")
        leaving = engine.merge(leaving, broke)

        candidates: List[Candidate] = []
        for item in texts:
            text, kind = item[0], item[1]
            candidates.append(
                Candidate(
                    text=text,
                    scope=kind,
                    two_state=mentions_old(text),
                    build=self._build(translator, text),
                    origin=item[2] if len(item) > 2 else "",
                )
            )
        candidates.extend(self._auxiliary(engine, site, entry, head))

        return self._houdini(engine, site, candidates, entry, head, back, leaving)

    def _houdini(
        self,
        engine: Engine,
        site: LoopSite,
        candidates: List[Candidate],
        entry: State,
        head: State,
        back: Optional[State],
        leaving: Optional[State],
    ) -> List[Verdict]:
        assumptions = sorted(engine.assumptions)
        symbols = dict(engine.entry_symbols)

        def finish(c: Candidate, status: str, detail: str, model: Any = None, kind: str = "") -> None:
            counterexample: Dict[str, str] = {}
            if model is not None:
                counterexample = self.counterexample(engine, model, symbols)
                if kind:
                    counterexample["failing_condition"] = kind
            c.verdict = Verdict(
                loop_id=site.loop_id,
                invariant=c.text,
                status=status,
                detail=detail,
                counterexample=counterexample,
                assumptions=assumptions,
                scope=c.scope,
                origin=c.origin,
            )

        at_head: Dict[int, Tuple[Any, List[Any]]] = {}
        at_entry: Dict[int, Tuple[Any, List[Any]]] = {}
        for c in candidates:
            if c.scope != "post" and not c.two_state:
                try:
                    at_entry[id(c)] = c.build(entry, None, entry)
                except Unsupported:
                    continue
        all_established = bool(at_entry) and self.prove(
            engine,
            list(entry.facts) + [f for _, facts in at_entry.values() for f in facts],
            z3.And([formula for formula, _ in at_entry.values()]),
        )[0] == VERDICT_VERIFIED
        invariants: List[Candidate] = []
        for c in candidates:
            if c.scope == "post":
                continue
            try:
                at_head[id(c)] = c.build(head, None, entry) if not c.two_state else (z3.BoolVal(True), [])
                if not c.two_state and not (all_established and id(c) in at_entry):
                    formula, facts = at_entry[id(c)] if id(c) in at_entry else c.build(entry, None, entry)
                    status, model = self.prove(engine, list(entry.facts) + facts, formula)
                    if status != VERDICT_VERIFIED:
                        finish(c, status if status == VERDICT_REFUTED else VERDICT_UNKNOWN,
                               "failed establishment" if status == VERDICT_REFUTED else "solver could not settle establishment",
                               model, "establishment")
                        continue
                invariants.append(c)
            except Unsupported as exc:
                finish(c, VERDICT_UNSUPPORTED, str(exc))

        one_state = [c for c in invariants if not c.two_state]
        two_state = [c for c in invariants if c.two_state]
        active = list(one_state)

        def premises(group: List[Candidate]) -> List[Any]:
            out: List[Any] = []
            for c in group:
                formula, facts = at_head[id(c)]
                out.extend(facts)
                out.append(formula)
            return out

        def built_at(group: List[Candidate], st: State, old: Optional[State]) -> Tuple[Dict[int, Any], List[Any], List[Candidate]]:
            formulas: Dict[int, Any] = {}
            lemmas: List[Any] = []
            broken: List[Candidate] = []
            for c in group:
                try:
                    formula, facts = c.build(st, old, entry)
                except Unsupported as exc:
                    failures[id(c)] = (VERDICT_UNSUPPORTED, str(exc))
                    broken.append(c)
                    continue
                formulas[id(c)] = formula
                lemmas.extend(facts)
            return formulas, lemmas, broken

        failures: Dict[int, Tuple[str, Any]] = {}
        while back is not None:
            formulas, lemmas, dropped = built_at(active, back, head)
            base = list(back.facts) + premises(active) + lemmas
            pending = [c for c in active if c not in dropped]
            status, model = self.prove(engine, base, z3.And([formulas[id(c)] for c in pending])) if pending else (VERDICT_VERIFIED, None)
            failing: List[Candidate] = []
            if status == VERDICT_REFUTED:
                values = {id(c): model.eval(formulas[id(c)], model_completion=True) for c in pending}
                failing = [c for c in pending if z3.is_false(values[id(c)])]
                unsettled = [c for c in pending if not z3.is_true(values[id(c)])]
                if not failing and len(unsettled) == 1:
                    failing = unsettled
                for c in failing:
                    failures[id(c)] = (VERDICT_REFUTED, model)
                dropped.extend(failing)
            if status == VERDICT_UNKNOWN or (status == VERDICT_REFUTED and not failing):
                for c in pending:
                    status, model = self.prove(engine, base, formulas[id(c)])
                    if status != VERDICT_VERIFIED:
                        failures[id(c)] = (status, model)
                        dropped.append(c)
            if not dropped:
                break
            active = [c for c in active if c not in dropped]

        for c in one_state:
            if c in active:
                finish(c, VERDICT_VERIFIED, "holds on entry and is preserved by every iteration")
            else:
                status, model = failures[id(c)]
                if status == VERDICT_UNSUPPORTED:
                    finish(c, status, str(model))
                elif status == VERDICT_REFUTED:
                    finish(c, status, "failed preservation", model, "preservation")
                else:
                    finish(c, VERDICT_UNKNOWN, "solver could not settle preservation")

        base_premises = premises(active)
        back_lemmas = built_at(active, back, head)[1] if back is not None else []
        for c in two_state:
            if back is None:
                finish(c, VERDICT_VERIFIED, "the loop body never completes an iteration")
                continue
            try:
                formula, facts = c.build(back, head, entry)
            except Unsupported as exc:
                finish(c, VERDICT_UNSUPPORTED, str(exc))
                continue
            status, model = self.prove(engine, list(back.facts) + base_premises + back_lemmas + facts, formula)
            if status == VERDICT_VERIFIED:
                finish(c, status, "every iteration satisfies this step relation")
            elif status == VERDICT_REFUTED:
                finish(c, status, "failed preservation", model, "preservation")
            else:
                finish(c, VERDICT_UNKNOWN, "solver could not settle preservation")

        exit_lemmas = built_at(active, leaving, None)[1] if leaving is not None else []
        for c in candidates:
            if c.scope != "post":
                continue
            if leaving is None:
                finish(c, VERDICT_VERIFIED, "the loop is never left normally")
                continue
            try:
                formula, facts = c.build(leaving, None, entry)
            except Unsupported as exc:
                finish(c, VERDICT_UNSUPPORTED, str(exc))
                continue
            status, model = self.prove(engine, list(leaving.facts) + base_premises + exit_lemmas + facts, formula)
            if status == VERDICT_VERIFIED:
                finish(c, status, "follows from the loop invariants when the loop exits")
            elif status == VERDICT_REFUTED:
                finish(c, status, "not implied by the loop invariants at exit", model, "exit")
            else:
                finish(c, VERDICT_UNKNOWN, "solver could not settle the exit condition")

        verified_texts = [c.text for c in active if not c.aux]
        if verified_texts:
            self.loop_invariants.setdefault(site.node["id"], [])
            for text in verified_texts:
                if text not in self.loop_invariants[site.node["id"]]:
                    self.loop_invariants[site.node["id"]].append(text)
        return [c.verdict for c in candidates if not c.aux and c.verdict is not None]

    def _counted_index(self, site: LoopSite) -> Optional[Tuple[int, Dict[str, Any]]]:
        node = site.node
        if node.get("nodeType") != "ForStatement":
            return None
        init = node.get("initializationExpression") or {}
        if init.get("nodeType") != "VariableDeclarationStatement" or len(init.get("declarations") or []) != 1:
            return None
        decl = init["declarations"][0]
        if decl is None:
            return None
        index = decl["id"]
        update = (node.get("loopExpression") or {}).get("expression") or {}
        steps = False
        if update.get("nodeType") == "UnaryOperation" and update.get("operator") == "++":
            steps = (update.get("subExpression") or {}).get("referencedDeclaration") == index
        elif update.get("nodeType") == "Assignment" and update.get("operator") == "+=":
            steps = (
                (update.get("leftHandSide") or {}).get("referencedDeclaration") == index
                and (update.get("rightHandSide") or {}).get("value") == "1"
            )
        if not steps:
            return None
        for n in walk(node.get("body") or {}):
            if n.get("nodeType") == "Assignment" and (n.get("leftHandSide") or {}).get("referencedDeclaration") == index:
                return None
            if n.get("nodeType") == "UnaryOperation" and (n.get("subExpression") or {}).get("referencedDeclaration") == index and n.get("operator") in ("++", "--", "delete"):
                return None
        cond = node.get("condition") or {}
        if cond.get("nodeType") != "BinaryOperation" or cond.get("operator") not in ("<", "<="):
            return None
        if (cond.get("leftExpression") or {}).get("referencedDeclaration") != index:
            return None
        return index, cond

    def _pure(self, expr: Dict[str, Any]) -> bool:
        for n in walk(expr):
            if n.get("nodeType") in ("FunctionCall", "Assignment", "Conditional"):
                if n.get("nodeType") == "FunctionCall" and n.get("kind") == "typeConversion":
                    continue
                return False
            if n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                return False
        return True

    def _auxiliary(self, engine: Engine, site: LoopSite, entry: State, head: State) -> List[Candidate]:
        counted = self._counted_index(site)
        if counted is None:
            return []
        index, cond = counted
        frame = Frame(function=site.function, contract=self.program.owner(site.function["id"]) or self.contract)
        bound_expr = cond["rightExpression"]
        if not self._pure(bound_expr):
            return []
        strict = cond["operator"] == "<"
        key = ("l", index)
        if key not in entry.vars:
            return []
        start = entry.vars[key]
        out: List[Candidate] = []

        def lower(st: State, old=None, entry_state=None) -> Tuple[Any, List[Any]]:
            return to_int(st.vars[key]) >= start, []

        def upper(st: State, old=None, entry_state=None) -> Tuple[Any, List[Any]]:
            work = st.copy()
            mark = len(work.facts)
            limit = to_int(engine.content(work, engine.eval(work, bound_expr, frame)))
            value = to_int(st.vars[key])
            return (value <= limit if strict else value <= limit + 1), list(work.facts[mark:])

        out.append(Candidate(text=f"{self._index_name(index)} >= entry", scope="loop", aux=True, build=lower))
        out.append(Candidate(text=f"{self._index_name(index)} <= bound", scope="loop", aux=True, build=upper))
        out.extend(self._accumulators(engine, site, entry, head, index, bound_expr, strict, frame))
        return out

    def _index_name(self, decl_id: int) -> str:
        return str((self.program.node(decl_id) or {}).get("name") or "i")

    def _accumulators(
        self,
        engine: Engine,
        site: LoopSite,
        entry: State,
        head: State,
        index: int,
        bound_expr: Dict[str, Any],
        strict: bool,
        frame: Frame,
    ) -> List[Candidate]:
        body = site.node.get("body") or {}
        if any(n.get("nodeType") == "Continue" for n in walk(body)):
            return []
        statements = body.get("statements") or [] if body.get("nodeType") == "Block" else [body]
        state_roots, local_roots, everything, _ = engine.modified(site.node)
        writes: Dict[int, int] = {}
        for n in walk(site.node):
            target = None
            if n.get("nodeType") == "Assignment":
                target = (n.get("leftHandSide") or {}).get("referencedDeclaration")
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                target = (n.get("subExpression") or {}).get("referencedDeclaration")
            if isinstance(target, int):
                writes[target] = writes.get(target, 0) + 1
        out: List[Candidate] = []
        for statement in statements:
            if statement.get("nodeType") != "ExpressionStatement":
                continue
            e = statement.get("expression") or {}
            if e.get("nodeType") != "Assignment" or e.get("operator") != "+=":
                continue
            lhs = e.get("leftHandSide") or {}
            if lhs.get("nodeType") != "Identifier":
                continue
            acc = lhs.get("referencedDeclaration")
            acc_decl = self.program.node(acc)
            if acc_decl is None or acc_decl.get("stateVariable") or writes.get(acc, 0) != 1:
                continue
            addend = e.get("rightHandSide") or {}
            if not self._pure(addend):
                continue
            used = {n.get("referencedDeclaration") for n in walk(addend) if n.get("nodeType") == "Identifier"}
            if everything and any(isinstance(u, int) and (self.program.node(u) or {}).get("stateVariable") for u in used):
                continue
            if any(u in state_roots or (u in local_roots and u != index) for u in used if isinstance(u, int)):
                continue
            out.extend(self._prefix_sum(engine, site, entry, index, acc, addend, bound_expr, strict, frame))
        return out

    def _prefix_sum(
        self,
        engine: Engine,
        site: LoopSite,
        entry: State,
        index: int,
        acc: int,
        addend: Dict[str, Any],
        bound_expr: Dict[str, Any],
        strict: bool,
        frame: Frame,
    ) -> List[Candidate]:
        prefix = z3.Function(engine.unique(f"prefix_{self._index_name(acc)}"), z3.IntSort(), z3.IntSort())
        start = to_int(entry.vars[("l", index)])
        acc_start = to_int(entry.vars[("l", acc)])

        def term(at: Any) -> Tuple[Any, List[Any]]:
            work = entry.copy()
            work.vars[("l", index)] = at
            mark = len(work.facts)
            value = to_int(engine.content(work, engine.eval(work, addend, frame)))
            return value, list(work.facts[mark:])

        linked = self._linked_array(addend, index)
        keyed = self._keyed_lookup(addend, index)
        unsigned = (engine.type_from_string(str((addend.get("typeDescriptions") or {}).get("typeString") or "uint256"))).unsigned

        def limit_of(st: State) -> Tuple[Any, List[Any]]:
            work = st.copy()
            mark = len(work.facts)
            limit = to_int(engine.content(work, engine.eval(work, bound_expr, frame)))
            return (limit if strict else limit + 1), list(work.facts[mark:])

        def lemmas(st: State, at: Any) -> List[Any]:
            facts: List[Any] = [prefix(start) == 0]
            limit, extra = limit_of(entry)
            facts.extend(extra)
            if unsigned:
                facts.append(z3.Implies(z3.And(start <= at, at <= limit), z3.And(prefix(at) >= 0, prefix(at) <= prefix(limit))))
            if linked is not None:
                container = engine.content(entry, engine.eval(entry.copy(), linked, frame))
                if isinstance(container, Arr) and container.total is not None:
                    length = container.length
                    facts.append(z3.Implies(start == 0, prefix(length) == container.total))
                    if unsigned:
                        facts.append(z3.Implies(z3.And(start <= at, at <= length), prefix(at) <= prefix(length)))
            if keyed is not None and unsigned:
                mapping = engine.content(entry, engine.eval(entry.copy(), keyed[0], frame))
                keys = engine.content(entry, engine.eval(entry.copy(), keyed[1], frame))
                if isinstance(mapping, Map) and mapping.total is not None and isinstance(keys, Arr) and z3.is_array(keys.elem):
                    facts.append(
                        z3.Implies(
                            z3.And(distinct(engine, keys), start >= 0, start <= at, at <= keys.length),
                            prefix(at) <= mapping.total,
                        )
                    )
            return facts

        def build(st: State, old: Optional[State] = None, entry_state: Optional[State] = None) -> Tuple[Any, List[Any]]:
            at = to_int(st.vars[("l", index)])
            facts = lemmas(st, at)
            if old is not None:
                before = to_int(old.vars[("l", index)])
                step, extra = term(before)
                facts.extend(extra)
                facts.append(z3.Implies(before >= start, prefix(before + 1) == prefix(before) + step))
                facts.extend(lemmas(old, before))
            return to_int(st.vars[("l", acc)]) == acc_start + prefix(at), facts

        return [Candidate(text=f"{self._index_name(acc)} == prefix sum", scope="loop", aux=True, build=build)]

    def _keyed_lookup(self, addend: Dict[str, Any], index: int) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        if addend.get("nodeType") != "IndexAccess":
            return None
        mapping = addend.get("baseExpression") or {}
        key = addend.get("indexExpression") or {}
        if mapping.get("nodeType") != "Identifier" or not type_string_of(mapping).startswith("mapping("):
            return None
        if key.get("nodeType") != "IndexAccess":
            return None
        keys = key.get("baseExpression") or {}
        position = key.get("indexExpression") or {}
        if keys.get("nodeType") != "Identifier" or "[]" not in type_string_of(keys):
            return None
        if position.get("nodeType") != "Identifier" or position.get("referencedDeclaration") != index:
            return None
        return mapping, keys

    def _linked_array(self, addend: Dict[str, Any], index: int) -> Optional[Dict[str, Any]]:
        if addend.get("nodeType") != "IndexAccess":
            return None
        key = addend.get("indexExpression") or {}
        if key.get("nodeType") != "Identifier" or key.get("referencedDeclaration") != index:
            return None
        base = addend.get("baseExpression") or {}
        if base.get("nodeType") != "Identifier":
            return None
        if "[]" not in str((base.get("typeDescriptions") or {}).get("typeString") or ""):
            return None
        return base

    def summaries(self, engine: Engine) -> None:
        for site in self.sites():
            texts = self.loop_invariants.get(site.node["id"]) or []
            if not texts:
                continue
            scope = self.loop_scope(site)

            def summary(eng: Engine, head: State, entry: State, fr: Frame, texts=texts, scope=scope) -> Any:
                translator = Translator(eng, scope)
                parts: List[Any] = []
                for text in texts:
                    if mentions_old(text):
                        continue
                    try:
                        formula, facts = translator.formula(text, head, None, entry)
                    except Unsupported:
                        continue
                    parts.extend(facts)
                    parts.append(formula)
                return conj(parts)

            engine.loop_summaries[site.node["id"]] = summary

    def entry_points(self) -> List[Dict[str, Any]]:
        return [
            fn
            for fn in self.program.functions(self.contract)
            if fn.get("body") is not None
            and fn.get("stateMutability") not in ("view", "pure")
            and (fn.get("visibility") in ("public", "external") or fn.get("kind") in ("receive", "fallback"))
        ]

    def reentry_points(self) -> List[Dict[str, Any]]:
        """
        The public functions a call back into the contract is tried with.

        A function without modifiers that only reads values and then calls
        another of these functions, as stakeAll does with stake(balance), can
        do nothing that call cannot do with some arguments, so it is left out.
        This keeps the number of functions to try within the limit of the
        re-entry model, beyond which storage is forgotten.
        """
        points = self.entry_points()
        ids = {fn["id"] for fn in points}
        return [fn for fn in points if not self._forwards(fn, ids)]

    def _forwards(self, fn: Dict[str, Any], ids: Set[Any]) -> bool:
        if fn.get("modifiers") or fn.get("stateMutability") == "payable":
            return False
        statements = list((fn.get("body") or {}).get("statements") or [])
        if statements and statements[-1].get("nodeType") == "Return" and self._reads_only(statements[-1].get("expression")):
            statements.pop()
        if not statements:
            return False
        *head, last = statements
        for s in head:
            if s.get("nodeType") != "VariableDeclarationStatement" or not self._reads_only(s.get("initialValue")):
                return False
        call = last.get("expression") or {}
        if last.get("nodeType") not in ("ExpressionStatement", "Return") or call.get("nodeType") != "FunctionCall":
            return False
        callee = call.get("expression") or {}
        decl = self.program.node(callee.get("referencedDeclaration")) if callee.get("nodeType") == "Identifier" else None
        if decl is None or decl.get("nodeType") != "FunctionDefinition":
            return False
        target = self.program.resolve_function(self.contract, decl)
        if target.get("id") == fn.get("id") or target.get("id") not in ids or target.get("stateMutability") == "payable":
            return False
        return all(self._reads_only(a) for a in call.get("arguments") or [])

    def _reads_only(self, expr: Optional[Dict[str, Any]]) -> bool:
        """Whether an expression changes nothing: no stores, and calls only to view or pure functions."""
        if expr is None:
            return True
        for n in walk(expr):
            kind = n.get("nodeType")
            if kind == "Assignment" or (kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete")):
                return False
            if kind != "FunctionCall" or n.get("kind") != "functionCall":
                continue
            callee = n.get("expression") or {}
            decl = self.program.node(callee.get("referencedDeclaration"))
            if decl is None:
                if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in (
                    "call", "delegatecall", "staticcall", "send", "transfer", "push", "pop"
                ):
                    return False
                if callee.get("nodeType") == "FunctionCallOptions":
                    return False
                continue
            if decl.get("nodeType") != "FunctionDefinition" or decl.get("stateMutability") not in ("view", "pure"):
                return False
            if decl.get("_legacy"):
                return False
        return True

    def solvency_candidates(self) -> List[str]:
        """
        sum(M) <= this.balance for every mapping M that a payable function credits with msg.value.

        Such a mapping records ether the contract holds for its users, so
        the contract should always hold at least what it owes. A function
        that pays out ether without lowering what it owes, or pays before it
        lowers it, breaks the property. It is checked on every such contract
        rather than proposed from traces, since a trace that exercises the
        flaw would already contradict it.
        """
        owed: Dict[int, Dict[str, Any]] = {}
        for decl in self.program.state_variables(self.contract):
            t = type_string_of(decl)
            if t.startswith("mapping(address => uint") and t.endswith(")") and "mapping(" not in t[8:]:
                owed[decl["id"]] = decl
        credited: List[str] = []
        for fn in self.entry_points():
            if fn.get("stateMutability") != "payable":
                continue
            for node in walk(fn.get("body") or {}):
                target = _credited_with_value(node)
                if target in owed:
                    name = str(owed[target].get("name"))
                    if name not in credited:
                        credited.append(name)
        return [f"sum({name}) <= this.balance" for name in credited]

    def verify_contract_invariants(self, texts: Sequence[str]) -> List[Verdict]:
        scope = Scope(self.state_scope())
        candidates = [Candidate(text=t, scope="contract", two_state=mentions_old(t)) for t in texts]
        for c in candidates:
            text = normalise(c.text)
            if QUANTIFIER.match(text):
                continue
            try:
                parse_expression(text)
            except ParseError as exc:
                c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text, status=VERDICT_UNSUPPORTED, detail=str(exc))
        live = [c for c in candidates if c.verdict is None]

        engine = self.engine()
        self.summaries(engine)
        translator = Translator(engine, scope)
        try:
            built = engine.construct(State())
        except Unsupported as exc:
            for c in live:
                c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text, status=VERDICT_UNKNOWN,
                                    detail=f"constructor could not be executed symbolically: {exc}")
            return [c.verdict for c in candidates]
        active: List[Candidate] = []
        for c in live:
            if c.two_state:
                continue
            if built is None:
                active.append(c)
                continue
            try:
                formula, facts = translator.formula(c.text, built)
            except Unsupported as exc:
                c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text, status=VERDICT_UNSUPPORTED, detail=str(exc))
                continue
            status, model = self.prove(engine, list(built.facts) + facts, formula)
            if status == VERDICT_VERIFIED:
                active.append(c)
            else:
                c.verdict = Verdict(
                    loop_id="contract",
                    scope="contract",
                    invariant=c.text,
                    status=VERDICT_REFUTED if status == VERDICT_REFUTED else VERDICT_UNKNOWN,
                    detail="the constructor does not establish it" if status == VERDICT_REFUTED else "solver could not settle the constructor",
                    counterexample=self.counterexample(engine, model, engine.entry_symbols) if model is not None else {},
                    assumptions=sorted(engine.assumptions),
                )

        functions = self.entry_points()
        reasons: Dict[int, Tuple[str, str, Dict[str, str]]] = {}
        while True:
            changed = False
            for fn in functions:
                outcome = self._preserve(fn, active, [c for c in live if c.two_state and c.verdict is None], scope)
                dropped: List[Candidate] = []
                for c, status, detail, cex in outcome:
                    if c in active and status != VERDICT_VERIFIED and c not in dropped:
                        dropped.append(c)
                        reasons[id(c)] = (status, detail, cex)
                if dropped:
                    active = [c for c in active if c not in dropped]
                    changed = True
            if not changed:
                break

        for c in live:
            if c.verdict is not None:
                continue
            if c.two_state:
                continue
            if c in active:
                c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text, status=VERDICT_VERIFIED,
                                    detail="established by the constructor and preserved by every public function")
            else:
                status, detail, cex = reasons[id(c)]
                c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text,
                                    status=status if status in (VERDICT_REFUTED, VERDICT_UNSUPPORTED) else VERDICT_UNKNOWN,
                                    detail=detail, counterexample=cex)

        two = [c for c in live if c.two_state and c.verdict is None]
        if two:
            results: Dict[int, List[Tuple[str, str, Dict[str, str]]]] = {id(c): [] for c in two}
            for fn in functions:
                outcome = [r for r in self._preserve(fn, active, two, scope, check_one_state=False) if r[0] in two]
                refuted = [c for c, status, _, _ in outcome if status == VERDICT_REFUTED]
                local = {}
                if refuted:
                    local = {
                        id(c): status
                        for c, status, _, _ in self._preserve(fn, active, refuted, scope, check_one_state=False,
                                                              foreign_writes=False)
                    }
                label = str(fn.get("name") or fn.get("kind"))
                for c, status, detail, cex in outcome:
                    if status == VERDICT_REFUTED and local.get(id(c)) == VERDICT_VERIFIED:
                        status, detail = VERDICT_UNKNOWN, (
                            f"holds in {label} unless code reached through one of its external calls "
                            "changes the state by calling back into the contract"
                        )
                    results[id(c)].append((status, detail, cex))
            for c in two:
                bad = sorted((r for r in results[id(c)] if r[0] != VERDICT_VERIFIED), key=lambda r: r[0] != VERDICT_REFUTED)
                if not bad:
                    c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text, status=VERDICT_VERIFIED,
                                        detail="every public function relates its exit state to its entry state this way")
                else:
                    status, detail, cex = bad[0]
                    c.verdict = Verdict(loop_id="contract", scope="contract", invariant=c.text,
                                        status=status if status in (VERDICT_REFUTED, VERDICT_UNSUPPORTED) else VERDICT_UNKNOWN,
                                        detail=detail, counterexample=cex)
        self.contract_invariants = [c.text for c in active]
        return [c.verdict for c in candidates]

    def loop_own_writes(self, loop: Dict[str, Any]) -> Tuple[Set[int], bool]:
        """
        State a loop writes itself, through internal calls and storage pointers included.

        Calls to other contracts are left out: what they change by calling
        back is handled at each call, where the invariants are assumed again.
        """
        key = ("loop", loop.get("id"))
        if key not in self._frames:
            probe = self.engine_without_roots()
            probe.own_writes_only = True
            roots, local_roots, everything, _ = probe.modified(loop)
            pointed, unclear = probe.pointer_targets(loop, local_roots)
            self._frames[key] = (frozenset(set(roots) | set(pointed)), everything or unclear, False)
        written, everything, _ = self._frames[key]
        return set(written), everything

    def leaves_unchanged(self, fn: Dict[str, Any], text: str) -> bool:
        """
        Whether fn cannot change any value the invariant reads.

        Used for a function the engine cannot execute. The invariant is kept
        when every state variable it names is outside what fn, its modifiers
        and the internal functions it reaches may write, and fn makes no call
        that could run other code. An invariant over the balance, block
        values, the sender, or the state before the call is never kept this way.
        """
        words = set(re.findall(r"[A-Za-z_]\w*", normalise(text)))
        if words & FRAME_BLOCKERS:
            return False
        state = self.state_scope()
        roots = {state[w][1] for w in words if w in state}
        if not roots:
            return False
        key = fn.get("id")
        if key not in self._frames:
            engine = self.engine_without_roots()
            self._frames[key] = engine.writes_of_entry(fn)
        written, everything, _ = self._frames[key]
        if everything:
            return False
        return not (roots & set(written))

    def _preserve(
        self,
        fn: Dict[str, Any],
        active: List[Candidate],
        two_state: List[Candidate],
        scope: Scope,
        check_one_state: bool = True,
        foreign_writes: bool = True,
    ) -> List[Tuple[Candidate, str, str, Dict[str, str]]]:
        engine = self.engine()
        if not foreign_writes:
            engine.writable_roots = frozenset()
        self.summaries(engine)
        translator = Translator(engine, scope)
        label = str(fn.get("name") or fn.get("kind"))
        calls: List[State] = []

        def assume_active(st: State) -> None:
            for c in active:
                formula, facts = translator.formula(c.text, st)
                for fact in facts:
                    st.assume(fact)
                st.assume(formula)

        def reenter(eng: Engine, st: State) -> None:
            calls.append(st.copy())
            eng.havoc_storage(st)
            assume_active(st)

        def keep_at_head(eng: Engine, entry: State, head: State, loop: Dict[str, Any]) -> None:
            written, everything = self.loop_own_writes(loop)
            if everything:
                return
            state = self.state_scope()
            for c in active:
                words = set(re.findall(r"[A-Za-z_]\w*", normalise(c.text)))
                if words & FRAME_BLOCKERS:
                    continue
                roots = {state[w][1] for w in words if w in state}
                if not roots or roots & written:
                    continue
                try:
                    formula, facts = translator.formula(c.text, entry)
                except Unsupported:
                    continue
                status, _ = self.prove(eng, list(entry.facts) + facts, formula)
                if status != VERDICT_VERIFIED:
                    continue
                try:
                    formula, facts = translator.formula(c.text, head)
                except Unsupported:
                    continue
                for fact in facts:
                    head.assume(fact)
                head.assume(formula)

        engine.reentry = reenter
        engine.loop_head_hook = keep_at_head
        out: List[Tuple[Candidate, str, str, Dict[str, str]]] = []
        try:
            start = self._start(engine, fn, prepare=assume_active)
            initial = start.copy()
            end = engine.run_entry(start, fn)
        except Unsupported as exc:
            for c in (active if check_one_state else []) + two_state:
                if self.leaves_unchanged(fn, c.text):
                    out.append((c, VERDICT_VERIFIED, f"{label} writes none of its state", {}))
                else:
                    out.append((c, VERDICT_UNKNOWN, f"{label} could not be executed symbolically: {exc}", {}))
            return out

        checks: List[Tuple[Candidate, State, Optional[State], str]] = []
        if check_one_state:
            for c in active:
                for point in calls:
                    checks.append((c, point, None, f"broken before an external call in {label}"))
                if end is not None:
                    checks.append((c, end, None, f"not preserved by {label}"))
        for c in two_state:
            if end is not None:
                checks.append((c, end, initial, f"not preserved by {label}"))

        seen: Dict[int, Tuple[str, str, Dict[str, str]]] = {}
        for c, point, old, detail in checks:
            if id(c) in seen and seen[id(c)][0] != VERDICT_VERIFIED:
                continue
            try:
                formula, facts = translator.formula(c.text, point, old)
            except Unsupported as exc:
                seen[id(c)] = (VERDICT_UNSUPPORTED, str(exc), {})
                continue
            status, model = self.prove(engine, list(point.facts) + facts, formula)
            if status == VERDICT_VERIFIED:
                seen.setdefault(id(c), (VERDICT_VERIFIED, "", {}))
            else:
                cex = self.counterexample(engine, model, engine.entry_symbols) if model is not None else {}
                if cex:
                    cex["function"] = label
                seen[id(c)] = (status, detail if status == VERDICT_REFUTED else f"solver could not settle {label}", cex)
        for c in (active if check_one_state else []) + two_state:
            status, detail, cex = seen.get(id(c), (VERDICT_VERIFIED, "", {}))
            out.append((c, status, detail, cex))
        return out

    def verify_function_conditions(
        self,
        pre: Dict[str, Sequence[str]],
        post: Dict[str, Sequence[str]],
        assume: Sequence[str] = (),
    ) -> List[Verdict]:
        verdicts: List[Verdict] = []
        by_name: Dict[str, Dict[str, Any]] = {}
        for fn in self.program.functions(self.contract):
            if fn.get("name"):
                by_name.setdefault(str(fn["name"]), fn)
        for name in sorted(set(pre) | set(post), key=lambda n: (self.function_size(by_name[n]) if n in by_name else 0, n)):
            fn = by_name.get(name)
            if fn is None or fn.get("body") is None:
                for text in list(pre.get(name) or []) + list(post.get(name) or []):
                    verdicts.append(Verdict(loop_id=f"{name}::post", invariant=text, status=VERDICT_UNKNOWN,
                                            detail="function not found in the source"))
                continue
            entry_assumptions = assume if self.is_entry_point(fn) else ()
            try:
                engine, translator, initial, end = self._run_for_conditions(fn, entry_assumptions, reentry=True)
            except Unsupported as exc:
                for text in list(pre.get(name) or []) + list(post.get(name) or []):
                    verdicts.append(Verdict(loop_id=f"{name}::post", invariant=text, status=VERDICT_UNKNOWN,
                                            detail=f"function could not be executed symbolically: {exc}"))
                continue
            direct: Optional[Tuple[Engine, Translator, State, Optional[State]]] = None
            for kind, texts in (("pre", pre.get(name) or []), ("post", post.get(name) or [])):
                for text in texts:
                    loop_id = f"{name}::{kind}"
                    if end is None:
                        verdicts.append(Verdict(loop_id=loop_id, invariant=text, status=VERDICT_UNKNOWN,
                                                detail="the function never returns normally", scope=kind))
                        continue
                    try:
                        if kind == "pre":
                            formula, facts = translator.formula(text, initial)
                        else:
                            formula, facts = translator.formula(text, end, initial)
                    except Unsupported as exc:
                        verdicts.append(Verdict(loop_id=loop_id, invariant=text, status=VERDICT_UNSUPPORTED,
                                                detail=str(exc), scope=kind))
                        continue
                    status, model = self.prove(engine, list(end.facts) + facts, formula)
                    shown = engine
                    settled, plain = VERDICT_UNKNOWN, None
                    if kind == "post" and status != VERDICT_VERIFIED and engine.reentries:
                        if direct is None:
                            try:
                                direct = self._run_for_conditions(fn, entry_assumptions, reentry=False)
                            except Unsupported:
                                direct = (engine, translator, initial, None)
                        settled, plain = self._without_reentry(direct, text)
                    if status == VERDICT_UNKNOWN and settled == VERDICT_REFUTED:
                        status, model, shown = VERDICT_REFUTED, plain, direct[0]
                    elif kind == "post" and status == VERDICT_REFUTED and engine.reentries:
                        if settled == VERDICT_VERIFIED:
                            stale = sorted(n for n in engine.written_after_call if re.search(rf"\b{re.escape(n)}\b", text))
                            counterexample = self.counterexample(engine, model, engine.entry_symbols) if model is not None else {}
                            entered = set((counterexample.get(REENTRY_KEY) or "").split(", ")) - {""}
                            again = entered == {name} and engine.written_after_call
                            if stale or again:
                                late = ", ".join(stale or sorted(engine.written_after_call))
                                detail = (f"{REENTRY_DETAIL} during an external call in {name}: it holds when "
                                          f"{name} is not re-entered, and {name} writes {late} after the call")
                                status = VERDICT_REFUTED
                            else:
                                detail = (f"holds unless another function re-enters during an external call in {name}; "
                                          f"{name} does not write the state it names after the call")
                                status = VERDICT_UNKNOWN
                            verdicts.append(Verdict(loop_id=loop_id, invariant=text, status=status, detail=detail,
                                                    counterexample=counterexample, assumptions=sorted(engine.assumptions),
                                                    scope=kind))
                            continue
                    bounded = False
                    if kind == "post" and status == VERDICT_REFUTED:
                        again, _ = self.prove(engine, list(end.facts) + facts + list(engine.storage_bounds), formula)
                        if again == VERDICT_VERIFIED:
                            status, model, shown, bounded = VERDICT_VERIFIED, None, engine, True
                    if status == VERDICT_VERIFIED and self._no_run_returns(engine, end):
                        verdicts.append(Verdict(loop_id=loop_id, invariant=text, status=VERDICT_UNKNOWN,
                                                detail=NO_RUN_DETAIL, scope=kind))
                        continue
                    if status == VERDICT_VERIFIED and self._never_holds(engine, translator, text, kind, initial, end):
                        verdicts.append(Verdict(loop_id=loop_id, invariant=text, status=VERDICT_UNKNOWN,
                                                detail="the condition of this implication never holds when the function returns",
                                                scope=kind))
                        continue
                    detail = {
                        ("pre", VERDICT_VERIFIED): "every successful call starts in a state where this holds",
                        ("post", VERDICT_VERIFIED): "holds whenever the function returns",
                        ("pre", VERDICT_REFUTED): "a call can succeed without it",
                        ("post", VERDICT_REFUTED): "a call can return without it",
                    }.get((kind, status), "solver could not settle this")
                    if bounded:
                        detail = f"holds whenever the function returns, when the {ENTRY_BOUND}"
                    verdicts.append(
                        Verdict(
                            loop_id=loop_id,
                            invariant=text,
                            status=status,
                            detail=detail,
                            counterexample=self.counterexample(shown, model, shown.entry_symbols) if model is not None else {},
                            assumptions=sorted(shown.assumptions) + ([ENTRY_BOUND] if bounded else []),
                            scope=kind,
                        )
                    )
        return verdicts

    def verify_wraparound(self, assume: Sequence[str] = ()) -> List[Verdict]:
        """
        For each unchecked +, - or * in a public function, whether it can wrap.

        The operation is checked as nowrap(offset), a postcondition saying
        that it did not wrap on a run that returns normally; a run that wraps
        and then reverts, as SafeMath does with assert(c >= a), does not count.
        Values the function reads from storage before writing them, msg.value,
        the contract's balance and the block values are taken to lie between 0
        and 2^128, more than all the ether there is and far beyond any block
        number or time, so the only wraps reported are those that arguments
        can cause; without this bound almost every addition would wrap from
        some arbitrary stored value. The check uses integer arithmetic, where
        these queries settle quickly. Calls to
        other contracts leave storage as it was, and loop bodies are covered
        by their invariants, so operations inside a loop are not checked.
        """
        verdicts: List[Verdict] = []
        mode, self.arithmetic = self.arithmetic, "int"
        try:
            for fn in self.entry_points():
                if (fn.get("stateMutability") or "") in ("view", "pure"):
                    continue
                verdicts += self._wraps_in(fn, assume)
        finally:
            self.arithmetic = mode
        return verdicts

    def _wraps_in(self, fn: Dict[str, Any], assume: Sequence[str]) -> List[Verdict]:
        name = str(fn.get("name") or fn.get("kind") or "fallback")
        try:
            engine, _, initial, end = self._run_for_conditions(
                fn, assume if self.is_entry_point(fn) else (), reentry=False, success=False
            )
        except Unsupported:
            return []
        if end is None:
            return []
        bounds = list(engine.storage_bounds)
        for state in (initial, end):
            for key, value in state.vars.items():
                if key[0] != "g" or key[1] in ADDRESS_GLOBALS or not (z3.is_expr(value) and z3.is_int(value)):
                    continue
                bounds.append(z3.And(value >= 0, value < REALISTIC_BOUND))
        verdicts: List[Verdict] = []
        for key in sorted(k for k in end.vars if k[0] == "wrap"):
            status, model = self.prove(engine, list(end.facts) + bounds, z3.Not(end.vars[key]))
            detail = {
                VERDICT_VERIFIED: "no run that returns normally wraps here",
                VERDICT_REFUTED: "a run can wrap here and still return normally",
            }.get(status, "solver could not settle this")
            counterexample = self.counterexample(engine, model, engine.entry_symbols) if model is not None else {}
            verdicts.append(Verdict(loop_id=f"{name}::post", invariant=f"nowrap({key[1]})", status=status,
                                    detail=detail, counterexample=counterexample,
                                    assumptions=sorted(engine.assumptions), scope="post", origin="fact:arithmetic"))
        return verdicts

    def verify_independence(self, assume: Sequence[str] = ()) -> List[Verdict]:
        """
        For each payment a public function makes to a third party, whether that party alone can stop it.

        The check is written independent(offset): when the call at that
        position fails, the function can still complete in every state where
        it completes with the call succeeding. It is refuted by a state and
        arguments for which the function returns normally if the receiver
        accepts the call and reverts if the receiver refuses it, with the
        receiver someone other than the caller. A receiver that refuses every
        call can then keep the function from ever completing. Only receivers
        that another account can put in place are checked: an address the
        contract records from msg.sender in a function anyone may call,
        where the address is not compared with the sender anywhere, and the
        element a loop visits when the loop pays one account after another.
        A call inside a loop is checked for one pass through the loop, since
        a pass that reverts stops the whole call.
        """
        sites = self.blocking_sites()
        verdicts: List[Verdict] = []
        mode, self.arithmetic = self.arithmetic, "int"
        try:
            for fn in self.entry_points():
                if sites.get(fn["id"]):
                    verdicts += _settled(assume, lambda given: self._independent_in(fn, sites[fn["id"]], given))
        finally:
            self.arithmetic = mode
        return verdicts

    def _independent_in(
        self, fn: Dict[str, Any], sites: List[Tuple[int, Optional[int]]], assume: Sequence[str]
    ) -> List[Verdict]:
        name = str(fn.get("name") or fn.get("kind") or "fallback")
        engine = self.engine()
        self.summaries(engine)
        engine.reentry_targets = []
        engine.keep_iterations = True
        try:
            start = self._start(engine, fn, assume if self.is_entry_point(fn) else ())
            known = engine.known_names()
            end = engine.run_entry(start, fn)
        except Unsupported:
            return []
        verdicts: List[Verdict] = []
        for offset, loop in sites:
            found = engine.payments.get(offset) or []
            runs = engine.iterations.get(loop, []) if loop is not None else ([(end, known)] if end is not None else [])
            if not found or not runs:
                continue
            outcome = []
            for done, before in runs:
                outcome.append(self._stoppable(engine, done, before, found))
                if outcome[-1][0] == VERDICT_REFUTED:
                    break
            refuted = [o for o in outcome if o[0] == VERDICT_REFUTED]
            unsettled = [o for o in outcome if o[0] != VERDICT_VERIFIED]
            status, model = (refuted or unsettled or outcome)[0]
            detail = {
                VERDICT_VERIFIED: "the function can still complete when this call fails",
                VERDICT_REFUTED: "the function completes only if this call succeeds, "
                                 "so the receiver can stop it by refusing the call",
            }.get(status, "solver could not settle this")
            counterexample = self.counterexample(engine, model, engine.entry_symbols) if model is not None else {}
            verdicts.append(Verdict(loop_id=f"{name}::post", invariant=f"independent({offset})", status=status,
                                    detail=detail, counterexample=counterexample,
                                    assumptions=sorted(engine.assumptions), scope="post", origin="fact:liveness"))
        return verdicts

    def _stoppable(
        self, engine: Engine, done: State, before: frozenset, found: List[Payment]
    ) -> Tuple[str, Optional[Any]]:
        """
        Whether some state lets the run complete when the calls succeed but never when they fail.

        Values the run creates after the given point, such as results of
        later calls or intermediate sums, may be chosen afresh for the run in
        which the calls fail, so that run is stopped only if no choice of
        them lets it complete.
        """
        whole = conj(list(engine.defs) + list(done.facts))
        accepted = z3.substitute(whole, *[(p.ok, z3.BoolVal(True)) for p in found])
        refused = z3.simplify(z3.substitute(whole, *[(p.ok, z3.BoolVal(False)) for p in found]))
        later = [c for c in _constants(refused) if str(c) not in before]
        if later:
            renamed = [z3.Const(f"{c}_refused", c.sort()) for c in later]
            refused = z3.Exists(renamed, z3.substitute(refused, *zip(later, renamed)))
        someone_else = z3.Or(*[p.recipient != p.sender for p in found])
        return self.prove(engine, [accepted, someone_else], refused)

    def verify_block_values(self, assume: Sequence[str] = ()) -> List[Verdict]:
        """
        For each payment, whether a block producer can decide it through the block it builds.

        Two checks are written for the payment at a source offset. The
        check timefree(offset) says that, among runs that differ only in
        block.timestamp, the payment is not made at one time, skipped at a
        later time and made again later still (or the reverse), and its
        receiver does not change with the time. A payment allowed only after
        a deadline passes this check, while one decided by the time modulo a
        number, or by a hash of the time, fails it. The check
        blockfree(offset) asks the same for block.number, and also says that
        whether the payment is made, to whom and how much does not change
        with block hashes, block.coinbase, block.difficulty and
        block.gaslimit, which a block producer can choose or predict.
        Only functions that read one of these values, directly or through
        the internal functions they call, are run. Payments inside loops
        are left out.
        """
        verdicts: List[Verdict] = []
        mode, self.arithmetic = self.arithmetic, "int"
        try:
            for fn in self.entry_points():
                if fn.get("kind") == "constructor" or fn.get("isConstructor") or not self._reads_block(fn):
                    continue
                verdicts += _settled(assume, lambda given: self._block_checks(fn, given))
        finally:
            self.arithmetic = mode
        return verdicts

    def _block_checks(self, fn: Dict[str, Any], assume: Sequence[str]) -> List[Verdict]:
        name = str(fn.get("name") or fn.get("kind") or "fallback")
        engine = self.engine()
        self.summaries(engine)
        engine.reentry_targets = []
        try:
            start = self._start(engine, fn, assume if self.is_entry_point(fn) else ())
            end = self._succeeded(engine, fn, engine.run_entry(start, fn))
        except Unsupported:
            return []
        if end is None:
            return []
        joins = [
            d.arg(0) for d in engine.defs
            if z3.is_eq(d) and z3.is_const(d.arg(0)) and str(d.arg(0)).startswith("join")
        ]
        completes = conj(list(engine.defs) + list(end.facts))
        verdicts: List[Verdict] = []
        for offset, found in sorted(engine.payments.items()):
            found = [p for p in found if not p.in_loop]
            if not found:
                continue
            checks = [("timefree", ("block.timestamp",), True)]
            number = self._decided_by_block(engine, completes, found, joins, ("block.number",), True)
            if number[0] == VERDICT_REFUTED:
                checks.append(("blockfree", ("block.number",), number))
            else:
                checks.append(("blockfree", BLOCK_CHOICES, False))
            for label, varied, how in checks:
                status, model = how if isinstance(how, tuple) else \
                    self._decided_by_block(engine, completes, found, joins, varied, how)
                detail = {
                    VERDICT_VERIFIED: "the payment does not depend on values the block producer chooses",
                    VERDICT_REFUTED: f"whether this payment is made, or to whom, changes with {_named(varied)}, "
                                     "which the block producer chooses or can predict",
                }.get(status, "solver could not settle this")
                counterexample = self.counterexample(engine, model, engine.entry_symbols) if model is not None else {}
                verdicts.append(Verdict(loop_id=f"{name}::post", invariant=f"{label}({offset})", status=status,
                                        detail=detail, counterexample=counterexample,
                                        assumptions=sorted(engine.assumptions), scope="post",
                                        origin="fact:block-values"))
        return verdicts

    def _decided_by_block(
        self,
        engine: Engine,
        completes: Any,
        found: List[Payment],
        joins: List[Any],
        varied: Sequence[str],
        ordered: bool,
    ) -> Tuple[str, Optional[Any]]:
        """
        Whether runs that differ only in the given block values make the payment differently.

        With ordered values, three runs at increasing values are compared,
        and the payment must be made in the first and last but not the
        middle one (or the reverse), or go to different receivers. With
        unordered values two runs are compared, and the payment must be made
        in only one of them, or differ in receiver or amount.
        """
        formulas = [completes] + [conj(p.reached) for p in found] + [p.recipient for p in found] + \
            [p.amount for p in found]
        symbols = list({c.get_id(): c for f in formulas for c in _constants(f) if _global_base(c) in varied}.values())
        hashes = engine.known_function("blockhash", 1) if "blockhash" in varied else None
        if not symbols and hashes is None:
            return VERDICT_VERIFIED, None
        runs = [_BlockRun(k, symbols, joins, hashes) for k in range(3 if ordered else 2)]
        premises = [run.copy(completes) for run in runs]
        if ordered:
            for c in symbols:
                values = [run.renamed[c.get_id()] for run in runs]
                premises += [values[0] < values[1], values[1] < values[2]]
        differences = []
        for p in found:
            made = [run.copy(conj(p.reached)) for run in runs]
            to = [run.copy(p.recipient) for run in runs]
            if ordered:
                differences += [
                    z3.And(made[0], z3.Not(made[1]), made[2]),
                    z3.And(z3.Not(made[0]), made[1], z3.Not(made[2])),
                    z3.And(made[0], made[1], to[0] != to[1]),
                ]
            else:
                much = [run.copy(p.amount) for run in runs]
                differences += [
                    made[0] != made[1],
                    z3.And(made[0], made[1], z3.Or(to[0] != to[1], much[0] != much[1])),
                ]
        return self.prove(engine, premises, z3.Not(z3.Or(*differences)))

    def _reads_block(self, fn: Dict[str, Any]) -> bool:
        """Whether a function, its modifiers or the internal functions it calls read a block value."""
        seen: Set[int] = set()
        stack = [fn]
        while stack:
            node = stack.pop()
            if node.get("id") in seen:
                continue
            seen.add(node.get("id"))
            for item in walk(node):
                kind = item.get("nodeType")
                if kind == "MemberAccess" and (item.get("expression") or {}).get("name") == "block":
                    return True
                if kind == "Identifier" and item.get("name") in ("now", "blockhash") \
                        and self.program.node(item.get("referencedDeclaration")) is None:
                    return True
                if kind in ("Identifier", "ModifierInvocation"):
                    ref = item.get("referencedDeclaration")
                    if kind == "ModifierInvocation":
                        ref = (item.get("modifierName") or {}).get("referencedDeclaration")
                    target = self.program.node(ref)
                    if target is not None and target.get("nodeType") in ("FunctionDefinition", "ModifierDefinition"):
                        stack.append(target)
        return False

    def verify_order(self, assume: Sequence[str] = (), limit: int = 24) -> List[Verdict]:
        """
        For each function that pays ether, whether another call sent in the same block can change who gets what.

        The check orderfree(g) on function f says that when one account
        calls f and another account calls g, getting the call to g placed
        first neither makes the caller of f receive less ether nor makes the
        caller of g receive more than when f runs first. This is what an
        account gains by sending its transaction after seeing another one
        and having it included before. A call that reverts leaves the state
        as it was. Both calls run in the same block, with the same block
        values, and with arguments fixed in advance, as they would be when
        both transactions are already waiting to be included.

        The contract is taken to hold more ether than it pays out and every
        receiver to accept what it is sent, so a refutation is not just two
        withdrawals from too small a balance or a receiver refusing in one
        order only. Stored amounts, unsigned arguments and msg.value lie
        below 2^128, as in the wraparound check. Mappings and arrays carry
        no ghost sums here: those facts relate a stored entry to a total
        that only holds in states the contract reaches, and a call would
        otherwise seem to revert in a state that cannot occur.

        Only pairs where g writes state that f reads are checked, f first
        among functions that pay the caller, no further pairs for f once
        one is refuted, and at most limit pairs per contract.
        """
        functions = [
            fn for fn in self.entry_points()
            if fn.get("kind") != "constructor" and not fn.get("isConstructor")
        ]
        payers = [fn for fn in functions if any(_receiver(c) is not None for c in self._calls_reached(fn))]
        payers.sort(key=lambda fn: not any(_is_sender(_receiver(c)) for c in self._calls_reached(fn)))
        pairs = []
        seen: Set[frozenset] = set()
        for f in payers:
            read = self._state_touched(f, writes=False)
            for g in functions:
                key = frozenset((f["id"], g["id"]))
                if key not in seen and self._state_touched(g, writes=True) & read:
                    seen.add(key)
                    pairs.append((f, g))
        verdicts: List[Verdict] = []
        broken: Set[int] = set()
        mode, self.arithmetic = self.arithmetic, "int"
        try:
            for f, g in pairs[:limit]:
                if f["id"] in broken:
                    continue
                found = _settled(assume, lambda given: [v for v in [self._order_check(f, g, given)] if v is not None])
                for verdict in found:
                    verdicts.append(verdict)
                    if verdict.status == VERDICT_REFUTED:
                        broken.add(f["id"])
        finally:
            self.arithmetic = mode
        return verdicts

    def _order_check(self, f: Dict[str, Any], g: Dict[str, Any], assume: Sequence[str]) -> Optional[Verdict]:
        name = str(f.get("name") or f.get("kind") or "fallback")
        other = str(g.get("name") or g.get("kind") or "fallback")
        engine = self.engine()
        self.summaries(engine)
        engine.reentry_targets = []
        try:
            start = self._start(engine, None, assume)
            for key, value in list(start.vars.items()):
                if key[0] == "s":
                    start.vars[key] = _without_totals(value)
            engine.initial_storage.update({key: value for key, value in start.vars.items() if key[0] == "s"})
            start.vars[PAID] = z3.K(z3.IntSort(), z3.IntVal(0))
            for global_name in GLOBAL_TYPES:
                if global_name.startswith("block."):
                    engine.global_value(start, global_name)
            if ("g", "balance") not in start.vars:
                start.vars[("g", "balance")] = engine.fresh_into(start, UINT256, "balance_of_this")
            balance = start.vars[("g", "balance")]
            calls = [self._prepared_call(engine, f, "first"), self._prepared_call(engine, g, "second")]
            ends = []
            for order in ((0, 1), (1, 0)):
                st = start.copy()
                for index in order:
                    st = self._transaction(engine, st, calls[index])
                ends.append(st)
        except Unsupported:
            return None
        first, second = calls[0].sender, calls[1].sender
        premises = list(engine.storage_bounds) + [first != second, first != engine.this, second != engine.this]
        for call in calls:
            premises.append(z3.And(call.value >= 0, call.value < REALISTIC_BOUND))
            premises += list(call.arguments.facts)
        premises.append(balance >= 2 * REALISTIC_BOUND)
        premises += [p.ok for found in engine.payments.values() for p in found]
        paid = [end.vars[PAID] for end in ends]
        harmless = z3.And(z3.Select(paid[1], first) >= z3.Select(paid[0], first),
                          z3.Select(paid[1], second) <= z3.Select(paid[0], second))
        status, model = self.prove(engine, premises + [conj(end.facts) for end in ends], harmless)
        if status == VERDICT_UNSUPPORTED:
            return None
        pair = f"two calls to {name}" if f is g else f"{name} and {other}"
        detail = {
            VERDICT_VERIFIED: f"placing {other} first gains nothing from {name}",
            VERDICT_REFUTED: f"of {pair} by different accounts, the one placed first in the block takes ether "
                             "from the other, so a transaction sent later can win by being placed before",
        }.get(status, "solver could not settle this")
        shown = {key: value for key, value in engine.entry_symbols.items() if not key.startswith("re-entry")}
        counterexample = self.counterexample(engine, model, shown) if model is not None else {}
        return Verdict(loop_id=f"{name}::post", invariant=f"orderfree({other})", status=status, detail=detail,
                       counterexample=counterexample, assumptions=sorted(engine.assumptions), scope="post",
                       origin="fact:order")

    def _prepared_call(self, engine: Engine, fn: Dict[str, Any], label: str) -> "_Call":
        """Fix the sender, the ether sent and the arguments of a call before it is placed in a block."""
        holder = State()
        sender = engine.fresh_into(holder, ADDRESS, f"{label} caller")
        value = engine.fresh_into(holder, UINT256, f"{label} msg.value") if fn.get("stateMutability") == "payable" \
            else z3.IntVal(0)
        holder.vars[("g", "msg.sender")] = sender
        holder.vars[("g", "msg.value")] = value
        shown = dict(engine.entry_symbols)
        engine.enter(holder, fn)
        engine.entry_symbols = shown
        name = str(fn.get("name") or fn.get("kind") or "fallback")
        for decl in (fn.get("parameters") or {}).get("parameters") or []:
            bound = holder.vars.get(("l", decl["id"]))
            if type_string_of(decl).startswith("uint") and z3.is_expr(bound) and z3.is_int(bound):
                holder.assume(bound < REALISTIC_BOUND)
            engine.entry_symbols[f"{label} call {name}: {decl.get('name')}"] = \
                holder.vars[bound.root] if isinstance(bound, Ref) else bound
        engine.entry_symbols[f"{label} call {name}: msg.sender"] = sender
        engine.entry_symbols[f"{label} call {name}: msg.value"] = value
        return _Call(fn, sender, value, holder)

    def _transaction(self, engine: Engine, st: State, call: "_Call") -> State:
        """
        Run one call as a transaction: its effects if it completes, the state as it was if it reverts.

        The call reverts only if no choice of the values it creates on the
        way, such as results of calls it makes, lets it complete.
        """
        fn = call.function
        inside = st.copy()
        inside.vars[("g", "msg.sender")] = call.sender
        inside.vars[("g", "tx.origin")] = call.sender
        inside.vars[("g", "msg.value")] = call.value
        inside.vars[("g", "balance")] = inside.vars[("g", "balance")] + call.value
        for decl in (fn.get("parameters") or {}).get("parameters") or []:
            bound = call.arguments.vars.get(("l", decl["id"]))
            inside.vars[("l", decl["id"])] = bound
            if isinstance(bound, Ref):
                inside.vars[bound.root] = call.arguments.vars[bound.root]
        for decl in (fn.get("returnParameters") or {}).get("parameters") or []:
            inside.vars[("l", decl["id"])] = engine.local_default(inside, decl) \
                if decl.get("storageLocation") != "storage" else None
        before = engine.known_names()
        done = engine.run_entry(inside, fn)
        kept = st.copy()
        if done is None or done.dead:
            return kept
        completed = conj(done.facts[len(st.facts):])
        chosen = [c for c in _constants(completed) if str(c) not in before]
        kept.assume(z3.Not(z3.Exists(chosen, completed) if chosen else completed))
        after = engine.merge(done, kept) or done
        for key in list(after.vars):
            if key[0] == "l":
                del after.vars[key]
        return after

    def blocking_sites(self) -> Dict[int, List[Tuple[int, Optional[int]]]]:
        """
        Calls to other accounts whose receiver someone else can choose, by function.

        Each site is the call's source offset and the innermost loop around
        it, if any.
        """
        compared: Set[int] = set()
        appointed: Set[int] = set()
        for base in self.program.bases(self.contract):
            for node in walk(base):
                if node.get("nodeType") == "BinaryOperation" and node.get("operator") in ("==", "!="):
                    for one, other in ((node.get("leftExpression"), node.get("rightExpression")),
                                       (node.get("rightExpression"), node.get("leftExpression"))):
                        root = self._state_root(other)
                        if _is_sender(one) and root is not None:
                            compared.add(root)
        for fn in self.entry_points():
            if fn.get("kind") == "constructor" or fn.get("isConstructor"):
                continue
            for node in walk(fn.get("body") or {}):
                callee = node.get("expression") or {}
                if node.get("nodeType") == "Assignment" and _is_sender(node.get("rightHandSide")):
                    root = self._state_root(node.get("leftHandSide"))
                elif node.get("nodeType") == "FunctionCall" and callee.get("memberName") == "push" \
                        and any(_is_sender(a) for a in node.get("arguments") or []):
                    root = self._state_root(callee.get("expression"))
                else:
                    continue
                if root is not None:
                    appointed.add(root)
        out: Dict[int, List[Tuple[int, Optional[int]]]] = {}
        for fn in self.entry_points():
            if fn.get("kind") == "constructor" or fn.get("isConstructor"):
                continue
            for call, loops in _calls_with_loops(fn.get("body") or {}, ()):
                receiver = _receiver(call)
                offset = _offset(call)
                if receiver is None or offset is None or _is_sender(receiver):
                    continue
                root = self._state_root(receiver)
                visited = bool(loops) and _indexed_by(receiver, _loop_variables(loops[-1]))
                chosen = root is not None and root in appointed and root not in compared
                if visited or chosen:
                    out.setdefault(fn["id"], []).append((offset, loops[-1]["id"] if loops else None))
        return out

    def _calls_reached(self, fn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The function calls in a function and in the modifiers and internal functions it reaches."""
        return [node for body in self._reached(fn) for node in walk(body) if node.get("nodeType") == "FunctionCall"]

    def _reached(self, fn: Dict[str, Any]) -> List[Dict[str, Any]]:
        seen: Dict[Any, Dict[str, Any]] = {}
        stack = [fn]
        while stack:
            node = stack.pop()
            if node.get("id") in seen:
                continue
            seen[node.get("id")] = node
            for item in walk(node):
                ref = item.get("referencedDeclaration")
                if item.get("nodeType") == "ModifierInvocation":
                    ref = (item.get("modifierName") or {}).get("referencedDeclaration")
                elif item.get("nodeType") != "Identifier":
                    continue
                target = self.program.node(ref)
                if target is not None and target.get("nodeType") in ("FunctionDefinition", "ModifierDefinition"):
                    stack.append(target)
        return list(seen.values())

    def _state_touched(self, fn: Dict[str, Any], writes: bool) -> Set[int]:
        """State variables a function reads, or writes, directly or through what it reaches."""
        out: Set[int] = set()
        for body in self._reached(fn):
            for node in walk(body):
                kind = node.get("nodeType")
                if writes:
                    if kind == "Assignment":
                        target = node.get("leftHandSide")
                    elif kind == "UnaryOperation" and node.get("operator") in ("++", "--", "delete"):
                        target = node.get("subExpression")
                    elif kind == "FunctionCall" and (node.get("expression") or {}).get("memberName") in ("push", "pop"):
                        target = (node.get("expression") or {}).get("expression")
                    else:
                        continue
                    root = self._state_root(target)
                    if root is not None:
                        out.add(root)
                elif kind == "Identifier":
                    decl = self.program.node(node.get("referencedDeclaration"))
                    if decl is not None and decl.get("stateVariable"):
                        out.add(decl["id"])
        return out

    def _state_root(self, node: Optional[Dict[str, Any]]) -> Optional[int]:
        while isinstance(node, dict):
            kind = node.get("nodeType")
            if kind in ("IndexAccess", "MemberAccess"):
                node = node.get("baseExpression") if kind == "IndexAccess" else node.get("expression")
            elif kind == "FunctionCall" and node.get("kind") == "typeConversion" and node.get("arguments"):
                node = node["arguments"][0]
            elif kind == "Identifier":
                decl = self.program.node(node.get("referencedDeclaration"))
                return decl["id"] if decl is not None and decl.get("stateVariable") else None
            else:
                return None
        return None

    def _run_for_conditions(
        self, fn: Dict[str, Any], assume: Sequence[str], reentry: bool, success: bool = True
    ) -> Tuple[Engine, Translator, State, Optional[State]]:
        """
        Execute fn once for its pre- and postconditions.

        With reentry, each external call that can run foreign code may call
        back into one public function of the contract. Without it, such a call
        leaves storage as it was, which shows what the function itself does.
        """
        engine = self.engine()
        self.summaries(engine)
        engine.reentry_targets = self.reentry_points() if reentry else []
        translator = Translator(engine, self.function_scope(fn))
        start = self._start(engine, fn, assume)
        initial = start.copy()
        engine.initial_storage.update({key: value for key, value in start.vars.items() if key[0] == "s"})
        end = engine.run_entry(start, fn)
        if success:
            end = self._succeeded(engine, fn, end)
        return engine, translator, initial, end

    def _succeeded(self, engine: Engine, fn: Dict[str, Any], end: Optional[State]) -> Optional[State]:
        """
        The end state of the calls that succeed.

        A function that reports failure through an error code returns
        normally when it fails, with a nonzero first value. For such a
        function, a condition on successful calls is checked on the runs that
        return 0, as a condition of any other function is checked on the runs
        that do not revert.
        """
        if end is None:
            return end
        codes = getattr(self, "_error_codes", None)
        if codes is None:
            codes = self._error_codes = ErrorCodes(self.program, self.contract)
        if not codes.coded(fn):
            return end
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        value = end.vars.get(("l", returns[0].get("id")))
        if not (z3.is_expr(value) and z3.is_int(value)):
            return end
        ok = end.copy()
        ok.assume(value == 0)
        return end if ok.dead else ok

    def _without_reentry(
        self, run: Tuple[Engine, Translator, State, Optional[State]], text: str
    ) -> Tuple[str, Optional[Any]]:
        """
        Check a postcondition on the run where no external call re-enters the contract.

        A callee that simply returns is one of the behaviours the re-entry
        model allows, so a run refuting the condition here is a real run. It
        settles a condition that the run with re-entry left unknown, which
        happens when the joined re-entry states make the path too hard for the
        solver.
        """
        engine, translator, initial, end = run
        if end is None:
            return VERDICT_UNKNOWN, None
        try:
            formula, facts = translator.formula(text, end, initial)
        except Unsupported:
            return VERDICT_UNKNOWN, None
        return self.prove(engine, list(end.facts) + facts, formula)

    def require_conditions(self, fn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Conditions a call must meet, read from the function, its modifiers and helpers.

        A condition comes from require(c), or from if (c) revert, which
        requires the negation of c. Internal helpers that the function or its
        modifiers call, such as an owner or role check, are read too, two calls
        deep, with their parameters replaced by the arguments passed to them,
        so onlyRole(MINTER_ROLE) yields hasRole(MINTER_ROLE, _msgSender()).
        A public function called from inside the contract is read the same
        way, with its modifiers, and so is an internal library function,
        including one called through using for.
        A check made only inside if (g), with no else, is read as g ==> c,
        with g as the call starts. A check in a helper on state that the call
        may have changed before reaching it is not read. Every condition found
        is only a candidate: it is reported only if every successful call
        starts in a state where it holds.
        """
        engine = self.engine()
        codes = ErrorCodes(self.program, self.contract)
        Root = Tuple[Dict[str, Any], int, Dict[int, Tuple[str, Dict[str, Any]]], Optional[Set[Any]]]
        roots: List[Root] = [(fn.get("body") or {}, 0, {}, set())]
        owners: Dict[Any, Dict[str, Any]] = {id(fn.get("body") or {}): fn}
        for invocation, definition in engine.modifiers_of(fn):
            params = (definition.get("parameters") or {}).get("parameters") or []
            mapping = {
                p["id"]: (str(p.get("name") or ""), a)
                for p, a in zip(params, invocation.get("arguments") or [])
                if isinstance(p.get("id"), int)
            }
            roots.append((definition.get("body") or {}, 0, mapping, set()))
        found: List[Dict[str, Any]] = []
        visited: Set[Any] = set()

        def changed(root: Dict[str, Any], before: Optional[Set[Any]], node: Dict[str, Any]) -> Optional[Set[Any]]:
            prior = self._written_before(root, node)
            return None if before is None or prior is None else before | prior

        def fresh(condition: Dict[str, Any], depth: int, written: Optional[Set[Any]]) -> bool:
            return depth == 0 or written is None or not (self._state_refs(condition) & written)

        while roots:
            root, depth, mapping, before = roots.pop(0)
            mapping = {**self._local_aliases(root, mapping), **mapping}
            guards = _if_guards(root)

            def guarded(node: Dict[str, Any], condition: Dict[str, Any]) -> Dict[str, Any]:
                under = guards.get(node.get("id")) or []
                if not under or any(g is None for g in under):
                    return condition
                bound_guards = [_substitute(g, mapping) for g in under]
                if not all(self._side_effect_free(g) for g in bound_guards):
                    return condition
                condition = dict(condition)
                condition["_under"] = [(g, _renames(c, mapping)) for g, c in zip(bound_guards, under)]
                return condition

            for n in walk(root):
                kind = n.get("nodeType")
                if kind == "ForStatement":
                    for counter, limit, check, positive in self._counted_checks(n, root):
                        bound_limit, bound_check = _substitute(limit, mapping), _substitute(check, mapping)
                        if not (self._side_effect_free(bound_limit) and self._side_effect_free(bound_check)):
                            continue
                        if not fresh(check, depth, changed(root, before, n)):
                            continue
                        found.append({
                            "nodeType": "_LoopCheck",
                            "_counter": counter,
                            "_limit": bound_limit,
                            "_limit_rename": _renames(limit, mapping),
                            "_check": bound_check,
                            "_check_rename": _renames(check, mapping),
                            "_positive": positive,
                        })
                    continue
                if kind == "IfStatement":
                    condition = n.get("condition") or {}
                    if _ends_in_revert(n.get("trueBody")) or codes.ends_in_failure(n.get("trueBody"), owners.get(id(root)) or {}):
                        bound = _substitute(condition, mapping)
                        if self._side_effect_free(bound) and fresh(condition, depth, changed(root, before, n)):
                            negated = _negation(bound)
                            negated["_rename"] = _renames(condition, mapping)
                            found.append(guarded(n, negated))
                    continue
                if kind != "FunctionCall" or n.get("kind") != "functionCall":
                    continue
                callee = n.get("expression") or {}
                arguments_in = list(n.get("arguments") or [])
                if callee.get("nodeType") == "MemberAccess":
                    decl = self.program.node(callee.get("referencedDeclaration"))
                    holder = self.program.node((decl or {}).get("scope"))
                    if (
                        decl is None
                        or decl.get("nodeType") != "FunctionDefinition"
                        or decl.get("visibility") not in ("internal", "private")
                        or (holder or {}).get("contractKind") != "library"
                    ):
                        continue
                    base = callee.get("expression") or {}
                    named = self.program.node(base.get("referencedDeclaration")) if base.get("nodeType") == "Identifier" else None
                    if (named or {}).get("nodeType") != "ContractDefinition":
                        arguments_in = [base] + arguments_in
                elif callee.get("nodeType") != "Identifier":
                    continue
                decl = self.program.node(callee.get("referencedDeclaration"))
                if callee.get("name") == "require" and decl is None:
                    arguments = n.get("arguments") or []
                    if arguments:
                        bound = _substitute(arguments[0], mapping)
                        if self._side_effect_free(bound) and fresh(arguments[0], depth, changed(root, before, n)):
                            if mapping:
                                bound = dict(bound)
                                bound["_rename"] = _renames(arguments[0], mapping)
                            found.append(guarded(n, bound))
                    continue
                if decl is not None and decl.get("nodeType") == "FunctionDefinition":
                    decl = self.program.called(self.contract, callee) or decl
                if (
                    depth < 2
                    and decl is not None
                    and decl.get("nodeType") == "FunctionDefinition"
                    and decl.get("body") is not None
                    and decl.get("visibility") in ("internal", "private", "public")
                ):
                    target = decl if callee.get("nodeType") == "MemberAccess" else self.program.resolve_function(self.contract, decl)
                    params = (target.get("parameters") or {}).get("parameters") or []
                    inner = {
                        p["id"]: (str(p.get("name") or ""), _bound(a, mapping))
                        for p, a in zip(params, arguments_in)
                        if isinstance(p.get("id"), int)
                    }
                    key = (target.get("id"), tuple(sorted((k, id(v[1])) for k, v in inner.items())))
                    if key not in visited and target.get("body") is not None:
                        visited.add(key)
                        owners[id(target["body"])] = target
                        reached = changed(root, before, n)
                        for invocation, definition in engine.modifiers_of(target):
                            params = (definition.get("parameters") or {}).get("parameters") or []
                            bound_args = {
                                p["id"]: (str(p.get("name") or ""), _bound(a, inner))
                                for p, a in zip(params, invocation.get("arguments") or [])
                                if isinstance(p.get("id"), int)
                            }
                            roots.append((definition.get("body") or {}, depth + 1, bound_args, reached))
                        roots.append((target["body"], depth + 1, inner, reached))
        return found

    def _local_aliases(
        self, body: Dict[str, Any], mapping: Dict[int, Tuple[str, Dict[str, Any]]]
    ) -> Dict[int, Tuple[str, Dict[str, Any]]]:
        """
        Locals that only name a value read from state or arguments, by their initialiser.

        A local such as Deposit storage d = deposits[msg.sender][id] that is
        never reassigned is replaced by its initialiser, so a check on
        d.endBlock can be stated on entry as one on deposits[msg.sender][id].
        """
        reassigned: Set[Any] = set()
        for n in walk(body):
            if n.get("nodeType") == "Assignment":
                lhs = n.get("leftHandSide") or {}
                targets = lhs.get("components") if lhs.get("nodeType") == "TupleExpression" else [lhs]
                for target in targets or []:
                    if target and target.get("nodeType") == "Identifier":
                        reassigned.add(target.get("referencedDeclaration"))
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                sub = n.get("subExpression") or {}
                if sub.get("nodeType") == "Identifier":
                    reassigned.add(sub.get("referencedDeclaration"))
        aliases: Dict[int, Tuple[str, Dict[str, Any]]] = {}
        for n in walk(body):
            if n.get("nodeType") != "VariableDeclarationStatement" or len(n.get("declarations") or []) != 1:
                continue
            decl = (n.get("declarations") or [None])[0]
            init = n.get("initialValue")
            if not decl or not init or not isinstance(decl.get("id"), int) or decl["id"] in reassigned:
                continue
            known = {**aliases, **mapping}
            value = _bound(init, known)
            if self._side_effect_free(value):
                aliases[decl["id"]] = (str(decl.get("name") or ""), value)
        return aliases

    def _side_effect_free(self, expr: Dict[str, Any]) -> bool:
        hashing = {"keccak256", "sha256", "ripemd160", "ecrecover", "addmod", "mulmod"}
        for n in walk(expr):
            kind = n.get("nodeType")
            if kind == "Assignment" or (kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete")):
                return False
            if kind != "FunctionCall" or n.get("kind") in ("typeConversion", "structConstructorCall"):
                continue
            callee = n.get("expression") or {}
            if callee.get("nodeType") == "Identifier" and callee.get("name") in hashing | {"type"} and self.program.node(callee.get("referencedDeclaration")) is None:
                continue
            base = callee.get("expression") or {}
            if callee.get("nodeType") == "MemberAccess" and base.get("name") == "abi" and str(callee.get("memberName", "")).startswith("encode"):
                continue
            target = self.program.node(callee.get("referencedDeclaration"))
            if (
                callee.get("nodeType") == "Identifier"
                and target is not None
                and target.get("nodeType") == "FunctionDefinition"
                and target.get("stateMutability") in ("view", "pure")
                and target.get("visibility") in ("internal", "private", "public")
            ):
                continue
            return False
        return True

    def verify_entry_requires(self, source: bytes, assume: Sequence[str] = ()) -> List[Verdict]:
        """
        Preconditions read from require statements.

        A condition is reported only if every call that returns normally began
        in a state where it held, which rules out checks that sit behind a
        branch or run after the state they test has been changed.
        """
        verdicts: List[Verdict] = []
        for fn in sorted(self.program.functions(self.contract), key=self.function_size):
            if fn.get("body") is None or not self.is_entry_point(fn):
                continue
            conditions = self.require_conditions(fn)
            parameters = {p.get("id") for p in (fn.get("parameters") or {}).get("parameters") or []}
            if not conditions:
                continue
            name = str(fn.get("name") or fn.get("kind"))
            engine = self.engine()
            self.summaries(engine)
            engine.loop_checks = any(c.get("nodeType") == "_LoopCheck" for c in conditions)
            try:
                start = self._start(engine, fn, assume)
                initial = start.copy()
                end = self._succeeded(engine, fn, engine.run_entry(start, fn))
            except Unsupported:
                plain = [c for c in conditions if c.get("nodeType") != "_LoopCheck"]
                verdicts.extend(self._leading_verdicts(source, fn, name, plain))
                continue
            finally:
                engine.loop_checks = False
            if end is None:
                continue
            frame = engine.frame_for(fn)
            seen = set()
            for condition in conditions:
                if condition.get("nodeType") == "_LoopCheck":
                    verdict = self._counted_check_verdict(engine, source, frame, initial, end, name, condition, parameters, seen)
                    if verdict is not None:
                        verdicts.append(verdict)
                    continue
                text = _negated_text(source, condition["_negates"]) if "_negates" in condition else _source_text(source, condition)
                text = self._inline_globals(source, condition, _apply_renames(source, text, condition.get("_rename") or {}))
                under = condition.get("_under") or []
                if under and text:
                    guards = [_apply_renames(source, _source_text(source, g), r) for g, r in under]
                    if not all(guards):
                        continue
                    text = " && ".join(f"({g})" if "||" in g else g for g in guards) + " ==> " + text
                if not text or text in seen or _same_sides(text) or not self._stated_on_entry(condition, parameters):
                    continue
                if re.search(r"(?:^|[(|&])\s*\d+\s*(?:==|!=|<=|>=|<|>)\s*\d+\s*(?:$|[)|&])", text):
                    continue
                seen.add(text)
                probe = initial.copy()
                mark = len(probe.facts)
                try:
                    value = to_bool(engine.content(probe, engine.eval(probe, condition, frame)))
                    if under:
                        held = [to_bool(engine.content(probe, engine.eval(probe, g, frame))) for g, _ in under]
                        value = z3.Implies(conj(held), value)
                except Unsupported:
                    continue
                status, model = self.prove(engine, list(end.facts) + list(probe.facts[mark:]), value)
                if status == VERDICT_VERIFIED and self._no_run_returns(engine, end):
                    verdicts.append(Verdict(loop_id=f"{name}::pre", invariant=text, status=VERDICT_UNKNOWN,
                                            detail=NO_RUN_DETAIL, scope="pre", origin="require"))
                    continue
                verdicts.append(
                    Verdict(
                        loop_id=f"{name}::pre",
                        invariant=text,
                        status=status,
                        detail="every successful call starts in a state where this holds"
                        if status == VERDICT_VERIFIED
                        else "a call can succeed without it" if status == VERDICT_REFUTED
                        else "solver could not settle this",
                        counterexample=self.counterexample(engine, model, engine.entry_symbols) if model is not None else {},
                        assumptions=sorted(engine.assumptions),
                        scope="pre",
                        origin="require",
                    )
                )
        return verdicts



    def _leading_verdicts(
        self, source: bytes, fn: Dict[str, Any], name: str, conditions: List[Dict[str, Any]]
    ) -> List[Verdict]:
        """
        Preconditions of a function the engine cannot run, from the checks it makes first.

        Only checks found by leading_checks are reported: each is made on every
        call, on the values the call started with, so every successful call
        started in a state where it held. A check in a helper is reported only
        if every place the helper is reached from in this function is leading.
        """
        leading = self.leading_checks(fn)
        found = Counter((c.get("_negates") or c).get("src") for c in conditions)
        parameters = {p.get("id") for p in (fn.get("parameters") or {}).get("parameters") or []}
        verdicts: List[Verdict] = []
        seen: Set[str] = set()
        for condition in conditions:
            key = (condition.get("_negates") or condition).get("src")
            if condition.get("_under") or not key or leading[key] < found[key] or not self._stated_on_entry(condition, parameters):
                continue
            text = _negated_text(source, condition["_negates"]) if "_negates" in condition else _source_text(source, condition)
            text = self._inline_globals(source, condition, _apply_renames(source, text, condition.get("_rename") or {}))
            if not text or text in seen or _same_sides(text):
                continue
            seen.add(text)
            verdicts.append(
                Verdict(
                    loop_id=f"{name}::pre",
                    invariant=text,
                    status=VERDICT_VERIFIED,
                    detail="checked at the start of every call, before anything it reads can change",
                    scope="pre",
                    origin="require",
                )
            )
        return verdicts

    def _inline_globals(self, source: bytes, condition: Dict[str, Any], text: str) -> str:
        """
        The text of a condition with calls to small helpers written out.

        A call to a view function whose body is one return of a global, or
        of an expression over its parameters, state, constants and globals
        with an operator and no calls, is shown as that expression with the
        arguments put in for the parameters: _blockTimestamp() as
        block.timestamp, isOwner() as msg.sender == _owner, and
        _isSenderAuthorized(onBehalf) as msg.sender == onBehalf ||
        isAuthorized[onBehalf][msg.sender]. A helper that only reads a value,
        such as paused() or hasRole(role, account), stays as it is. The
        condition is the same.
        """
        if not text:
            return text
        for n in walk(condition):
            callee = n.get("expression") or {}
            if n.get("nodeType") != "FunctionCall" or callee.get("nodeType") != "Identifier":
                continue
            decl = self.program.called(self.contract, callee)
            if decl is None:
                continue
            target = self.program.resolve_function(self.contract, decl)
            if target.get("stateMutability") not in ("view", "pure"):
                continue
            statements = (target.get("body") or {}).get("statements") or []
            if len(statements) != 1 or statements[0].get("nodeType") != "Return":
                continue
            returned = statements[0].get("expression") or {}
            params = [p for p in (target.get("parameters") or {}).get("parameters") or []]
            if not self._plain_expression(returned, {p.get("id") for p in params}):
                continue
            value = _source_text(source, returned)
            operator = returned.get("nodeType") in ("BinaryOperation", "UnaryOperation", "Conditional")
            if not value or not (operator or re.fullmatch(r"(block|msg|tx)\.\w+", value)):
                continue
            text = _expand_calls(text, str(callee.get("name")), [str(p.get("name") or "") for p in params], value)
        return text

    def _plain_expression(self, expr: Dict[str, Any], params: Set[Any] = frozenset()) -> bool:
        """Whether an expression reads only the given parameters, state, constants and globals, with no calls."""
        for n in walk(expr):
            kind = n.get("nodeType")
            if kind == "FunctionCall" and n.get("kind") != "typeConversion":
                return False
            if kind == "Identifier":
                decl = self.program.node(n.get("referencedDeclaration"))
                if decl is None:
                    if n.get("name") not in ("msg", "block", "tx", "this", "now"):
                        return False
                elif decl.get("nodeType") == "VariableDeclaration" and not decl.get("stateVariable"):
                    if decl.get("id") not in params and not is_constant_decl(decl):
                        return False
        return True

    def _stated_on_entry(self, condition: Dict[str, Any], parameters: Set[Any]) -> bool:
        """Whether a condition, as it will be reported, names only arguments, state, constants and the call context."""
        for n in walk(condition):
            if n.get("nodeType") != "Identifier":
                continue
            ref = n.get("referencedDeclaration")
            decl = self.program.node(ref) if isinstance(ref, int) else None
            if decl is not None and decl.get("nodeType") == "VariableDeclaration" and not decl.get("stateVariable"):
                if ref not in parameters and not is_constant_decl(decl):
                    return False
        return True

    def leading_checks(self, fn: Dict[str, Any]) -> Counter:
        """
        Source locations of the checks a function makes before anything they read can change.

        A require(c), or if (c) revert, counts when it is reached on every
        path: in a modifier before its placeholder, in the body, or in an
        internal function called on the way, with only checks, local
        declarations, events, assignments and internal calls without external
        effects before it, and no branch, loop, return or external call. It
        must also read only arguments not yet reassigned, local copies of
        such values, state that nothing before it writes, constants and the
        call context. Such a check sees the values the call started with.
        Each location is counted once for every place it is reached from.
        """
        leading: Counter = Counter()
        fixed = {p["id"] for p in (fn.get("parameters") or {}).get("parameters") or [] if isinstance(p.get("id"), int)}
        self._scan_function(fn, fixed, set(), leading, 0)
        return leading

    def _scan_function(
        self, fn: Dict[str, Any], fixed: Set[Any], written: Set[Any], leading: Counter, depth: int
    ) -> str:
        """Scan the modifiers of a function in order and then its body, while every statement is leading."""
        for invocation, definition in self.engine().modifiers_of(fn):
            params = (definition.get("parameters") or {}).get("parameters") or []
            bound = set(fixed)
            for p, a in zip(params, invocation.get("arguments") or []):
                if isinstance(p.get("id"), int) and self._effect_free(a) and self._reads_entry_values(a, fixed, written):
                    bound.add(p["id"])
            outcome = self._scan_leading((definition.get("body") or {}).get("statements") or [], bound, written, leading, depth)
            if outcome != "placeholder":
                return "stop"
            fixed |= bound
        return self._scan_leading((fn.get("body") or {}).get("statements") or [], fixed, written, leading, depth)

    def _scan_leading(
        self, statements: List[Dict[str, Any]], fixed: Set[Any], written: Set[Any], leading: Counter, depth: int
    ) -> str:
        for s in statements:
            kind = s.get("nodeType")
            if kind == "PlaceholderStatement":
                return "placeholder"
            if kind in ("Block", "UncheckedBlock"):
                outcome = self._scan_leading(s.get("statements") or [], fixed, written, leading, depth)
                if outcome != "end":
                    return outcome
                continue
            if kind == "EmitStatement":
                if not self._effect_free(s.get("eventCall") or {}):
                    return "stop"
                continue
            if kind == "IfStatement":
                if s.get("falseBody") is None and _ends_in_revert(s.get("trueBody")):
                    condition = s.get("condition") or {}
                    if not self._effect_free(condition):
                        return "stop"
                    if self._reads_entry_values(condition, fixed, written):
                        leading[condition.get("src")] += 1
                    continue
                return "stop"
            if kind == "VariableDeclarationStatement":
                value = s.get("initialValue")
                plain = value is None or self._effect_free(value)
                if not plain and not self._internal_call_step(value, fixed, written, leading, depth):
                    return "stop"
                declarations = [d for d in s.get("declarations") or [] if d and isinstance(d.get("id"), int)]
                for decl in declarations:
                    copy = (
                        plain
                        and value is not None
                        and len(s.get("declarations") or []) == 1
                        and not points_to_storage(decl)
                        and self._reads_entry_values(value, fixed, written)
                    )
                    (fixed if copy else written).add(decl["id"])
                continue
            if kind != "ExpressionStatement":
                return "stop"
            e = s.get("expression") or {}
            if e.get("nodeType") == "FunctionCall":
                callee = e.get("expression") or {}
                name = callee.get("name") if callee.get("nodeType") == "Identifier" else None
                if name in ("require", "assert") and self.program.node(callee.get("referencedDeclaration")) is None:
                    arguments = e.get("arguments") or []
                    if not arguments or not all(self._effect_free(a) for a in arguments):
                        return "stop"
                    if self._reads_entry_values(arguments[0], fixed, written):
                        leading[arguments[0].get("src")] += 1
                    continue
                if not self._internal_call_step(e, fixed, written, leading, depth):
                    return "stop"
                continue
            if e.get("nodeType") == "Assignment" or (
                e.get("nodeType") == "UnaryOperation" and e.get("operator") in ("++", "--", "delete")
            ):
                value = e.get("rightHandSide")
                if value is not None and not self._effect_free(value):
                    if not self._internal_call_step(value, fixed, written, leading, depth):
                        return "stop"
                target = e.get("leftHandSide") or e.get("subExpression") or {}
                for item in target.get("components") or [target]:
                    if item is None:
                        continue
                    root = _root_declaration(item)
                    if root is None:
                        return "stop"
                    decl = self.program.node(root)
                    if decl is not None and points_to_storage(decl) and not decl.get("stateVariable"):
                        return "stop"
                    written.add(root)
                    if item.get("nodeType") != "Identifier" and (decl or {}).get("storageLocation") == "memory":
                        written |= {
                            ref for ref in fixed if (self.program.node(ref) or {}).get("storageLocation") == "memory"
                        }
                continue
            return "stop"
        return "end"

    def _internal_call_step(
        self, call: Dict[str, Any], fixed: Set[Any], written: Set[Any], leading: Counter, depth: int
    ) -> bool:
        """
        Follow a call to an internal function among the leading statements.

        The checks the callee makes first are collected with its parameters
        bound to the arguments; everything the callee may write is then taken
        as written. The scan ends after a callee that may call out or whose
        writes cannot be traced, and at a call that is not to an internal
        function.
        """
        if call.get("nodeType") != "FunctionCall" or call.get("kind") != "functionCall" or depth > 3:
            return False
        callee = call.get("expression") or {}
        if callee.get("nodeType") != "Identifier":
            return False
        decl = self.program.called(self.contract, callee)
        if decl is None:
            return False
        if decl.get("visibility") not in ("internal", "private", "public"):
            return False
        target = self.program.resolve_function(self.contract, decl)
        arguments = call.get("arguments") or []
        if not all(self._effect_free(a) for a in arguments):
            return False
        bound: Set[Any] = set(fixed)
        for p, a in zip((target.get("parameters") or {}).get("parameters") or [], arguments):
            if isinstance(p.get("id"), int) and self._reads_entry_values(a, fixed, written):
                bound.add(p["id"])
        self._scan_function(target, bound, set(written), leading, depth + 1)
        effects = None if self._calls_out(target) else self._writes_within(target)
        if effects is None:
            return False
        written |= effects
        return True

    def _effect_free(self, expr: Dict[str, Any]) -> bool:
        """Whether evaluating an expression changes nothing; view and pure functions, library ones included, may be called."""
        if self._side_effect_free(expr):
            return True
        for n in walk(expr):
            kind = n.get("nodeType")
            if kind == "Assignment" or (kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete")):
                return False
            if kind != "FunctionCall" or n.get("kind") in ("typeConversion", "structConstructorCall"):
                continue
            if self._side_effect_free(n):
                continue
            callee = n.get("expression") or {}
            decl = self.program.node(callee.get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "FunctionDefinition" or decl.get("stateMutability") not in ("view", "pure"):
                return False
            owner = self.program.node(decl.get("scope"))
            if callee.get("nodeType") != "Identifier" and (owner or {}).get("contractKind") != "library":
                return False
            if decl.get("body") is None or decl.get("visibility") not in ("internal", "private"):
                if callee.get("nodeType") != "Identifier":
                    return False
        return True

    def _reads_entry_values(self, expr: Dict[str, Any], fixed: Set[Any], written: Set[Any]) -> bool:
        """Whether an expression can only see values the call started with."""
        for n in walk(expr):
            kind = n.get("nodeType")
            if kind == "Identifier":
                ref = n.get("referencedDeclaration")
                decl = self.program.node(ref) if isinstance(ref, int) else None
                if decl is None or decl.get("nodeType") != "VariableDeclaration":
                    continue
                if decl.get("stateVariable"):
                    if decl.get("constant") or decl.get("mutability") in ("constant", "immutable"):
                        continue
                    if ref in written:
                        return False
                    continue
                if ref not in fixed or ref in written:
                    return False
            elif kind == "FunctionCall" and n.get("kind") == "functionCall":
                callee = n.get("expression") or {}
                decl = self.program.node(callee.get("referencedDeclaration"))
                if decl is None:
                    if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in (
                        "call", "delegatecall", "staticcall", "send", "transfer"
                    ):
                        return False
                    continue
                if decl.get("nodeType") != "FunctionDefinition" or decl.get("stateMutability") not in ("view", "pure"):
                    return False
                owner = self.program.node(decl.get("scope"))
                internal = callee.get("nodeType") == "Identifier" or (owner or {}).get("contractKind") == "library"
                target = self.program.called(self.contract, callee) if internal else None
                if target is None:
                    return False
                reads = self._reads_within(target)
                if reads is None or reads & written:
                    return False
        return True

    def _reachable(self, fn: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """
        A function, its modifiers and the functions they call internally.

        None if there are more than 64 of them, so that callers treat the
        function as one that may do anything.
        """
        out: List[Dict[str, Any]] = []
        seen: Set[Any] = set()
        todo = [fn]
        while todo:
            f = todo.pop()
            if f.get("id") in seen:
                continue
            seen.add(f.get("id"))
            if len(seen) > 64:
                return None
            found = [f]
            if f.get("nodeType") == "FunctionDefinition":
                found += [definition for _, definition in self.engine().modifiers_of(f)]
            out.extend(found)
            for body in (d.get("body") or {} for d in found):
                for n in walk(body):
                    if n.get("nodeType") != "FunctionCall":
                        continue
                    callee = n.get("expression") or {}
                    decl = self.program.node(callee.get("referencedDeclaration"))
                    target = self.program.called(self.contract, callee)
                    if target is not None:
                        owner = self.program.node(target.get("scope"))
                        if callee.get("nodeType") == "Identifier" or (owner or {}).get("contractKind") == "library":
                            todo.append(target)
        return out

    def _counted_check_verdict(
        self,
        engine: Engine,
        source: bytes,
        frame: Any,
        initial: State,
        end: State,
        name: str,
        condition: Dict[str, Any],
        parameters: Set[Any],
        seen: Set[str],
    ) -> Optional[Verdict]:
        """
        The verdict on a check a counting loop makes on every pass, stated for all passes.

        A loop over i from 0 to n that reverts unless c holds gives the
        candidate forall i < n: c. It is reported only if every successful
        call starts in a state where it holds.
        """
        counter = condition["_counter"]
        label = str(counter.get("name") or "i")
        check = condition["_check"]
        limit_text = _apply_renames(source, _source_text(source, condition["_limit"]), condition["_limit_rename"])
        written = _source_text(source, check) if condition["_positive"] else _negated_text(source, check)
        check_text = _apply_renames(source, written, condition["_check_rename"])
        if not limit_text or not check_text:
            return None
        if re.search(r"&&|\|\||==>", check_text):
            check_text = f"({check_text})"
        text = f"\\forall {label}: uint256; {label} < {limit_text} ==> {check_text}"
        zero = {"nodeType": "Literal", "kind": "number", "value": "0", "typeDescriptions": {"typeString": "int_const 0"}}
        fixed = _substitute(check, {counter["id"]: (label, zero)})
        if text in seen or not self._stated_on_entry(condition["_limit"], parameters) or not self._stated_on_entry(fixed, parameters):
            return None
        seen.add(text)
        probe = initial.copy()
        index = z3.Int(f"each_{counter['id']}")
        probe.vars[("l", counter["id"])] = index
        mark = len(probe.facts)
        try:
            limit = to_int(engine.content(probe, engine.eval(probe, condition["_limit"], frame)))
            held = to_bool(engine.content(probe, engine.eval(probe, check, frame)))
        except Unsupported:
            return None
        if not condition["_positive"]:
            held = z3.Not(held)
        value = z3.ForAll([index], z3.Implies(z3.And([index >= 0, index < limit] + list(probe.facts[mark:])), held))
        status, model = self.prove(engine, list(end.facts), value)
        if status == VERDICT_VERIFIED and self._no_run_returns(engine, end):
            return Verdict(loop_id=f"{name}::pre", invariant=text, status=VERDICT_UNKNOWN,
                           detail=NO_RUN_DETAIL, scope="pre", origin="loop-check")
        return Verdict(
            loop_id=f"{name}::pre",
            invariant=text,
            status=status,
            detail="every successful call starts in a state where this holds"
            if status == VERDICT_VERIFIED
            else "a call can succeed without it" if status == VERDICT_REFUTED
            else "solver could not settle this",
            counterexample=self.counterexample(engine, model, engine.entry_symbols) if model is not None else {},
            assumptions=sorted(engine.assumptions),
            scope="pre",
            origin="loop-check",
        )

    def _counted_checks(self, loop: Dict[str, Any], root: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], bool]]:
        """
        Checks a loop over i from 0 to n makes on every pass, with i, n and whether the check holds as written.

        The loop is for (uint i = 0; i < n; ...) or for (uint i; i < n; ...)
        with i changed only by i++ or ++i, and the checks are the require(c)
        and if (c) revert statements of its body before any break, continue,
        return or change of i; a check that is a conjunction gives one check
        for each part. A local n set once, as in uint n = accounts.length - 1,
        stands for its value.
        """
        init = loop.get("initializationExpression") or {}
        condition = loop.get("condition") or {}
        declarations = init.get("declarations") or []
        start = init.get("initialValue")
        if (
            init.get("nodeType") != "VariableDeclarationStatement"
            or len(declarations) != 1
            or not declarations[0]
            or (start is not None and (start.get("nodeType") != "Literal" or str(start.get("value")) != "0"))
            or condition.get("nodeType") != "BinaryOperation"
            or condition.get("operator") != "<"
        ):
            return []
        counter = declarations[0]
        left = condition.get("leftExpression") or {}
        if left.get("nodeType") != "Identifier" or left.get("referencedDeclaration") != counter.get("id"):
            return []
        for n in walk(loop):
            if n.get("nodeType") == "Assignment" and (n.get("leftHandSide") or {}).get("referencedDeclaration") == counter["id"]:
                return []
            if n.get("nodeType") == "UnaryOperation" and n.get("operator") == "--" and (n.get("subExpression") or {}).get("referencedDeclaration") == counter["id"]:
                return []
        limit = condition.get("rightExpression") or {}
        if limit.get("nodeType") == "Identifier":
            ref = limit.get("referencedDeclaration")
            writes = [
                n for n in walk(root)
                if n.get("nodeType") == "Assignment" and (n.get("leftHandSide") or {}).get("referencedDeclaration") == ref
            ]
            for n in walk(root):
                parts = n.get("declarations") or []
                if n.get("nodeType") == "VariableDeclarationStatement" and len(parts) == 1 and parts[0] and parts[0].get("id") == ref:
                    if not writes and n.get("initialValue") is not None:
                        limit = n["initialValue"]
        body = loop.get("body") or {}
        statements = (body.get("statements") or []) if body.get("nodeType") == "Block" else [body]
        out = []
        for statement in statements:
            if any(n.get("nodeType") in ("Break", "Continue", "Return") for n in walk(statement)):
                break
            if any(
                n.get("nodeType") == "UnaryOperation" and (n.get("subExpression") or {}).get("referencedDeclaration") == counter["id"]
                for n in walk(statement)
            ):
                break
            call = statement.get("expression") or {}
            callee = call.get("expression") or {}
            if statement.get("nodeType") == "ExpressionStatement" and callee.get("name") == "require" and call.get("arguments"):
                if self.program.node(callee.get("referencedDeclaration")) is None:
                    out.extend((counter, limit, part, True) for part in _parts(call["arguments"][0], "&&"))
            elif statement.get("nodeType") == "IfStatement" and statement.get("falseBody") is None and _ends_in_revert(statement.get("trueBody")):
                out.extend((counter, limit, part, False) for part in _parts(statement.get("condition") or {}, "||"))
        return out

    def _written_before(self, body: Dict[str, Any], node: Dict[str, Any]) -> Optional[Set[Any]]:
        """State variables that the statements of a block before the one holding node may change; None if unknown."""
        def span(n: Dict[str, Any]) -> Tuple[int, int]:
            parts = str(n.get("src") or "").split(":")
            try:
                return int(parts[0]), int(parts[0]) + int(parts[1])
            except (IndexError, ValueError):
                return -1, -1

        start = span(node)[0]
        if start < 0:
            return None
        prior = [st for st in body.get("statements") or [] if 0 <= span(st)[1] <= start]
        if not prior:
            return set()
        return self._writes_within({"id": ("before", id(body), start), "body": {"nodeType": "Block", "statements": prior}})

    def _state_refs(self, node: Dict[str, Any]) -> Set[Any]:
        out: Set[Any] = set()
        for n in walk(node):
            ref = n.get("referencedDeclaration")
            decl = self.program.node(ref) if isinstance(ref, int) else None
            if decl is not None and decl.get("nodeType") == "VariableDeclaration" and decl.get("stateVariable"):
                out.add(ref)
        return out

    def _reads_within(self, fn: Dict[str, Any]) -> Optional[Set[Any]]:
        """State variables a function and the internal functions it calls refer to; None if unknown."""
        definitions = self._reachable(fn)
        if definitions is None:
            return None
        out: Set[Any] = set()
        for definition in definitions:
            for n in walk(definition.get("body") or {}):
                if n.get("nodeType") == "InlineAssembly" and _assembly_reads_storage(n):
                    return None
                ref = n.get("referencedDeclaration")
                decl = self.program.node(ref) if isinstance(ref, int) else None
                if decl is not None and decl.get("nodeType") == "VariableDeclaration" and decl.get("stateVariable"):
                    out.add(ref)
        return out

    def _writes_within(self, fn: Dict[str, Any]) -> Optional[Set[Any]]:
        """
        State variables a function and the internal functions it calls may change; None if unknown.

        A change made through a storage reference, or to a memory value
        passed in as an argument, cannot be traced to a variable of the
        caller, so either makes the answer unknown.
        """
        definitions = self._reachable(fn)
        if definitions is None:
            return None
        parameters = {
            p.get("id")
            for d in definitions
            for p in (d.get("parameters") or {}).get("parameters") or []
            if p.get("storageLocation") == "memory"
        }
        out: Set[Any] = set()
        for definition in definitions:
            for n in walk(definition.get("body") or {}):
                kind = n.get("nodeType")
                targets: List[Dict[str, Any]] = []
                if kind == "Assignment":
                    lhs = n.get("leftHandSide") or {}
                    targets = lhs.get("components") or [lhs]
                elif kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                    targets = [n.get("subExpression") or {}]
                elif kind == "FunctionCall":
                    callee = n.get("expression") or {}
                    if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in ("push", "pop"):
                        targets = [callee.get("expression") or {}]
                for target in targets:
                    if not target:
                        continue
                    root = _root_declaration(target)
                    decl = self.program.node(root) if isinstance(root, int) else None
                    if decl is None:
                        return None
                    if decl.get("stateVariable"):
                        out.add(root)
                    elif points_to_storage(decl) or (root in parameters and target.get("nodeType") != "Identifier"):
                        return None
        return out

    def _calls_out(self, fn: Dict[str, Any]) -> bool:
        """Whether a function, or an internal function it calls, may call another contract or change storage from assembly."""
        definitions = self._reachable(fn)
        if definitions is None:
            return True
        for definition in definitions:
            for n in walk(definition.get("body") or {}):
                kind = n.get("nodeType")
                if kind == "InlineAssembly":
                    if any(assembly_effects(n)):
                        return True
                    continue
                if kind != "FunctionCall" or n.get("kind") != "functionCall":
                    continue
                callee = n.get("expression") or {}
                decl = self.program.node(callee.get("referencedDeclaration"))
                if decl is None:
                    if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in (
                        "call", "delegatecall", "staticcall", "send", "transfer"
                    ):
                        return True
                    if callee.get("nodeType") == "FunctionCallOptions" or "external" in str(
                        (callee.get("typeDescriptions") or {}).get("typeString") or ""
                    ):
                        return True
                    continue
                if decl.get("nodeType") == "VariableDeclaration":
                    return True
                if decl.get("nodeType") != "FunctionDefinition":
                    continue
                owner = self.program.node(decl.get("scope"))
                if callee.get("nodeType") == "MemberAccess" and (owner or {}).get("contractKind") != "library":
                    return True
                if decl.get("body") is None and callee.get("nodeType") != "Identifier":
                    return True
        return False


def _expand_calls(text: str, name: str, params: List[str], body: str) -> str:
    """Replace each call name(args) in text by body with the arguments put in for the parameters."""
    out, i = [], 0
    pattern = re.compile(rf"(?<![\w.]){re.escape(name)}\(")
    while True:
        found = pattern.search(text, i)
        if not found:
            out.append(text[i:])
            break
        depth, j = 0, found.end() - 1
        while j < len(text):
            depth += text[j] == "("
            depth -= text[j] == ")"
            if depth == 0:
                break
            j += 1
        inner = text[found.end():j]
        args, level, start = [], 0, 0
        for k, ch in enumerate(inner):
            level += ch in "(["
            level -= ch in ")]"
            if ch == "," and level == 0:
                args.append(inner[start:k].strip())
                start = k + 1
        if inner.strip():
            args.append(inner[start:].strip())
        if j >= len(text) or len(args) != len(params) or not all(params):
            out.append(text[i:found.end()])
            i = found.end()
            continue
        value = body
        for param, arg in zip(params, args):
            arg = arg if re.fullmatch(r"[\w.\[\]()]+", arg) else f"({arg})"
            value = re.sub(rf"(?<![\w.]){re.escape(param)}(?!\w)", lambda _: arg, value)
        whole = found.start() == 0 and j == len(text) - 1
        simple = re.fullmatch(r"[\w.]+", value)
        out.append(text[i:found.start()])
        out.append(value if whole or simple else f"({value})")
        i = j + 1
    return "".join(out)


SAME_SIDES = re.compile(r"^\s*(.+?)\s*(==|<=|>=)\s*(.+?)\s*$", re.S)


def _same_sides(text: str) -> bool:
    """Whether a condition compares an expression with itself, as a reentrancy counter check read on entry does."""
    match = SAME_SIDES.match(text)
    return bool(match) and re.sub(r"\s+", "", match.group(1)) == re.sub(r"\s+", "", match.group(3))


ASSEMBLY_READS = re.compile(r"\b(sload|tload)\s*\(")


def _assembly_reads_storage(node: Dict[str, Any]) -> bool:
    """Whether an inline assembly block can read storage, as text before 0.6 and as a Yul tree later."""
    text = str(node.get("operations") or "")
    if text:
        return bool(ASSEMBLY_READS.search(text))
    return any(
        (n.get("functionName") or {}).get("name") in ("sload", "tload")
        for n in walk(node.get("AST") or {})
        if n.get("nodeType") == "YulFunctionCall"
    )


def _root_declaration(node: Dict[str, Any]) -> Optional[Any]:
    """The declaration an assignment target is rooted in, through indexing and member access."""
    while node and node.get("nodeType") in ("IndexAccess", "MemberAccess", "IndexRangeAccess"):
        node = node.get("baseExpression") or node.get("expression") or {}
    if node and node.get("nodeType") == "Identifier":
        return node.get("referencedDeclaration")
    return None


NEGATED = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}


def _parts(node: Dict[str, Any], operator: str) -> List[Dict[str, Any]]:
    """The operands of a chain of one logical operator, with the parentheses around them removed."""
    while node.get("nodeType") == "TupleExpression" and len(node.get("components") or []) == 1:
        node = node["components"][0] or {}
    if node.get("nodeType") == "BinaryOperation" and node.get("operator") == operator:
        return _parts(node.get("leftExpression") or {}, operator) + _parts(node.get("rightExpression") or {}, operator)
    return [node]


def _ends_in_revert(node: Optional[Dict[str, Any]]) -> bool:
    if not node:
        return False
    if node.get("nodeType") == "Block":
        statements = node.get("statements") or []
        return bool(statements) and _ends_in_revert(statements[-1])
    if node.get("nodeType") in ("RevertStatement", "Throw"):
        return True
    if node.get("nodeType") == "ExpressionStatement":
        call = node.get("expression") or {}
        callee = call.get("expression") or {}
        return call.get("nodeType") == "FunctionCall" and callee.get("nodeType") == "Identifier" and callee.get("name") == "revert"
    return False


def _negated_text(source: bytes, condition: Dict[str, Any]) -> str:
    if condition.get("nodeType") == "TupleExpression" and len(condition.get("components") or []) == 1:
        return _negated_text(source, condition["components"][0] or {})
    if condition.get("nodeType") == "UnaryOperation" and condition.get("operator") == "!":
        return _source_text(source, condition.get("subExpression") or {})
    if condition.get("nodeType") == "BinaryOperation" and condition.get("operator") in ("&&", "||"):
        left = _negated_text(source, condition.get("leftExpression") or {})
        right = _negated_text(source, condition.get("rightExpression") or {})
        joined = "||" if condition["operator"] == "&&" else "&&"
        if left and right and not left.startswith("!(") and not right.startswith("!("):
            parts = [f"({p})" if joined == "&&" and "||" in p else p for p in (left, right)]
            return f"{parts[0]} {joined} {parts[1]}"
    if condition.get("nodeType") == "BinaryOperation" and condition.get("operator") in NEGATED:
        left = _source_text(source, condition.get("leftExpression") or {})
        right = _source_text(source, condition.get("rightExpression") or {})
        if left and right:
            return f"{left} {NEGATED[condition['operator']]} {right}"
    inner = _source_text(source, condition)
    return f"!({inner})" if inner else ""


def _substitute(node: Any, mapping: Dict[int, Tuple[str, Dict[str, Any]]]) -> Any:
    """A copy of node with identifiers of the mapped parameters replaced by the arguments passed for them."""
    if not mapping:
        return node
    if isinstance(node, list):
        return [_substitute(x, mapping) for x in node]
    if not isinstance(node, dict):
        return node
    if node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in mapping:
        return mapping[node["referencedDeclaration"]][1]
    out = {k: _substitute(v, mapping) for k, v in node.items()}
    field = _struct_field(out)
    return field if field is not None else out


def _if_guards(root: Dict[str, Any]) -> Dict[Any, List[Optional[Dict[str, Any]]]]:
    """
    For each node inside an if statement, the conditions of the branches it is in.

    A node in a true branch has that branch's condition; a node in an else
    branch has None, since only the plain condition of a branch is used.
    """
    out: Dict[Any, List[Optional[Dict[str, Any]]]] = {}

    def visit(node: Any, guards: List[Optional[Dict[str, Any]]]) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item, guards)
            return
        if not isinstance(node, dict):
            return
        if node.get("nodeType") == "IfStatement":
            if guards and "id" in node:
                out[node["id"]] = guards
            visit(node.get("condition"), guards)
            visit(node.get("trueBody"), guards + [node.get("condition") or {}])
            if node.get("falseBody") is not None:
                visit(node.get("falseBody"), guards + [None])
            return
        if guards and "id" in node:
            out[node["id"]] = guards
        for key, value in node.items():
            if key not in ("typeDescriptions", "_rename"):
                visit(value, guards)

    visit(root, [])
    return out


def _struct_field(node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The argument given for a field, when node reads that field of a struct built with named fields."""
    if node.get("nodeType") != "MemberAccess":
        return None
    base = node.get("expression") or {}
    if base.get("nodeType") != "FunctionCall" or base.get("kind") != "structConstructorCall":
        return None
    names = base.get("names") or []
    arguments = base.get("arguments") or []
    if len(names) != len(arguments) or node.get("memberName") not in names:
        return None
    return arguments[names.index(node.get("memberName"))]


def _bound(node: Dict[str, Any], mapping: Dict[int, Tuple[str, Dict[str, Any]]]) -> Dict[str, Any]:
    """node with mapped identifiers replaced, carrying the renames that give its text."""
    base = node.get("expression") or {}
    if node.get("nodeType") == "MemberAccess" and base.get("nodeType") == "Identifier" and base.get("referencedDeclaration") in mapping:
        built = mapping[base["referencedDeclaration"]][1]
        field = _struct_field({**node, "expression": built})
        if field is not None:
            if isinstance(built, dict) and built.get("_rename") and isinstance(field, dict) and not field.get("_rename"):
                field = {**field, "_rename": built["_rename"]}
            return field
    value = _substitute(node, mapping)
    renames = _renames(node, mapping)
    if renames and isinstance(value, dict):
        value = dict(value)
        value["_rename"] = renames
    return value


def _renames(node: Dict[str, Any], mapping: Dict[int, Tuple[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for n in walk(node):
        if n.get("nodeType") == "Identifier" and n.get("referencedDeclaration") in mapping:
            name, argument = mapping[n["referencedDeclaration"]]
            if name:
                out[name] = argument
    return out


def _apply_renames(source: bytes, text: str, renames: Dict[str, Dict[str, Any]]) -> str:
    if not renames or not text:
        return text
    replacement = {}
    for name, argument in renames.items():
        inner = _source_text(source, argument)
        inner = _apply_renames(source, inner, argument.get("_rename") or {}) if isinstance(argument, dict) else inner
        if not inner:
            return ""
        replacement[name] = inner if re.fullmatch(r"[\w.\[\]()]+", inner) else f"({inner})"
    pattern = re.compile(r"(?<![\w.])(" + "|".join(re.escape(n) for n in replacement) + r")(?!\w)")
    return pattern.sub(lambda m: replacement[m.group(1)], text)


def _negation(condition: Dict[str, Any]) -> Dict[str, Any]:
    """The condition that if (c) revert requires, as an expression with its own text."""
    return {
        "nodeType": "UnaryOperation",
        "operator": "!",
        "prefix": True,
        "subExpression": condition,
        "typeDescriptions": {"typeString": "bool", "typeIdentifier": "t_bool"},
        "_negates": condition,
    }


BLOCK_CHOICES = ("blockhash", "block.coinbase", "block.difficulty", "block.prevrandao", "block.gaslimit")


@dataclass(frozen=True)
class _Call:
    """A call waiting to be included in a block: function, sender, ether sent and the state holding its arguments."""

    function: Dict[str, Any]
    sender: Any
    value: Any
    arguments: State


def _settled(assume: Sequence[str], check: Callable[[Sequence[str]], List[Verdict]]) -> List[Verdict]:
    """
    Run a check with the established invariants that use no quantifier, then again with all of them where unsettled.

    Quantified invariants, such as the distinctness of array elements,
    rarely matter to these checks but can make a query time out. A
    verdict that holds with fewer invariants assumed also holds with all
    of them; a counterexample found with fewer is reported as it is, as it
    still satisfies every invariant without a quantifier.
    """
    plain = [a for a in assume if "\\forall" not in a and "\\exists" not in a]
    found = check(plain)
    if len(plain) == len(assume) or all(v.status in (VERDICT_REFUTED, VERDICT_VERIFIED) for v in found):
        return found
    again = {(v.loop_id, v.invariant): v for v in check(assume)}
    return [v if v.status in (VERDICT_REFUTED, VERDICT_VERIFIED) else again.get((v.loop_id, v.invariant), v)
            for v in found]


def _is_msg_value(node: Optional[Dict[str, Any]]) -> bool:
    node = node or {}
    base = node.get("expression") or {}
    return node.get("nodeType") == "MemberAccess" and node.get("memberName") == "value" \
        and base.get("nodeType") == "Identifier" and base.get("name") == "msg"


def _credited_with_value(node: Dict[str, Any]) -> Optional[int]:
    """The state mapping an assignment M[k] += msg.value or M[k] = M[k] + msg.value credits."""
    if node.get("nodeType") != "Assignment":
        return None
    left = node.get("leftHandSide") or {}
    right = node.get("rightHandSide") or {}
    if left.get("nodeType") != "IndexAccess":
        return None
    base = left.get("baseExpression") or {}
    if base.get("nodeType") != "Identifier":
        return None
    if node.get("operator") == "+=" and _is_msg_value(right):
        return base.get("referencedDeclaration")
    if node.get("operator") == "=" and right.get("nodeType") == "BinaryOperation" and right.get("operator") == "+":
        sides = (right.get("leftExpression"), right.get("rightExpression"))
        if any(_is_msg_value(side) for side in sides):
            return base.get("referencedDeclaration")
    return None


def _without_totals(value: Any) -> Any:
    if isinstance(value, (Arr, Map)):
        return replace(value, total=None)
    if isinstance(value, Struct):
        return Struct(value.type, tuple((name, _without_totals(item)) for name, item in value.fields))
    return value


class _BlockRun:
    """One copy of a run in which the chosen block values and the join guards get names of their own."""

    def __init__(self, index: int, symbols: List[Any], joins: List[Any], hashes: Optional[Any]) -> None:
        self.renamed = {c.get_id(): z3.Const(f"{c}_run{index}", c.sort()) for c in symbols}
        self.pairs = [(c, self.renamed[c.get_id()]) for c in symbols]
        self.pairs += [(g, z3.Bool(f"{g}_run{index}")) for g in joins]
        self.hashes = hashes
        self.other = z3.Function(f"blockhash_run{index}", *[hashes.domain(i) for i in range(hashes.arity())],
                                 hashes.range()) if hashes is not None else None

    def copy(self, formula: Any) -> Any:
        if self.pairs:
            formula = z3.substitute(formula, *self.pairs)
        if self.hashes is not None:
            formula = z3.substitute_funs(formula, (self.hashes, self.other(z3.Var(0, self.hashes.domain(0)))))
        return formula


def _named(values: Sequence[str]) -> str:
    names = ["block hashes" if v == "blockhash" else v for v in values]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _global_base(symbol: Any) -> str:
    return str(symbol).split("__")[0]


def _constants(expr: Any) -> List[Any]:
    """The uninterpreted constants in a formula."""
    seen: Set[int] = set()
    out: List[Any] = []
    stack = [expr]
    while stack:
        item = stack.pop()
        if item.get_id() in seen:
            continue
        seen.add(item.get_id())
        if z3.is_const(item) and item.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            out.append(item)
            continue
        stack.extend(item.children())
    return out


PAYMENTS = ("send", "transfer", "call")


def _offset(node: Dict[str, Any]) -> Optional[int]:
    src = node.get("src")
    return int(str(src).split(":")[0]) if src else None


def _unconverted(node: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    while isinstance(node, dict) and node.get("nodeType") == "FunctionCall" and node.get("kind") == "typeConversion" \
            and node.get("arguments"):
        node = node["arguments"][0]
    return node


def _is_sender(node: Optional[Dict[str, Any]]) -> bool:
    node = _unconverted(node)
    if not isinstance(node, dict) or node.get("nodeType") != "MemberAccess":
        return False
    base = node.get("expression") or {}
    return (base.get("name"), node.get("memberName")) in (("msg", "sender"), ("tx", "origin"))


def _receiver(call: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The address a send, transfer or low-level call goes to, or None for any other call."""
    callee = call.get("expression") or {}
    if callee.get("nodeType") == "FunctionCallOptions":
        callee = callee.get("expression") or {}
    while callee.get("nodeType") == "FunctionCall" and is_legacy_option(callee):
        callee = (callee.get("expression") or {}).get("expression") or {}
    if callee.get("nodeType") != "MemberAccess" or callee.get("memberName") not in PAYMENTS:
        return None
    base = callee.get("expression") or {}
    if not type_string_of(base).startswith("address"):
        return None
    return base


Loops = Tuple[Dict[str, Any], ...]


def _calls_with_loops(node: Any, loops: Loops) -> Iterable[Tuple[Dict[str, Any], Loops]]:
    if isinstance(node, list):
        for item in node:
            yield from _calls_with_loops(item, loops)
        return
    if not isinstance(node, dict):
        return
    if node.get("nodeType") == "FunctionCall":
        yield node, loops
    inner = loops + (node,) if node.get("nodeType") in LOOP_KINDS else loops
    for value in node.values():
        if isinstance(value, (dict, list)):
            yield from _calls_with_loops(value, inner)


def _loop_variables(loop: Dict[str, Any]) -> Set[int]:
    """Variables a loop steps: those it increments, decrements or assigns."""
    out: Set[int] = set()
    for node in walk(loop):
        if node.get("nodeType") == "UnaryOperation" and node.get("operator") in ("++", "--"):
            target = node.get("subExpression") or {}
        elif node.get("nodeType") == "Assignment":
            target = node.get("leftHandSide") or {}
        else:
            continue
        if target.get("nodeType") == "Identifier" and target.get("referencedDeclaration") is not None:
            out.add(target["referencedDeclaration"])
    return out


def _indexed_by(node: Optional[Dict[str, Any]], variables: Set[int]) -> bool:
    node = _unconverted(node)
    while isinstance(node, dict) and node.get("nodeType") in ("IndexAccess", "MemberAccess"):
        if node.get("nodeType") == "IndexAccess":
            index = node.get("indexExpression")
            names = (n.get("referencedDeclaration") for n in walk(index or {}) if n.get("nodeType") == "Identifier")
            if any(name in variables for name in names):
                return True
            node = node.get("baseExpression")
        else:
            node = node.get("expression")
    return False


def _source_text(source: bytes, node: Dict[str, Any]) -> str:
    try:
        start, length = (int(x) for x in str(node.get("src") or "").split(":")[:2])
    except ValueError:
        return ""
    return re.sub(r"\s+", " ", source[start:start + length].decode("utf-8", errors="replace")).strip()


def _field(relation: Any, name: str) -> str:
    if isinstance(relation, dict):
        return str(relation.get(name) or "")
    return str(getattr(relation, name, "") or "")


def load_program(path: str) -> Program:
    from .solast import compile_units

    if path.endswith(".json"):
        return Program(load_units(path))
    return Program(compile_units(path))


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import json
    from pathlib import Path

    ap = argparse.ArgumentParser(description="Check invariants against the source of a Solidity contract.")
    ap.add_argument("source", help="a .sol file, or the JSON printed by solc --ast-compact-json")
    ap.add_argument("--name", help="contract to check; defaults to the file name")
    ap.add_argument("--loop", nargs=2, action="append", default=[], metavar=("FUNCTION", "EXPR"))
    ap.add_argument("--exit", nargs=2, action="append", default=[], metavar=("FUNCTION", "EXPR"))
    ap.add_argument("--contract", action="append", default=[], metavar="EXPR")
    ap.add_argument("--pre", nargs=2, action="append", default=[], metavar=("FUNCTION", "EXPR"))
    ap.add_argument("--post", nargs=2, action="append", default=[], metavar=("FUNCTION", "EXPR"))
    ap.add_argument("--unchecked", action="store_true", help="arithmetic wraps, as before Solidity 0.8")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_MS, help="solver timeout per query in ms")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    name = args.name or Path(args.source).stem.replace("ast_", "")
    verifier = SourceVerifier(load_program(args.source), name, checked=not args.unchecked, timeout_ms=args.timeout)

    relations: Dict[str, List[Dict[str, str]]] = {}
    for fn, expr in args.loop:
        relations.setdefault(fn, []).append({"expr": expr, "scope": "loop"})
    for fn, expr in args.exit:
        relations.setdefault(fn, []).append({"expr": expr, "scope": "post"})
    pre: Dict[str, List[str]] = {}
    post: Dict[str, List[str]] = {}
    for fn, expr in args.pre:
        pre.setdefault(fn, []).append(expr)
    for fn, expr in args.post:
        post.setdefault(fn, []).append(expr)

    verdicts: List[Verdict] = []
    if relations:
        verdicts.extend(verifier.verify_loops(relations))
    if args.contract:
        verdicts.extend(verifier.verify_contract_invariants(args.contract))
    if pre or post:
        verdicts.extend(verifier.verify_function_conditions(pre, post, verifier.contract_invariants))

    if args.json:
        print(json.dumps([v.to_dict() for v in verdicts], indent=2))
    else:
        for v in verdicts:
            print(f"{v.status:12s} {v.loop_id:40s} {v.invariant}")
            print(f"{'':12s} {v.detail}")
            if v.counterexample:
                print(f"{'':12s} counterexample: {v.counterexample}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
