from __future__ import annotations

import hashlib
import itertools
import re
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import z3

from .solast import Program, walk

UINT256_MAX = (1 << 256) - 1
MAX_ARRAY_LENGTH = (1 << 64) - 1
INT_KINDS = {"uint", "int", "address", "bytes", "enum", "contract"}
UNITS = {
    None: 1,
    "wei": 1,
    "gwei": 10**9,
    "szabo": 10**12,
    "finney": 10**15,
    "ether": 10**18,
    "seconds": 1,
    "minutes": 60,
    "hours": 3600,
    "days": 86400,
    "weeks": 604800,
    "years": 31536000,
}
GLOBAL_TYPES = {
    "msg.sender": "address",
    "msg.value": "uint256",
    "msg.sig": "bytes4",
    "tx.origin": "address",
    "tx.gasprice": "uint256",
    "block.timestamp": "uint256",
    "block.number": "uint256",
    "block.coinbase": "address",
    "block.difficulty": "uint256",
    "block.prevrandao": "uint256",
    "block.chainid": "uint256",
    "block.basefee": "uint256",
    "block.blobbasefee": "uint256",
    "block.gaslimit": "uint256",
}
LEGACY_BUILTINS = {"sha3", "suicide", "callcode"}
TRANSFER_ASSUMPTION = (
    "transfer and send forward 2300 gas, which is not enough to re-enter and "
    "write storage, so they are not treated as re-entrant"
)


class Unsupported(Exception):
    pass


MEMORY: Dict[str, Any] = {"limit_mb": None, "steps": 0}


def set_memory_limit(limit_mb: Optional[int]) -> None:
    """Stop symbolic execution and solving once the process holds this much memory."""
    MEMORY["limit_mb"] = limit_mb or None


def resident_mb() -> float:
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        import os
        return pages * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, IndexError):
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def over_memory() -> bool:
    return MEMORY["limit_mb"] is not None and resident_mb() > MEMORY["limit_mb"]


@dataclass(frozen=True)
class SType:
    kind: str
    bits: int = 256
    key: Optional["SType"] = None
    value: Optional["SType"] = None
    length: Optional[int] = None
    name: str = ""
    fields: Tuple[Tuple[str, "SType"], ...] = ()

    @property
    def is_int(self) -> bool:
        return self.kind in INT_KINDS

    @property
    def is_scalar(self) -> bool:
        return self.kind in INT_KINDS or self.kind == "bool"

    @property
    def signed(self) -> bool:
        return self.kind == "int"

    @property
    def unsigned(self) -> bool:
        return self.kind in INT_KINDS and self.kind != "int"

    def bounds(self) -> Tuple[int, int]:
        if self.kind == "int":
            half = 1 << (self.bits - 1)
            return -half, half - 1
        if self.kind == "enum":
            return 0, max((self.length or 256) - 1, 0)
        return 0, (1 << self.bits) - 1


BOOL = SType("bool")
UINT256 = SType("uint")
ADDRESS = SType("address", 160)
BYTE = SType("uint", 8)
DYNAMIC_BYTES = SType("array", value=BYTE, name="bytes")


@dataclass(frozen=True)
class Struct:
    type: SType
    fields: Tuple[Tuple[str, Any], ...]

    def get(self, name: str) -> Any:
        for field_name, value in self.fields:
            if field_name == name:
                return value
        raise Unsupported(f"struct {self.type.name} has no field {name}")

    def put(self, name: str, value: Any) -> "Struct":
        return Struct(self.type, tuple((n, value if n == name else v) for n, v in self.fields))


@dataclass(frozen=True)
class Arr:
    type: SType
    length: Any
    elem: Any
    total: Any = None


@dataclass(frozen=True)
class Map:
    type: SType
    elem: Any
    total: Any = None


@dataclass(frozen=True)
class Ref:
    root: Tuple[Any, ...]
    path: Tuple[Tuple[Any, ...], ...] = ()

    def extend(self, step: Tuple[Any, ...]) -> "Ref":
        return Ref(self.root, self.path + (step,))


@dataclass(frozen=True)
class Payment:
    """A call that sends ether or runs code at another account, as seen on one path."""

    ok: Any
    recipient: Any
    sender: Any
    amount: Any
    reached: Tuple[Any, ...]
    in_loop: bool


def at_least(value: Any, bound: int) -> Any:
    if z3.is_bv(value):
        return z3.UGE(value, z3.BitVecVal(bound, value.size()))
    return value >= bound


def conj(items) -> Any:
    items = [i for i in items if not z3.is_true(i)]
    if not items:
        return z3.BoolVal(True)
    if len(items) == 1:
        return items[0]
    return z3.And(*items)


def disj(items) -> Any:
    items = list(items)
    if not items:
        return z3.BoolVal(False)
    if len(items) == 1:
        return items[0]
    return z3.Or(*items)


def column_sort(base: Any, depth: int) -> Any:
    for _ in range(depth):
        base = z3.ArraySort(z3.IntSort(), base)
    return base


def const_column(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = z3.K(z3.IntSort(), value)
    return value


def int_leaf(t: Optional[SType]) -> bool:
    return t is not None and t.is_int


def select(value: Any, key: Any) -> Any:
    if isinstance(value, Struct):
        return Struct(value.type, tuple((n, select(v, key)) for n, v in value.fields))
    if isinstance(value, Arr):
        length = value.length if value.type.length is not None else z3.Select(value.length, key)
        return Arr(value.type, length, select(value.elem, key))
    if isinstance(value, Map):
        return Map(value.type, select(value.elem, key))
    return z3.Select(value, key)


def store(value: Any, key: Any, new: Any) -> Any:
    if isinstance(value, Struct):
        return Struct(
            value.type,
            tuple((n, store(v, key, new.get(n))) for n, v in value.fields),
        )
    if isinstance(value, Arr):
        length = value.length if value.type.length is not None else z3.Store(value.length, key, new.length)
        return Arr(value.type, length, store(value.elem, key, new.elem))
    if isinstance(value, Map):
        return Map(value.type, store(value.elem, key, new.elem))
    return z3.Store(value, key, new)


def element(container: Any, key: Any) -> Any:
    if isinstance(container, (Arr, Map)):
        return select(container.elem, key)
    raise Unsupported("indexing a value that is not an array or mapping")


def with_element(container: Any, key: Any, new: Any) -> Any:
    old = element(container, key)
    total = None
    if container.total is not None and z3.is_expr(old) and z3.is_int(old):
        total = container.total - old + new
    return replace(container, elem=store(container.elem, key, new), total=total)


def to_int(value: Any) -> Any:
    if z3.is_expr(value) and z3.is_bool(value):
        return z3.If(value, z3.IntVal(1), z3.IntVal(0))
    if isinstance(value, bool):
        return z3.IntVal(int(value))
    if isinstance(value, int):
        return z3.IntVal(value)
    if z3.is_expr(value) and z3.is_int(value):
        return value
    raise Unsupported("expected an integer value")


def to_bool(value: Any) -> Any:
    if isinstance(value, bool):
        return z3.BoolVal(value)
    if z3.is_expr(value) and z3.is_bool(value):
        return value
    if z3.is_expr(value) and z3.is_int(value):
        return value != 0
    raise Unsupported("expected a boolean value")


def same(a: Any, b: Any) -> bool:
    if a is b:
        return True
    if isinstance(a, (str, int)) or isinstance(b, (str, int)):
        return type(a) is type(b) and a == b
    if z3.is_expr(a) and z3.is_expr(b):
        return a.eq(b)
    if isinstance(a, Ref) and isinstance(b, Ref):
        return a.root == b.root and len(a.path) == len(b.path) and all(
            x[0] == y[0] and same(x[1], y[1]) if len(x) > 1 else x[0] == y[0]
            for x, y in zip(a.path, b.path)
        )
    if isinstance(a, tuple) and isinstance(b, tuple):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, Struct) and isinstance(b, Struct):
        return all(same(x[1], y[1]) for x, y in zip(a.fields, b.fields))
    if isinstance(a, Arr) and isinstance(b, Arr):
        return same(a.length, b.length) and same(a.elem, b.elem) and same(a.total, b.total)
    if isinstance(a, Map) and isinstance(b, Map):
        return same(a.elem, b.elem) and same(a.total, b.total)
    return a is None and b is None


def _literal_key(node: Dict[str, Any]) -> Any:
    """A fixed number standing for a string or hex literal, so equal literals hash equally."""
    if node.get("nodeType") != "Literal" or node.get("kind") not in ("string", "hexString", "unicodeString"):
        return None
    raw = str(node.get("hexValue") or node.get("value") or "")
    return z3.IntVal(int.from_bytes(hashlib.sha256(raw.encode()).digest(), "big"))


def _no_effects(expr: Optional[Dict[str, Any]]) -> bool:
    if not expr:
        return False
    for n in walk(expr):
        kind = n.get("nodeType")
        if kind == "Assignment":
            return False
        if kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
            return False
        if kind == "FunctionCall" and n.get("kind") != "typeConversion":
            return False
    return True


def _search_shape(s: Dict[str, Any]) -> Optional[Tuple[int, Dict[str, Any], Dict[str, Any], Dict[str, Any]]]:
    """The index, bound, match condition and matching branch of a scan loop, or None."""
    init = s.get("initializationExpression") or {}
    index_id = None
    if init.get("nodeType") == "VariableDeclarationStatement" and len(init.get("declarations") or []) == 1:
        decl = (init.get("declarations") or [None])[0]
        if decl and isinstance(decl.get("id"), int) and _no_effects(init.get("initialValue")):
            index_id = decl["id"]
    elif init.get("nodeType") == "ExpressionStatement":
        assign = init.get("expression") or {}
        lhs = assign.get("leftHandSide") or {}
        if assign.get("nodeType") == "Assignment" and assign.get("operator") == "=" and lhs.get("nodeType") == "Identifier":
            if _no_effects(assign.get("rightHandSide")):
                index_id = lhs.get("referencedDeclaration")
    if not isinstance(index_id, int):
        return None
    guard = s.get("condition") or {}
    left = guard.get("leftExpression") or {}
    if guard.get("nodeType") != "BinaryOperation" or guard.get("operator") != "<":
        return None
    if left.get("nodeType") != "Identifier" or left.get("referencedDeclaration") != index_id:
        return None
    bound = guard.get("rightExpression") or {}
    if not _no_effects(bound) or any(
        n.get("nodeType") == "Identifier" and n.get("referencedDeclaration") == index_id for n in walk(bound)
    ):
        return None
    step = (s.get("loopExpression") or {}).get("expression") or {}
    target = step.get("subExpression") if step.get("nodeType") == "UnaryOperation" else step.get("leftHandSide")
    increments = (step.get("nodeType") == "UnaryOperation" and step.get("operator") == "++") or (
        step.get("nodeType") == "Assignment"
        and step.get("operator") == "+="
        and (step.get("rightHandSide") or {}).get("value") == "1"
    )
    if not increments or (target or {}).get("referencedDeclaration") != index_id:
        return None
    body = s.get("body") or {}
    statements = body.get("statements") if body.get("nodeType") == "Block" else [body]
    if not statements or len(statements) != 1 or (statements[0] or {}).get("nodeType") != "IfStatement":
        return None
    branch_if = statements[0]
    if branch_if.get("falseBody") or not _no_effects(branch_if.get("condition")):
        return None
    branch = branch_if.get("trueBody") or {}
    inner = branch.get("statements") if branch.get("nodeType") == "Block" else [branch]
    if not inner or (inner[-1] or {}).get("nodeType") != "Break":
        return None
    for statement in inner[:-1]:
        for n in walk(statement):
            if n.get("nodeType") in ("Break", "Continue"):
                return None
    return index_id, bound, branch_if["condition"], branch


def ite(cond: Any, a: Any, b: Any) -> Any:
    if same(a, b):
        return a
    if isinstance(a, Ref) or isinstance(b, Ref):
        raise Unsupported("a reference points to different locations on two paths")
    if isinstance(a, tuple) and isinstance(b, tuple):
        return tuple(ite(cond, x, y) for x, y in zip(a, b))
    if isinstance(a, Struct) and isinstance(b, Struct):
        return Struct(a.type, tuple((n, ite(cond, x, y)) for (n, x), (_, y) in zip(a.fields, b.fields)))
    if isinstance(a, Arr) and isinstance(b, Arr):
        total = None
        if a.total is not None and b.total is not None:
            total = ite(cond, a.total, b.total)
        return Arr(a.type, ite(cond, a.length, b.length), ite(cond, a.elem, b.elem), total)
    if isinstance(a, Map) and isinstance(b, Map):
        total = None
        if a.total is not None and b.total is not None:
            total = ite(cond, a.total, b.total)
        return Map(a.type, ite(cond, a.elem, b.elem), total)
    if z3.is_expr(a) and z3.is_expr(b):
        if a.sort() != b.sort():
            raise Unsupported("values of different sorts meet at a join point")
        return z3.If(cond, a, b)
    if a is None or b is None:
        return a if b is None else b
    raise Unsupported("cannot merge these values")


class State:
    """One symbolic program state: the facts on the path and the store."""

    __slots__ = ("facts", "vars")

    def __init__(self, facts: Tuple[Any, ...] = (), store_: Optional[Dict[Any, Any]] = None) -> None:
        self.facts = facts
        self.vars: Dict[Any, Any] = dict(store_ or {})

    def copy(self) -> "State":
        return State(self.facts, self.vars)

    @property
    def pc(self) -> Any:
        return conj(self.facts)

    @property
    def dead(self) -> bool:
        return any(z3.is_false(f) for f in self.facts[-1:])

    def assume(self, cond: Any) -> None:
        cond = to_bool(cond)
        if z3.is_true(cond):
            return
        if z3.is_false(cond):
            self.facts = self.facts + (z3.BoolVal(False),)
            return
        self.facts = self.facts + (cond,)

    def become(self, other: "State") -> None:
        self.facts = other.facts
        self.vars = other.vars


@dataclass
class Flow:
    normal: Optional[State] = None
    returned: Optional[State] = None
    broke: Optional[State] = None
    continued: Optional[State] = None


@dataclass(frozen=True)
class Frame:
    function: Dict[str, Any]
    contract: Dict[str, Any]
    depth: int = 0
    unchecked: bool = False
    stack: Tuple[int, ...] = ()
    placeholder: Optional[Callable[[State], Flow]] = None


def type_bounds(node: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """The least and greatest values of type(T) for an integer type T."""
    callee = node.get("expression") or {}
    arguments = node.get("arguments") or []
    if node.get("nodeType") != "FunctionCall" or callee.get("name") != "type" or len(arguments) != 1:
        return None
    name = str(((arguments[0].get("typeName") or {}).get("name")) or arguments[0].get("name") or "")
    found = re.fullmatch(r"(u?)int(\d*)", name)
    if not found:
        return None
    bits = int(found.group(2) or 256)
    if found.group(1):
        return 0, 2**bits - 1
    return -(2 ** (bits - 1)), 2 ** (bits - 1) - 1


def fixed_bytes_literal(decl: Dict[str, Any]) -> Optional[int]:
    """The value of a bytesN constant given as a string or hex literal, left aligned as Solidity stores it."""
    found = re.fullmatch(r"bytes(\d+)", type_string(decl.get("typeName")) or str(decl.get("typeName", {}).get("name") or ""))
    literal = decl.get("value") or {}
    if not found or literal.get("nodeType") != "Literal" or literal.get("hexValue") is None:
        return None
    size, text = int(found.group(1)), str(literal["hexValue"])
    if len(text) > 2 * size:
        return None
    return int(text or "0", 16) << (8 * (size - len(text) // 2))


def is_constant_decl(decl: Dict[str, Any]) -> bool:
    """Whether a declaration is a compile-time constant, in a contract, a library or at file level."""
    return decl.get("nodeType") == "VariableDeclaration" and (bool(decl.get("constant")) or decl.get("mutability") == "constant")


def type_string(node: Optional[Dict[str, Any]]) -> str:
    if not node:
        return ""
    return str((node.get("typeDescriptions") or {}).get("typeString") or "")


ASSEMBLY_STORAGE = re.compile(r"\b(sstore|callcode|delegatecall|selfdestruct|suicide|tstore)\s*\(")
ASSEMBLY_CALLS = re.compile(r"\b(call|create|create2)\s*\(")
STORAGE_OPCODES = {"sstore", "callcode", "delegatecall", "selfdestruct", "tstore"}
CALL_OPCODES = {"call", "create", "create2"}


def assembly_effects(node: Dict[str, Any]) -> Tuple[bool, bool]:
    """
    Whether an inline assembly block can write storage itself, and whether it can call out.

    Before 0.6 the block is kept as text, later as a Yul tree; both are
    searched. sstore, delegatecall and callcode change this contract's
    storage directly. call and create run other code, which can change it
    only by calling back into the contract, as after a Solidity external call.
    """
    text = str(node.get("operations") or "")
    if text:
        return bool(ASSEMBLY_STORAGE.search(text)), bool(ASSEMBLY_CALLS.search(text))
    names = {
        str((n.get("functionName") or {}).get("name") or "")
        for n in walk(node.get("AST") or {})
        if n.get("nodeType") == "YulFunctionCall"
    }
    return bool(names & STORAGE_OPCODES), bool(names & CALL_OPCODES)


def points_to_storage(decl: Dict[str, Any]) -> bool:
    """
    Whether a local variable is a reference into storage.

    Before 0.5 a local of struct, array or mapping type declared without a
    location, including every one declared with var, was a storage pointer.
    """
    if decl.get("storageLocation") == "storage":
        return True
    if decl.get("storageLocation") != "default" or decl.get("stateVariable"):
        return False
    identifier = str((decl.get("typeDescriptions") or {}).get("typeIdentifier") or "")
    return identifier.endswith("_storage_ptr") or type_string(decl).endswith(" storage pointer")


def is_legacy_option(call: Dict[str, Any]) -> bool:
    """
    Whether a call sets a call option the way Solidity before 0.6.2 did.

    There, x.call.value(v)(data) and f.gas(g)() pass value and gas by calling
    a member of the function itself, which is an inner FunctionCall whose
    callee is the member .value or .gas of an expression of function type.
    """
    setter = call.get("expression") or {}
    if setter.get("nodeType") != "MemberAccess" or setter.get("memberName") not in ("value", "gas"):
        return False
    return type_string(setter.get("expression")).startswith("function ")


def is_reference_type(ts: str) -> bool:
    ts = ts.strip()
    if ts.startswith("mapping(") or ts.startswith("struct ") or "[" in ts:
        return True
    return bool(re.match(r"^(string|bytes)( |$)", ts))


def literal_int(node: Dict[str, Any]) -> Optional[int]:
    raw = node.get("value")
    if raw is None:
        return None
    text = str(raw).replace("_", "")
    try:
        if text.lower().startswith("0x"):
            number = Fraction(int(text, 16))
        else:
            number = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None
    number *= UNITS.get(node.get("subdenomination"), 1)
    if number.denominator != 1:
        return None
    return int(number)


def scalar_type(ts: str) -> Optional[SType]:
    ts = ts.strip()
    for suffix in (" storage ref", " storage pointer", " memory", " calldata", " storage"):
        if ts.endswith(suffix):
            ts = ts[: -len(suffix)]
    if ts == "bool":
        return BOOL
    if "[" in ts or ts.startswith("mapping"):
        return None
    if ts in ("address", "address payable"):
        return ADDRESS
    match = re.fullmatch(r"(u?int)(\d*)", ts)
    if match:
        return SType("uint" if match.group(1) == "uint" else "int", int(match.group(2) or 256))
    match = re.fullmatch(r"bytes(\d+)", ts)
    if match:
        return SType("bytes", 8 * int(match.group(1)))
    if ts.startswith("contract ") or ts.startswith("type(contract"):
        return SType("contract", 160, name=ts.split()[-1])
    return None


def sdiv(a: Any, b: Any) -> Any:
    magnitude = z3.If(a >= 0, a, -a) / z3.If(b >= 0, b, -b)
    return z3.If((a >= 0) == (b >= 0), magnitude, -magnitude)


def wrap(value: Any, t: SType) -> Any:
    if t.signed:
        half = 1 << (t.bits - 1)
        return ((value + half) % (1 << t.bits)) - half
    return value % (1 << t.bits)


ADDRESS_GLOBALS = ("msg.sender", "tx.origin", "block.coinbase")
MAX_REENTRY_TARGETS = 16
REENTRANCY_GUARDS = {"nonReentrant", "nonReentrantView"}
REALISTIC_BOUND = 1 << 128
DESTROYED = ("g", "destroyed")
PAID = ("g", "paid")
SIGNED_TYPE = re.compile(r"(?<!u)\bint\d*\b")
WRAPPING_OPS = ("+", "-", "*")
CALL_CONTEXT = (("g", "msg.sender"), ("g", "msg.value"))

ARITHMETIC_MODES = ("bv", "int")
BITVECTOR_OPS = ("+", "-", "*", "/", "%", "<<", ">>", "&", "|", "^")
BIT_LEVEL_OPS = ("<<", ">>", "&", "|", "^")


SAFE_MATH_FORMS = {
    "let C=(A+B);require((C>=A));return C": "+",
    "C=(A+B);require((C>=A));return C": "+",
    "C=(A+B);require((C>=A))": "+",
    "let C=(A+B);require((C>=B));return C": "+",
    "require((B<=A));let C=(A-B);return C": "-",
    "require((B<=A));C=(A-B);return C": "-",
    "require((B<=A));C=(A-B)": "-",
    "require((B<=A));return (A-B)": "-",
    "if((A==0)){return 0};let C=(A*B);require(((C/A)==B));return C": "*",
    "if((A==0)){return 0};C=(A*B);require(((C/A)==B));return C": "*",
    "if((A==0)){return 0};C=(A*B);require(((C/A)==B))": "*",
    "require((B>0));let C=(A/B);return C": "/",
    "require((B>0));C=(A/B);return C": "/",
    "require((B>0));C=(A/B)": "/",
    "require((B>0));return (A/B)": "/",
    "require((B!=0));return (A%B)": "%",
}


def _with_locals(node: Dict[str, Any], defined: Dict[Any, Dict[str, Any]]) -> Dict[str, Any]:
    """A copy of an expression with each local in defined replaced by the expression it was set to."""
    if not defined:
        return node
    if node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in defined:
        return defined[node["referencedDeclaration"]]
    out = {}
    for key, value in node.items():
        if isinstance(value, dict):
            out[key] = _with_locals(value, defined)
        elif isinstance(value, list):
            out[key] = [_with_locals(v, defined) if isinstance(v, dict) else v for v in value]
        else:
            out[key] = value
    return out


def _base_of(target: Dict[str, Any]) -> Dict[str, Any]:
    """The innermost base of an index or member access."""
    while target.get("nodeType") in ("IndexAccess", "MemberAccess"):
        target = target.get("baseExpression") or target.get("expression") or {}
    return target


def _state_root(target: Optional[Dict[str, Any]], program: Any) -> Optional[int]:
    """The state variable a written place belongs to, if it is one."""
    base = _base_of(target or {})
    decl = program.node(base.get("referencedDeclaration")) if base.get("nodeType") == "Identifier" else None
    return decl["id"] if decl is not None and decl.get("stateVariable") else None


def _indexes_of(target: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The index expressions on the way from a place to its base."""
    out = []
    while target.get("nodeType") in ("IndexAccess", "MemberAccess"):
        if target.get("nodeType") == "IndexAccess" and target.get("indexExpression"):
            out.append(target["indexExpression"])
        target = target.get("baseExpression") or target.get("expression") or {}
    return out


def _writes_local(node: Dict[str, Any], ref: int) -> bool:
    """Whether a node is a write to the local with the given declaration."""
    if node.get("nodeType") == "UnaryOperation" and node.get("operator") in ("++", "--"):
        target = node.get("subExpression") or {}
    elif node.get("nodeType") == "Assignment":
        target = node.get("leftHandSide") or {}
    else:
        return False
    return target.get("nodeType") == "Identifier" and target.get("referencedDeclaration") == ref


def _revert_branch(node: Optional[Dict[str, Any]]) -> bool:
    """Whether a branch ends by reverting."""
    if not node:
        return False
    if node.get("nodeType") == "Block":
        statements = node.get("statements") or []
        return bool(statements) and _revert_branch(statements[-1])
    if node.get("nodeType") in ("RevertStatement", "Throw"):
        return True
    call = node.get("expression") or {}
    callee = call.get("expression") or {}
    return (
        node.get("nodeType") == "ExpressionStatement"
        and call.get("nodeType") == "FunctionCall"
        and callee.get("nodeType") == "Identifier"
        and callee.get("name") == "revert"
    )


def _shape(node: Optional[Dict[str, Any]], names: Dict[Any, str]) -> str:
    """A compact rendering of an expression, with the parameters and the result renamed."""
    if not node:
        return "?"
    kind = node.get("nodeType")
    if kind == "Identifier":
        return names.get(node.get("referencedDeclaration"), "?")
    if kind == "Literal":
        return str(node.get("value"))
    if kind == "TupleExpression" and len(node.get("components") or []) == 1:
        return _shape(node["components"][0], names)
    if kind == "BinaryOperation":
        return f"({_shape(node.get('leftExpression'), names)}{node.get('operator')}{_shape(node.get('rightExpression'), names)})"
    if kind == "FunctionCall":
        callee = node.get("expression") or {}
        if callee.get("nodeType") == "Identifier" and callee.get("name") == "require" and node.get("arguments"):
            return f"require({_shape(node['arguments'][0], names)})"
    if kind == "Assignment" and node.get("operator") == "=":
        return f"{_shape(node.get('leftHandSide'), names)}={_shape(node.get('rightHandSide'), names)}"
    return "?"


def _shape_statements(statements: List[Dict[str, Any]], names: Dict[Any, str]) -> str:
    """The statements of a body in the compact rendering of _shape, with blocks flattened."""
    out: List[str] = []
    for s in statements:
        kind = s.get("nodeType")
        if kind in ("Block", "UncheckedBlock"):
            inner = _shape_statements(s.get("statements") or [], names)
            if inner:
                out.append(inner)
        elif kind == "ExpressionStatement":
            out.append(_shape(s.get("expression"), names))
        elif kind == "Return":
            out.append(f"return {_shape(s.get('expression'), names)}")
        elif kind == "VariableDeclarationStatement":
            decls = s.get("declarations") or []
            if len(decls) != 1 or not decls[0]:
                return "?"
            names = dict(names)
            names[decls[0]["id"]] = "C"
            out.append(f"let C={_shape(s.get('initialValue'), names)}")
        elif kind == "IfStatement" and s.get("falseBody") is None:
            body = s.get("trueBody") or {}
            inner = _shape_statements(body.get("statements") or [] if body.get("nodeType") == "Block" else [body], names)
            out.append(f"if({_shape(s.get('condition'), names)}){{{inner}}}")
        else:
            return "?"
    return ";".join(out)


def op_name(op: str) -> str:
    names = {"+": "add", "-": "sub", "*": "mul", "/": "div", "%": "mod", "<<": "shl", ">>": "shr", "&": "and", "|": "or", "^": "xor"}
    return names.get(op, "op")


def src_offset(node: Dict[str, Any]) -> Optional[int]:
    src = node.get("src")
    return int(str(src).split(":")[0]) if src else None


def bv_wrap(value: Any, t: SType) -> Any:
    return z3.BV2Int(z3.Int2BV(value, t.bits), is_signed=t.signed)


def bv_operation(op: str, x: Any, y: Any, signed: bool) -> Tuple[Any, List[Any]]:
    """
    One EVM arithmetic operation on bit-vectors.

    Returns the result and the conditions under which a checked version of
    the operation does not revert. Division and remainder by zero are excluded
    by the caller, since they revert in both checked and unchecked code.
    """
    if op == "+":
        safe = [z3.BVAddNoOverflow(x, y, signed)] + ([z3.BVAddNoUnderflow(x, y)] if signed else [])
        return x + y, safe
    if op == "-":
        safe = [z3.BVSubNoUnderflow(x, y, signed)] + ([z3.BVSubNoOverflow(x, y)] if signed else [])
        return x - y, safe
    if op == "*":
        safe = [z3.BVMulNoOverflow(x, y, signed)] + ([z3.BVMulNoUnderflow(x, y)] if signed else [])
        return x * y, safe
    if op == "/":
        return (x / y, [z3.BVSDivNoOverflow(x, y)]) if signed else (z3.UDiv(x, y), [])
    if op == "%":
        return (z3.SRem(x, y) if signed else z3.URem(x, y)), []
    if op == "<<":
        return x << y, []
    if op == ">>":
        return (x >> y if signed else z3.LShR(x, y)), []
    if op == "&":
        return x & y, []
    if op == "|":
        return x | y, []
    return x ^ y, []


def python_wrap(value: int, t: SType) -> int:
    if t.signed:
        half = 1 << (t.bits - 1)
        return ((value + half) % (1 << t.bits)) - half
    return value % (1 << t.bits)


def tdiv(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


class Engine:
    """
    Symbolic execution of Solidity function bodies over the solc AST.

    Values are integers within the range of their Solidity type. The
    EVM-specific parts of arithmetic use bit-vector semantics by default:
    unchecked operations, whose results wrap modulo 2^n, signed operations,
    whose overflow follows two's complement, and shifts and bitwise
    operations are computed on bit-vectors of the operand width, and a
    checked one adds the bit-vector no-overflow condition to the path,
    because an overflowing operation reverts. A checked unsigned +, -, * or
    / cannot wrap on any path that survives it, so it stays an integer
    operation with the type's range as a path condition. Results are read
    back as integers, which lets ghost totals for sum(x) be exact. With
    arithmetic="int", wraparound and signed overflow are encoded with integer
    range facts and modulo instead. Mappings and arrays are SMT arrays, structs are split into
    one array per field, and a ghost total is carried with every top-level
    integer mapping or array so that sum(x) can be stated and checked.
    """

    def __init__(
        self,
        program: Program,
        contract: Dict[str, Any],
        checked: bool = True,
        inline_limit: int = 6,
        arithmetic: str = "bv",
    ) -> None:
        if arithmetic not in ARITHMETIC_MODES:
            raise ValueError(f"arithmetic must be one of {ARITHMETIC_MODES}")
        self.program = program
        self.contract = contract
        self.checked = checked
        self.inline_limit = inline_limit
        self.arithmetic = arithmetic
        self.bitvector_definitions: Dict[int, Any] = {}
        self.restated_definitions: Set[int] = set()
        self.layout_facts: Dict[int, Any] = {}
        self.branches: List[Tuple[Any, str]] = []
        self.defs: List[Any] = []
        self.assumptions: Set[str] = set()
        self.loop_hooks: Dict[int, Callable[[State, Frame], None]] = {}
        self.loop_summaries: Dict[int, Callable[["Engine", State, State, Frame], Any]] = {}
        self.reentry: Optional[Callable[["Engine", State], None]] = None
        self.reentry_targets: Optional[List[Dict[str, Any]]] = None
        self.reentering = False
        self.held_guards: Set[Any] = set()
        self.reentries = 0
        self.calls_made = 0
        self.written_after_call: Set[str] = set()
        self.grown_arrays: Set[Tuple[Any, ...]] = set()
        self.payments: Dict[int, List[Payment]] = {}
        self.loop_depth = 0
        self.keep_iterations = False
        self.loop_checks = False
        self.safe_math: Dict[Any, Optional[str]] = {}
        self.byte_keys: Dict[str, Any] = {}
        self.loop_head_hook: Optional[Callable[["Engine", State, State, Dict[str, Any]], None]] = None
        self.iterations: Dict[int, List[Tuple[State, frozenset]]] = {}
        self.initial_storage: Dict[Any, Any] = {}
        self.writable_roots: Optional[frozenset] = None
        self.own_writes_only = False
        self.storage_bounds: List[Any] = []
        self.in_constructor = False
        self._names: Set[str] = set()
        self._ids = itertools.count()
        self._types: Dict[int, SType] = {}
        self._modified: Dict[int, Tuple[frozenset, frozenset, bool, bool]] = {}
        self._decls_in: Dict[int, List[int]] = {}
        self._uf: Dict[str, Any] = {}
        self.state_vars = [
            v for v in program.state_variables(contract) if v.get("mutability") != "constant" and not v.get("constant")
        ]
        self.constants = {
            v["id"]: v for v in program.state_variables(contract) if v.get("mutability") == "constant" or v.get("constant")
        }
        self.this = self.symbol("this", z3.IntSort())
        self.entry_symbols: Dict[str, Any] = {}

    def unique(self, base: str) -> str:
        name = base or "v"
        if name in self._names:
            name = f"{name}__{next(self._ids)}"
        self._names.add(name)
        return name

    def known_names(self) -> frozenset:
        """The names of every symbol created so far."""
        return frozenset(self._names)

    def symbol(self, base: str, sort: Any) -> Any:
        return z3.Const(self.unique(base), sort)

    def uf(self, name: str, arity: int, result: Any = None) -> Any:
        key = f"{name}/{arity}"
        if key not in self._uf:
            sorts = [z3.IntSort()] * arity + [result or z3.IntSort()]
            self._uf[key] = z3.Function(name, *sorts)
        return self._uf[key]

    def known_function(self, name: str, arity: int) -> Optional[Any]:
        """The uninterpreted function of that name and arity, if a run has used it."""
        return self._uf.get(f"{name}/{arity}")

    def guard(self, cond: Any) -> Any:
        if z3.is_true(cond) or z3.is_false(cond):
            return cond
        g = z3.Bool(self.unique("join"))
        self.defs.append(g == cond)
        return g

    def type_of_decl(self, decl: Dict[str, Any]) -> SType:
        key = decl.get("id")
        if isinstance(key, int) and key in self._types:
            return self._types[key]
        if decl.get("typeName"):
            t = self.type_from_name(decl["typeName"], 0)
        else:
            t = self.type_from_string(type_string(decl))
        if isinstance(key, int):
            self._types[key] = t
        return t

    def type_from_name(self, node: Dict[str, Any], depth: int) -> SType:
        if depth > 12:
            raise Unsupported("type nesting is too deep")
        kind = node.get("nodeType")
        if kind == "ElementaryTypeName":
            name = str(node.get("name") or "")
            if name in ("string", "bytes"):
                return replace(DYNAMIC_BYTES, name=name)
            found = scalar_type(name)
            if found is None:
                raise Unsupported(f"type {name}")
            return found
        if kind == "Mapping":
            return SType(
                "mapping",
                key=self.type_from_name(node["keyType"], depth + 1),
                value=self.type_from_name(node["valueType"], depth + 1),
            )
        if kind == "ArrayTypeName":
            length = None
            if node.get("length") is not None:
                length = self.const_value(node["length"])
                if length is None:
                    raise Unsupported("array length is not a constant")
            return SType("array", value=self.type_from_name(node["baseType"], depth + 1), length=length)
        if kind == "UserDefinedTypeName":
            decl = self.program.node(node.get("referencedDeclaration"))
            if decl is None:
                raise Unsupported("unresolved user-defined type")
            return self.type_from_definition(decl, depth)
        if kind == "FunctionTypeName":
            return SType("uint")
        raise Unsupported(f"type node {kind}")

    def type_from_definition(self, decl: Dict[str, Any], depth: int) -> SType:
        kind = decl.get("nodeType")
        if kind == "StructDefinition":
            fields = tuple(
                (m["name"], self.type_from_name(m["typeName"], depth + 1))
                for m in decl.get("members") or []
            )
            return SType("struct", name=str(decl.get("canonicalName") or decl.get("name")), fields=fields)
        if kind == "EnumDefinition":
            return SType("enum", 8, length=len(decl.get("members") or []), name=str(decl.get("name")))
        if kind == "ContractDefinition":
            return SType("contract", 160, name=str(decl.get("name")))
        if kind == "UserDefinedValueTypeDefinition":
            return self.type_from_name(decl["underlyingType"], depth + 1)
        raise Unsupported(f"type definition {kind}")

    def type_from_string(self, ts: str) -> SType:
        found = scalar_type(ts)
        if found is not None:
            return found
        clean = ts
        for suffix in (" storage ref", " storage pointer", " memory", " calldata", " storage"):
            clean = clean.replace(suffix, "")
        clean = clean.strip()
        array = re.fullmatch(r"(.+)\[(\d*)\]", clean)
        if array:
            inner = self.type_from_string(array.group(1))
            return SType("array", value=inner, length=int(array.group(2)) if array.group(2) else None)
        if clean.startswith("enum "):
            name = clean[5:]
            for node in self.program.nodes.values():
                if node.get("nodeType") == "EnumDefinition" and (
                    node.get("canonicalName") == name or node.get("name") == name.split(".")[-1]
                ):
                    return SType("enum", 8, length=len(node.get("members") or []), name=name)
            return SType("enum", 8, name=name)
        if clean in ("string", "bytes"):
            return replace(DYNAMIC_BYTES, name=clean)
        if clean.startswith("struct ") or clean.startswith("contract "):
            kind, name = clean.split(" ", 1)
            wanted = "StructDefinition" if kind == "struct" else "ContractDefinition"
            for node in self.program.nodes.values():
                if node.get("nodeType") == wanted and (
                    node.get("canonicalName") == name or node.get("name") == name
                ):
                    return self.type_from_definition(node, 0)
        if clean.startswith("int_const") or clean.startswith("rational_const"):
            return UINT256 if "-" not in clean else SType("int")
        if re.fullmatch(r"[\w.]+", clean):
            for node in self.program.nodes.values():
                if node.get("nodeType") == "UserDefinedValueTypeDefinition" and (
                    node.get("canonicalName") == clean or node.get("name") == clean
                ):
                    return self.type_from_definition(node, 0)
        raise Unsupported(f"type {ts}")

    def bounded(self, value: Any, t: SType) -> List[Any]:
        if not (z3.is_expr(value) and z3.is_int(value)) or not t.is_int:
            return []
        lo, hi = t.bounds()
        return [value >= lo, value <= hi]

    def default(self, t: SType, depth: int = 0) -> Any:
        if t.kind == "mapping":
            total = z3.IntVal(0) if depth == 0 and int_leaf(t.value) else None
            return Map(t, self.default(t.value, depth + 1), total)
        if t.kind == "array":
            length = z3.IntVal(t.length) if t.length is not None else const_column(z3.IntVal(0), depth)
            total = z3.IntVal(0) if depth == 0 and int_leaf(t.value) else None
            return Arr(t, length, self.default(t.value, depth + 1), total)
        if t.kind == "struct":
            return Struct(t, tuple((n, self.default(ft, depth)) for n, ft in t.fields))
        if t.kind == "bool":
            return const_column(z3.BoolVal(False), depth)
        return const_column(z3.IntVal(0), depth)

    def fresh(self, t: SType, name: str, depth: int = 0) -> Tuple[Any, List[Any]]:
        facts: List[Any] = []
        if t.kind == "mapping":
            elem, inner = self.fresh(t.value, name, depth + 1)
            facts.extend(inner)
            total = None
            if depth == 0 and int_leaf(t.value):
                total = self.symbol(f"sum_{name}", z3.IntSort())
                if t.value.unsigned:
                    facts.append(total >= 0)
            return Map(t, elem, total), facts
        if t.kind == "array":
            if t.length is not None:
                length = z3.IntVal(t.length)
            else:
                length = self.symbol(f"{name}_length", column_sort(z3.IntSort(), depth))
                if depth == 0:
                    facts.extend([length >= 0, length <= MAX_ARRAY_LENGTH])
            elem, inner = self.fresh(t.value, name, depth + 1)
            facts.extend(inner)
            total = None
            if depth == 0 and int_leaf(t.value):
                total = self.symbol(f"sum_{name}", z3.IntSort())
                if t.value.unsigned:
                    facts.append(total >= 0)
                    facts.append(z3.Implies(length == 0, total == 0))
            return Arr(t, length, elem, total), facts
        if t.kind == "struct":
            fields = []
            for field_name, field_type in t.fields:
                value, inner = self.fresh(field_type, f"{name}.{field_name}", depth)
                facts.extend(inner)
                fields.append((field_name, value))
            return Struct(t, tuple(fields)), facts
        sort = z3.BoolSort() if t.kind == "bool" else z3.IntSort()
        value = self.symbol(name, column_sort(sort, depth))
        if depth == 0:
            facts.extend(self.bounded(value, t))
        return value, facts

    def fresh_into(self, st: State, t: SType, name: str) -> Any:
        value, facts = self.fresh(t, name)
        for fact in facts:
            st.assume(fact)
        return value

    def state_name(self, key: Tuple[Any, ...]) -> str:
        decl = self.program.node(key[1])
        return str((decl or {}).get("name") or "state")

    def fresh_storage(self, st: State, include_immutable: bool = True) -> None:
        for decl in self.state_vars:
            if decl.get("mutability") == "immutable" and not include_immutable:
                continue
            value = self.fresh_into(st, self.type_of_decl(decl), str(decl.get("name") or "state"))
            st.vars[("s", decl["id"])] = value
        st.vars[("g", "balance")] = self.fresh_into(st, UINT256, "balance_of_this")

    def zero_storage(self, st: State) -> None:
        for decl in self.state_vars:
            st.vars[("s", decl["id"])] = self.default(self.type_of_decl(decl))
        if ("g", "balance") not in st.vars:
            st.vars[("g", "balance")] = self.fresh_into(st, UINT256, "balance_of_this")

    def havoc_storage(self, st: State) -> None:
        if self.writable_roots is None or self.in_constructor:
            self.fresh_storage(st, include_immutable=self.in_constructor)
            return
        for decl in self.state_vars:
            if decl["id"] in self.writable_roots and decl.get("mutability") != "immutable":
                st.vars[("s", decl["id"])] = self.fresh_into(st, self.type_of_decl(decl), str(decl.get("name") or "state"))
        st.vars[("g", "balance")] = self.fresh_into(st, UINT256, "balance_of_this")

    def global_value(self, st: State, name: str) -> Any:
        key = ("g", name)
        if key not in st.vars:
            t = scalar_type(GLOBAL_TYPES.get(name, "uint256")) or UINT256
            st.vars[key] = self.fresh_into(st, t, name)
        return st.vars[key]

    def new_slot(self, st: State, value: Any) -> Ref:
        key = ("m", next(self._ids))
        st.vars[key] = value
        return Ref(key)

    def read(self, st: State, ref: Ref) -> Any:
        """
        The value at a location.

        Reading an entry of a mapping of unsigned values records that it lies
        between 0 and the mapping's total, which every storage layout keeps.
        """
        if ref.root not in st.vars:
            if ref.root[0] == "s":
                decl = self.program.node(ref.root[1])
                st.vars[ref.root] = self.fresh_into(st, self.type_of_decl(decl), str(decl.get("name")))
                self.initial_storage.setdefault(ref.root, st.vars[ref.root])
            else:
                raise Unsupported("read of an uninitialised location")
        value = st.vars[ref.root]
        holder = None
        for done, step in enumerate(ref.path):
            holder = value if step[0] == "i" else None
            try:
                value = self.step(value, step)
            except Unsupported as error:
                raise Unsupported(f"{error}, reading {self.describe(ref, done)}") from None
        if isinstance(holder, Map) and holder.total is not None and holder.type.value.unsigned \
                and z3.is_expr(value) and z3.is_int(value):
            fact = z3.And(value >= 0, value <= holder.total)
            self.layout_facts.setdefault(fact.get_id(), fact)
        if ref.root in self.initial_storage and z3.is_expr(value) and z3.is_int(value):
            self.bound_initial(ref)
        return value

    def describe(self, ref: Ref, upto: int) -> str:
        """A short account of a location, for error messages: its root and the steps taken before the failing one."""
        kind, key = ref.root[0], ref.root[1] if len(ref.root) > 1 else None
        decl = self.program.node(key) if kind in ("l", "s") and isinstance(key, int) else None
        root = f"{'local' if kind == 'l' else 'state'} {decl.get('name')}" if decl else f"{kind}{key}"
        steps = "".join(f".{step[1]}" if step[0] == "f" else "[i]" if step[0] == "i" else ".length" for step in ref.path[: upto + 1])
        return f"{root}{steps}"

    def bound_initial(self, ref: Ref) -> None:
        """
        Keep the value this location held when the function started below 2^128.

        The bound is on the starting contents at the key being read, not on
        what the function has written there since, so a wrap the function
        itself causes is still visible. Over bit-vectors only values wider
        than 128 bits are bounded, since a narrower value can really reach
        the end of its range.
        """
        value = self.initial_storage[ref.root]
        try:
            for step in ref.path:
                value = self.step(value, step)
        except Unsupported:
            return
        if not z3.is_expr(value):
            return
        signed = SIGNED_TYPE.search(type_string(self.program.node(ref.root[1])))
        if z3.is_bv(value):
            if value.size() <= 128:
                return
            limit = z3.BitVecVal(REALISTIC_BOUND, value.size())
            bound = z3.And(value >= -limit, value < limit) if signed else z3.ULT(value, limit)
            self.storage_bounds.append(bound)
            return
        if not z3.is_int(value):
            return
        low = -REALISTIC_BOUND if signed else 0
        self.storage_bounds.append(z3.And(value >= low, value < REALISTIC_BOUND))

    def step(self, value: Any, step: Tuple[Any, ...]) -> Any:
        if step[0] == "f":
            if not isinstance(value, Struct):
                raise Unsupported(f"field access on a non-struct ({type(value).__name__}, field {step[1]})")
            return value.get(step[1])
        if step[0] == "i":
            return element(value, step[1])
        if step[0] == "len":
            if not isinstance(value, Arr):
                raise Unsupported("length of a non-array")
            return value.length
        raise Unsupported(f"access {step[0]}")

    def write(self, st: State, ref: Ref, new: Any) -> None:
        if ref.root not in st.vars and ref.root[0] == "s":
            self.read(st, Ref(ref.root))
        if ref.root[0] == "s" and self.calls_made and not self.reentering:
            self.written_after_call.add(self.state_name(ref.root))
        start = st.vars.get(ref.root)
        st.vars[ref.root] = self._put(start, ref.path, new)
        if ref.root[0] != "s":
            return
        if ref.path and ref.path[-1] == ("len",):
            self.grown_arrays.add((ref.root, ref.path[:-1]))
            return
        far = [
            step[1] for depth, step in enumerate(ref.path)
            if step[0] == "i" and (ref.root, ref.path[:depth]) in self.grown_arrays
        ]
        if far:
            self.may_alias(st, ref.root, disj([at_least(key, REALISTIC_BOUND) for key in far]))

    def may_alias(self, st: State, root: Tuple[Any, ...], far: Any) -> None:
        """
        An element written past 2^128 in an array whose length this run set.

        A dynamic array keeps element i at keccak(slot) + i modulo 2^256, so
        once a function has made the length large enough, an index chosen by
        the caller reaches every other storage slot. A write at such an index
        may therefore have changed any other state variable. Below 2^128 no
        realistic array can reach another variable, and the write stays where
        the model puts it.
        """
        aliased = st.copy()
        aliased.assume(far)
        for decl in self.state_vars:
            key = ("s", decl["id"])
            if key != root and decl.get("mutability") != "immutable":
                aliased.vars[key] = self.fresh_into(aliased, self.type_of_decl(decl), str(decl.get("name") or "state"))
        kept = st.copy()
        kept.assume(z3.Not(far))
        merged = self.merge(aliased, kept)
        if merged is not None:
            st.become(merged)

    def run_on_own_storage(self, st: State, ok: Any) -> None:
        """
        The effect of a delegatecall on this contract.

        The callee's code runs with this contract's storage and balance, so it
        may write any state variable, whatever the functions of this contract
        allow, and may send ether. A call that fails changes nothing.
        """
        changed = st.copy()
        changed.assume(ok)
        self.fresh_storage(changed, include_immutable=False)
        kept = st.copy()
        kept.assume(z3.Not(ok))
        merged = self.merge(changed, kept)
        if merged is not None:
            st.become(merged)

    def _put(self, value: Any, path: Tuple[Tuple[Any, ...], ...], new: Any) -> Any:
        if not path:
            return new
        step = path[0]
        if step[0] == "f":
            return value.put(step[1], self._put(value.get(step[1]), path[1:], new))
        if step[0] == "i":
            inner = element(value, step[1])
            return with_element(value, step[1], self._put(inner, path[1:], new))
        if step[0] == "len" and not path[1:] and isinstance(value, Arr) and value.type.length is None:
            return replace(value, length=new)
        raise Unsupported("assignment to this location")

    def content(self, st: State, value: Any) -> Any:
        if isinstance(value, Ref):
            return self.read(st, value)
        return value

    def merge(self, a: Optional[State], b: Optional[State]) -> Optional[State]:
        if a is None or a.dead:
            return b if b is not None and not b.dead else None
        if b is None or b.dead:
            return a
        shared = 0
        for x, y in zip(a.facts, b.facts):
            if x is not y:
                break
            shared += 1
        rest_a = conj(a.facts[shared:])
        rest_b = conj(b.facts[shared:])
        g = self.guard(rest_a)
        out = State(a.facts[:shared] + (disj([rest_a, rest_b]),) if shared < max(len(a.facts), len(b.facts)) else a.facts[:shared])
        for key in set(a.vars) | set(b.vars):
            if key[0] == "ok":
                out.vars[key] = ite(g, a.vars.get(key, z3.BoolVal(True)), b.vars.get(key, z3.BoolVal(True)))
            elif key[0] == "wrap" or key == DESTROYED:
                out.vars[key] = ite(g, a.vars.get(key, z3.BoolVal(False)), b.vars.get(key, z3.BoolVal(False)))
            elif key not in a.vars:
                out.vars[key] = b.vars[key]
            elif key not in b.vars:
                out.vars[key] = a.vars[key]
            else:
                x, y = a.vars[key], b.vars[key]
                if (
                    isinstance(x, Ref)
                    and isinstance(y, Ref)
                    and not same(x, y)
                    and x.root[0] == "m"
                    and y.root[0] == "m"
                    and not x.path
                    and not y.path
                    and x.root in a.vars
                    and y.root in b.vars
                ):
                    out.vars[key] = self.new_slot(out, ite(g, a.vars[x.root], b.vars[y.root]))
                else:
                    out.vars[key] = ite(g, x, y)
        return out

    def join(self, x: Flow, y: Flow) -> Flow:
        return Flow(
            normal=self.merge(x.normal, y.normal),
            returned=self.merge(x.returned, y.returned),
            broke=self.merge(x.broke, y.broke),
            continued=self.merge(x.continued, y.continued),
        )

    def frame_for(self, fn: Dict[str, Any], depth: int = 0, stack: Tuple[int, ...] = ()) -> Frame:
        owner = self.program.owner(fn["id"]) or self.contract
        return Frame(function=fn, contract=owner, depth=depth, stack=stack + (fn["id"],))

    def exec_block(self, st: State, statements: List[Dict[str, Any]], fr: Frame) -> Flow:
        flow = Flow(normal=st)
        for statement in statements:
            if flow.normal is None or flow.normal.dead:
                flow.normal = None
                break
            step = self.exec_stmt(flow.normal, statement, fr)
            flow = Flow(
                normal=step.normal,
                returned=self.merge(flow.returned, step.returned),
                broke=self.merge(flow.broke, step.broke),
                continued=self.merge(flow.continued, step.continued),
            )
        return flow

    def exec_stmt(self, st: State, s: Optional[Dict[str, Any]], fr: Frame) -> Flow:
        if s is None:
            return Flow(normal=st)
        MEMORY["steps"] += 1
        if MEMORY["steps"] % 256 == 0 and over_memory():
            raise Unsupported("the memory limit was reached")
        if st.dead:
            return Flow()
        kind = s.get("nodeType")
        if kind == "Block":
            return self.exec_block(st, s.get("statements") or [], fr)
        if kind == "UncheckedBlock":
            return self.exec_block(st, s.get("statements") or [], replace(fr, unchecked=True))
        if kind == "ExpressionStatement":
            if fr.depth == 0 and self.is_selfdestruct(s["expression"]):
                return self.selfdestruct(st, s["expression"], fr)
            self.eval(st, s["expression"], fr)
            return Flow(normal=st)
        if kind == "VariableDeclarationStatement":
            self.declare(st, s, fr)
            return Flow(normal=st)
        if kind == "IfStatement":
            cond = to_bool(self.eval(st, s["condition"], fr))
            self.branches.append((cond, str(s["condition"].get("src") or "")))
            yes = st.copy()
            yes.assume(cond)
            no = st.copy()
            no.assume(z3.Not(cond))
            left = self.exec_stmt(yes, s.get("trueBody"), fr)
            right = self.exec_stmt(no, s.get("falseBody"), fr) if s.get("falseBody") else Flow(normal=no)
            return self.join(left, right)
        if kind in ("ForStatement", "WhileStatement", "DoWhileStatement"):
            return self.exec_loop(st, s, fr)
        if kind == "Return":
            if s.get("expression") is not None:
                value = self.eval(st, s["expression"], fr)
                self.assign_returns(st, fr, value)
            return Flow(returned=st)
        if kind == "Break":
            return Flow(broke=st)
        if kind == "Continue":
            return Flow(continued=st)
        if kind == "EmitStatement":
            for argument in (s.get("eventCall") or {}).get("arguments") or []:
                self.eval(st, argument, fr)
            return Flow(normal=st)
        if kind in ("RevertStatement", "Throw"):
            return Flow()
        if kind == "PlaceholderStatement":
            if fr.placeholder is None:
                raise Unsupported("placeholder outside a modifier")
            return fr.placeholder(st)
        if kind == "InlineAssembly":
            self.havoc_assembly(st, s, fr)
            return Flow(normal=st)
        if kind == "TryStatement":
            return self.exec_try(st, s, fr)
        raise Unsupported(f"statement {kind}")

    def exec_try(self, st: State, s: Dict[str, Any], fr: Frame) -> Flow:
        """
        try call(...) returns (...) { ... } catch ... { ... }, as a choice of outcomes.

        Either the call succeeds, with its effects and results, and the first
        clause runs; or the call fails, which undoes everything it did, and
        one of the catch clauses runs with an unknown reason. Any of them may
        happen, so the outcomes are joined.
        """
        clauses = s.get("clauses") or []
        call = s.get("externalCall") or {}
        if not clauses:
            raise Unsupported("try without clauses")
        success_clause, catches = clauses[0], clauses[1:]
        ok = st.copy()
        params = ((success_clause.get("parameters") or {}).get("parameters")) or []
        if params:
            declare = {
                "nodeType": "VariableDeclarationStatement",
                "declarations": params,
                "initialValue": call,
                "src": s.get("src"),
            }
            first = self.exec_stmt(ok, declare, fr)
        else:
            first = self.exec_stmt(ok, {"nodeType": "ExpressionStatement", "expression": call}, fr)
        flow = Flow()
        if first.normal is not None and not first.normal.dead:
            flow = self.exec_stmt(first.normal, success_clause.get("block"), fr)
        for clause in catches:
            failed = st.copy()
            for decl in ((clause.get("parameters") or {}).get("parameters")) or []:
                if isinstance(decl.get("id"), int):
                    failed.vars[("l", decl["id"])] = self.fresh_into(failed, self.type_of_decl(decl), str(decl.get("name") or "reason"))
            flow = self.join(flow, self.exec_stmt(failed, clause.get("block"), fr))
        return flow

    def is_selfdestruct(self, e: Dict[str, Any]) -> bool:
        callee = e.get("expression") or {}
        return (
            e.get("nodeType") == "FunctionCall"
            and callee.get("nodeType") == "Identifier"
            and callee.get("name") in ("selfdestruct", "suicide")
            and self.program.node(callee.get("referencedDeclaration")) is None
        )

    def selfdestruct(self, st: State, e: Dict[str, Any], fr: Frame) -> Flow:
        """
        Destroy the contract at the top level of a call.

        The whole balance leaves the contract and the transaction ends
        successfully, so the state at this point is what the call leaves behind.
        The state records that the contract no longer exists, which invariants
        read as destroyed().
        """
        for argument in e.get("arguments") or []:
            self.eval(st, argument, fr)
        st.vars[("g", "balance")] = z3.IntVal(0)
        st.vars[DESTROYED] = z3.BoolVal(True)
        return Flow(returned=st)

    def havoc_assembly(self, st: State, s: Dict[str, Any], fr: Frame) -> None:
        """
        Over-approximate an inline assembly block.

        The block is not interpreted. Every local variable it names may hold any
        value of its type afterwards. A block that writes storage itself
        (sstore, delegatecall, callcode, selfdestruct) may leave every state
        variable with any value. A block that only calls out (call, create) is
        an external call: it has the same effect on this contract's state as a
        Solidity external call, and may change its balance.
        """
        declarations: List[int] = []
        for item in s.get("externalReferences") or []:
            entries = item.items() if "declaration" not in item else [(item.get("src"), item)]
            for _, ref in entries:
                if isinstance(ref, dict) and isinstance(ref.get("declaration"), int):
                    declarations.append(ref["declaration"])
        for declaration in declarations:
            decl = self.program.node(declaration)
            if decl is None or decl.get("stateVariable") or decl.get("nodeType") != "VariableDeclaration":
                continue
            key = ("l", decl["id"])
            current = st.vars.get(key)
            if isinstance(current, Ref):
                if current.root[0] == "m":
                    t = self.type_of_decl(decl)
                    self.write(st, current, self.fresh_into(st, t, str(decl.get("name") or "asm")))
                continue
            t = self.type_of_decl(decl)
            value = self.fresh_into(st, t, str(decl.get("name") or "asm"))
            st.vars[key] = self.new_slot(st, value) if t.kind in ("array", "struct", "mapping") else value
        writes, calls = assembly_effects(s)
        if writes:
            self.havoc_storage(st)
        elif calls:
            if ("g", "balance") in st.vars:
                st.vars[("g", "balance")] = self.fresh_into(st, UINT256, "balance_of_this")
            self.call_out(st)

    def assign_returns(self, st: State, fr: Frame, value: Any) -> None:
        params = (fr.function.get("returnParameters") or {}).get("parameters") or []
        if not params:
            return
        values = value if isinstance(value, tuple) else (value,)
        if len(values) != len(params):
            raise Unsupported("return arity does not match")
        for decl, item in zip(params, values):
            self.bind(st, decl, item)

    def bind(self, st: State, decl: Dict[str, Any], value: Any) -> None:
        key = ("l", decl["id"])
        t = self.type_of_decl(decl)
        location = decl.get("storageLocation")
        if location == "storage":
            if not isinstance(value, Ref):
                raise Unsupported("storage pointer bound to a value")
            st.vars[key] = value
            return
        if t.kind in ("array", "struct", "mapping"):
            if isinstance(value, Ref) and value.root[0] == "m":
                st.vars[key] = value
            else:
                st.vars[key] = self.new_slot(st, self.content(st, value))
            return
        st.vars[key] = self.coerce(self.content(st, value), t)

    def coerce(self, value: Any, t: SType) -> Any:
        if t.kind == "bool":
            return to_bool(value)
        if t.is_int:
            return to_int(value)
        return value

    def declare(self, st: State, s: Dict[str, Any], fr: Frame) -> None:
        decls = s.get("declarations") or []
        init = s.get("initialValue")
        if len(decls) == 1 and decls[0] is not None:
            decl = decls[0]
            if init is None:
                st.vars[("l", decl["id"])] = self.local_default(st, decl)
                return
            if points_to_storage(decl):
                st.vars[("l", decl["id"])] = self.lvalue(st, init, fr)
                return
            self.bind(st, decl, self.eval(st, init, fr))
            return
        if init is None:
            for decl in decls:
                if decl is not None:
                    st.vars[("l", decl["id"])] = self.local_default(st, decl)
            return
        values = self.eval(st, init, fr)
        if not isinstance(values, tuple) and decls and decls[0] is not None and all(d is None for d in decls[1:]):
            values = (values,)
        if not isinstance(values, tuple):
            raise Unsupported("tuple declaration from a single value")
        for decl, value in zip(decls, values):
            if decl is not None:
                self.bind(st, decl, value)

    def local_default(self, st: State, decl: Dict[str, Any]) -> Any:
        t = self.type_of_decl(decl)
        if points_to_storage(decl):
            raise Unsupported("uninitialised storage pointer")
        value = self.default(t)
        if t.kind in ("array", "struct", "mapping"):
            return self.new_slot(st, value)
        return value

    def exec_loop(self, st: State, s: Dict[str, Any], fr: Frame) -> Flow:
        kind = s["nodeType"]
        if kind == "ForStatement" and s.get("initializationExpression") is not None:
            init = self.exec_stmt(st, s["initializationExpression"], fr)
            if init.normal is None:
                return Flow()
            st = init.normal
        hook = self.loop_hooks.get(s["id"])
        if hook is not None:
            hook(st.copy(), fr)
        searched = self.search_loop(st, s, fr)
        if searched is not None:
            return searched
        head = self.havoc_loop(st, s, fr)
        if self.loop_head_hook is not None:
            self.loop_head_hook(self, st, head, s)
        summary = self.loop_summaries.get(s["id"])
        if summary is not None and kind != "DoWhileStatement":
            head.assume(summary(self, head, st, fr))
        if kind == "DoWhileStatement":
            body = self.exec_stmt(head.copy(), s.get("body"), fr)
            going = self.merge(body.normal, body.continued)
            leaving = None
            if going is not None:
                cond = to_bool(self.eval(going, s["condition"], fr))
                going.assume(z3.Not(cond))
                leaving = going
            return Flow(normal=self.merge(leaving, body.broke), returned=body.returned)
        _, leaving, broke, returned = self.iteration_body(head, s, fr)
        return Flow(normal=self.merge(leaving, broke), returned=returned)

    def search_loop(self, st: State, s: Dict[str, Any], fr: Frame) -> Optional[Flow]:
        """
        A loop that scans for the first index meeting a condition, run exactly.

        The loop has the shape for (i = start; i < bound; i++) { if (c) { ...; break; } }
        and neither the guard, the bound nor c has a side effect, so no
        iteration before the match changes anything. The loop either finds a
        first index k with c and runs the branch once with i = k, or finds no
        index and leaves with i = bound. Both outcomes are stated with a
        quantifier over the indexes passed, so nothing is lost to havoc.
        Any other loop returns None and is handled by havoc.
        """
        if s.get("nodeType") != "ForStatement" or self.keep_iterations:
            return None
        shape = _search_shape(s)
        if shape is None:
            return None
        index_id, bound_expr, condition, branch = shape
        key = ("l", index_id)
        start = st.vars.get(key)
        if start is None or not z3.is_expr(start):
            return None
        bv = z3.is_bv(start)

        def below(a: Any, b: Any) -> Any:
            return z3.ULT(a, b) if bv else a < b

        def at_least_start(a: Any) -> Any:
            return z3.UGE(a, start) if bv else a >= start

        try:
            probe = st.copy()
            bound = to_int(self.content(probe, self.eval(probe, bound_expr, fr))) if not bv else self.content(
                probe, self.eval(probe, bound_expr, fr)
            )
            if bv and z3.is_int(bound):
                return None
            name = f"scan_{s['id']}_{next(self._ids)}"
            j = z3.BitVec(name, start.size()) if bv else z3.Int(name)
            scratch = probe.copy()
            mark = len(scratch.facts)
            scratch.vars[key] = j
            at_j = to_bool(self.content(scratch, self.eval(scratch, condition, fr)))
            side = list(scratch.facts[mark:])
            for extra, value in scratch.vars.items():
                if extra not in probe.vars and extra[0] == "s":
                    probe.vars[extra] = value

            def none_before(limit: Any) -> Any:
                return z3.ForAll([j], z3.Implies(z3.And(at_least_start(j), below(j, limit), *side), z3.Not(at_j)))

            missing = probe.copy()
            missing.assume(none_before(bound))
            missing.vars[key] = bound

            found = probe.copy()
            k = z3.BitVec(f"{name}_found", start.size()) if bv else z3.Int(f"{name}_found")
            found.assume(at_least_start(k))
            found.assume(below(k, bound))
            found.vars[key] = k
            found.assume(to_bool(self.content(found, self.eval(found, condition, fr))))
            found.assume(none_before(k))
            ran = self.exec_stmt(found, branch, fr)
        except Unsupported:
            return None
        if ran.normal is not None and not ran.normal.dead:
            return None
        return Flow(normal=self.merge(ran.broke, missing), returned=ran.returned)

    def iteration_body(self, head: State, s: Dict[str, Any], fr: Frame) -> Tuple[Optional[State], Optional[State], Optional[State], Optional[State]]:
        """
        One pass through the loop from a state at its head.

        Returns the state that goes back to the head, the state that leaves
        through the guard, the state that leaves through break, and the state
        that returns from the function.
        """
        known = self.known_names() if self.keep_iterations else frozenset()
        self.loop_depth += 1
        try:
            return self._iteration(head, s, fr, known)
        finally:
            self.loop_depth -= 1

    def _iteration(
        self, head: State, s: Dict[str, Any], fr: Frame, known: frozenset
    ) -> Tuple[Optional[State], Optional[State], Optional[State], Optional[State]]:
        inside = head.copy()
        leaving: Optional[State] = None
        if s.get("condition") is not None:
            cond = to_bool(self.eval(inside, s["condition"], fr))
            self.branches.append((cond, str(s["condition"].get("src") or "")))
            inside.assume(cond)
            leaving = head.copy()
            cond_out = to_bool(self.eval(leaving, s["condition"], fr))
            leaving.assume(z3.Not(cond_out))
        body = self.exec_stmt(inside, s.get("body"), fr)
        back = self.merge(body.normal, body.continued)
        if back is not None and s.get("nodeType") == "ForStatement" and s.get("loopExpression") is not None:
            self.exec_stmt(back, s["loopExpression"], fr)
        if back is not None:
            key = ("g", "iter", s["id"])
            if key in back.vars:
                back.vars[key] = back.vars[key] + 1
        if self.keep_iterations:
            done = self.merge(self.merge(back, body.broke), body.returned)
            if done is not None:
                self.iterations.setdefault(s["id"], []).append((done, known))
        return back, leaving, body.broke, body.returned

    def havoc_loop(self, st: State, s: Dict[str, Any], fr: Frame) -> State:
        state_roots, local_roots, everything, balance = self.modified(s)
        head = st.copy()
        if everything:
            self.havoc_storage(head)
        else:
            resized, unclear = self.resized(s)
            for sid in state_roots:
                decl = self.program.node(sid)
                if decl is None or decl["id"] in self.constants:
                    continue
                before = head.vars.get(("s", sid))
                after = self.fresh_into(head, self.type_of_decl(decl), str(decl.get("name")))
                if not unclear and sid not in resized and isinstance(before, Arr) and isinstance(after, Arr):
                    after = replace(after, length=before.length)
                    if after.total is not None and after.type.value is not None and after.type.value.unsigned:
                        head.assume(z3.Implies(after.length == 0, after.total == 0))
                head.vars[("s", sid)] = after
            if balance:
                head.vars[("g", "balance")] = self.fresh_into(head, UINT256, "balance_of_this")
        iterations = self.symbol("iterations", z3.IntSort())
        steps = self.induction_steps(s, fr)
        for lid in local_roots:
            key = ("l", lid)
            if key not in head.vars:
                continue
            current = head.vars[key]
            if isinstance(current, Ref):
                self.havoc_ref_root(head, current)
            else:
                decl = self.program.node(lid)
                head.vars[key] = self.fresh_into(head, self.type_of_decl(decl), str(decl.get("name") or "local"))
                start = st.vars.get(key)
                if lid in steps and z3.is_expr(start) and z3.is_int(start) and z3.is_int(head.vars[key]):
                    head.assume(head.vars[key] == start + steps[lid] * (iterations - 1))
        for call in walk(s):
            if call.get("nodeType") == "FunctionCall" and call.get("src"):
                key = ("ok", int(str(call["src"]).split(":")[0]))
                head.vars[key] = self.fresh_into(head, BOOL, "loop_call_ok")
        head.assume(iterations >= 1)
        head.vars[("g", "iter", s["id"])] = iterations
        self.bound_counter(head, s, fr, steps, local_roots, iterations)
        if self.loop_checks:
            self.checked_passes(st, head, s, fr, steps, state_roots, local_roots, everything)
        if not everything:
            self.written_passes(st, head, s, fr, steps, state_roots, local_roots)
        return head

    def written_passes(
        self,
        before: State,
        head: State,
        s: Dict[str, Any],
        fr: Frame,
        steps: Dict[int, int],
        state_roots: Any,
        local_roots: Any,
    ) -> None:
        """
        The places earlier passes of a counting loop have set to one value.

        For a loop on i < n with i moved up by one per pass, a store
        M[e(i)] = v at the top level of the body, or inside if (g(i)) with no
        else, where v and g read only values the loop does not write (v not
        even i) and the store is the only write to M in the loop, leaves
        M[e(j)] == v for every earlier pass j on which g(j) held: a later pass
        that writes the same place writes v again. At the head this gives,
        for every j from the start of i up to i - 1, g(j) ==> M[e(j)] == v.
        The body must have no break, continue, return or call other than a
        conversion, require, assert, revert or an event.
        """
        condition = s.get("condition") or {}
        if condition.get("nodeType") != "BinaryOperation" or condition.get("operator") not in ("<", "<="):
            return
        counter_node = condition.get("leftExpression") or {}
        ref = counter_node.get("referencedDeclaration") if counter_node.get("nodeType") == "Identifier" else None
        if ref is None or steps.get(ref) != 1:
            return
        start, counter = before.vars.get(("l", ref)), head.vars.get(("l", ref))
        if not (z3.is_expr(start) and z3.is_int(start) and z3.is_expr(counter) and z3.is_int(counter)):
            return
        body = s.get("body") or {}
        statements = (body.get("statements") or []) if body.get("nodeType") == "Block" else [body]
        emitted = {id(n) for st in walk(body) if st.get("nodeType") == "EmitStatement" for n in walk(st)}
        calls: List[Dict[str, Any]] = []
        for n in walk(body):
            if n.get("nodeType") in ("Break", "Continue", "Return", "InlineAssembly"):
                return
            if n.get("nodeType") == "FunctionCall" and id(n) not in emitted and n.get("kind") != "typeConversion":
                if (n.get("expression") or {}).get("name") not in ("require", "assert", "revert"):
                    calls.append(n)
        defined: Dict[Any, Dict[str, Any]] = {}
        for statement in statements:
            parts = statement.get("declarations") or []
            if statement.get("nodeType") == "VariableDeclarationStatement" and len(parts) == 1 and parts[0] and statement.get("initialValue"):
                defined[parts[0]["id"]] = _with_locals(statement["initialValue"], defined)
        assigned = {
            (n.get("leftHandSide") or n.get("subExpression") or {}).get("referencedDeclaration")
            for n in walk(body)
            if n.get("nodeType") == "Assignment" or (n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--"))
        }
        defined = {k: v for k, v in defined.items() if k not in assigned}
        stores: List[Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = []
        for statement in statements:
            if statement.get("nodeType") == "IfStatement" and statement.get("falseBody") is None:
                inner = statement.get("trueBody") or {}
                for part in (inner.get("statements") or []) if inner.get("nodeType") == "Block" else [inner]:
                    stores.append((statement.get("condition"), part))
            else:
                stores.append((None, statement))
        writes: Dict[int, int] = {}
        for n in walk(body):
            target = None
            if n.get("nodeType") == "Assignment":
                target = n.get("leftHandSide") or {}
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                target = n.get("subExpression") or {}
            root = _state_root(target, self.program) if target is not None else None
            if root is not None:
                writes[root] = writes.get(root, 0) + 1
        for guard, statement in stores:
            e = statement.get("expression") or {}
            if statement.get("nodeType") != "ExpressionStatement" or e.get("nodeType") != "Assignment" or e.get("operator") != "=":
                continue
            target, value = e.get("leftHandSide") or {}, e.get("rightHandSide") or {}
            root = _state_root(target, self.program)
            if root is None or writes.get(root) != 1 or target.get("nodeType") == "Identifier":
                continue
            if not all(self._leaves_root(call, root, 0) for call in calls):
                continue
            target, value = _with_locals(target, defined), _with_locals(value, defined)
            guard = _with_locals(guard, defined) if guard is not None else None
            if any(n.get("referencedDeclaration") == ref for n in walk(value)):
                continue
            parts = [value] + ([guard] if guard is not None else [])
            if not all(self._fixed_in_loop(part, ref, state_roots, local_roots, False) for part in parts):
                continue
            if not all(self._fixed_in_loop(k, ref, state_roots, local_roots, False) for k in _indexes_of(target)):
                continue
            index = z3.Int(f"written_{s['id']}_{statement['id']}")
            probe = head.copy()
            probe.vars[("l", ref)] = index
            mark = len(probe.facts)
            try:
                place = self.content(probe, self.eval(probe, target, fr))
                stored = self.content(probe, self.eval(probe, value, fr))
                held = place == stored
                if guard is not None:
                    held = z3.Implies(to_bool(self.content(probe, self.eval(probe, guard, fr))), held)
            except (Unsupported, z3.Z3Exception):
                continue
            if set(probe.vars) - set(head.vars):
                continue
            within = z3.And(start <= index, index < counter)
            head.assume(z3.ForAll([index], z3.Implies(within, held)))
            facts = list(probe.facts[mark:])
            if facts:
                head.assume(z3.ForAll([index], z3.Implies(within, z3.And(facts))))

    def checked_passes(
        self,
        before: State,
        head: State,
        s: Dict[str, Any],
        fr: Frame,
        steps: Dict[int, int],
        state_roots: Any,
        local_roots: Any,
        everything: bool,
    ) -> None:
        """
        The checks every earlier pass of a counting loop has passed.

        For a loop on i < n with i moved up by one per pass, a check the body
        makes on every pass, require(c) or if (c) revert, before any break,
        continue, return or change of i, and on values the loop does not
        write, held on each earlier pass, since a pass that fails it reverts.
        At the head this gives: for every j from the start of i up to i - 1,
        the check with j for i. The facts the engine records when it reads the
        check's values, such as type bounds, hold for every such j too and are
        added as a separate fact, so a proof about one part of a check does
        not need the facts about the other part. A check whose reading creates
        new values is left out. The facts are added only when loop_checks is set.
        """
        condition = s.get("condition") or {}
        if condition.get("nodeType") != "BinaryOperation" or condition.get("operator") not in ("<", "<="):
            return
        counter_node = condition.get("leftExpression") or {}
        ref = counter_node.get("referencedDeclaration") if counter_node.get("nodeType") == "Identifier" else None
        if ref is None or steps.get(ref) != 1:
            return
        start, counter = before.vars.get(("l", ref)), head.vars.get(("l", ref))
        if not (z3.is_expr(start) and z3.is_int(start) and z3.is_expr(counter) and z3.is_int(counter)):
            return
        body = s.get("body") or {}
        statements = (body.get("statements") or []) if body.get("nodeType") == "Block" else [body]
        for statement in statements:
            if any(n.get("nodeType") in ("Break", "Continue", "Return") for n in walk(statement)):
                return
            if any(_writes_local(n, ref) for n in walk(statement)):
                return
            check, positive = None, True
            call = statement.get("expression") or {}
            callee = call.get("expression") or {}
            if statement.get("nodeType") == "ExpressionStatement" and callee.get("name") == "require" and call.get("arguments"):
                check = call["arguments"][0]
            elif statement.get("nodeType") == "IfStatement" and statement.get("falseBody") is None and _revert_branch(statement.get("trueBody")):
                check, positive = statement.get("condition"), False
            if check is None or not self._fixed_in_loop(check, ref, state_roots, local_roots, everything):
                continue
            index = z3.Int(f"pass_{s['id']}_{statement['id']}")
            probe = head.copy()
            probe.vars[("l", ref)] = index
            mark = len(probe.facts)
            try:
                value = to_bool(self.content(probe, self.eval(probe, check, fr)))
            except Unsupported:
                continue
            if set(probe.vars) - set(head.vars):
                continue
            held = value if positive else z3.Not(value)
            within = z3.And(start <= index, index < counter)
            head.assume(z3.ForAll([index], z3.Implies(within, held)))
            facts = list(probe.facts[mark:])
            if facts:
                head.assume(z3.ForAll([index], z3.Implies(within, z3.And(facts))))

    def _leaves_root(self, call: Dict[str, Any], root: int, depth: int) -> bool:
        """
        Whether a call cannot write the state variable root: a call to a view
        or pure function, or to an internal function whose body, and the
        internal functions it calls, neither writes root nor uses assembly
        nor calls anything but view or pure functions of other contracts.
        """
        callee = call.get("expression") or {}
        decl = self.program.node(callee.get("referencedDeclaration"))
        if decl is None or decl.get("nodeType") != "FunctionDefinition":
            return False
        if decl.get("stateMutability") in ("view", "pure") and not decl.get("_legacy"):
            return True
        target = self.program.called(self.contract, callee) if callee.get("nodeType") == "Identifier" else None
        if target is None or depth > 3:
            return False
        for n in walk(target.get("body") or {}):
            if n.get("nodeType") == "InlineAssembly":
                return False
            place = None
            if n.get("nodeType") == "Assignment":
                place = n.get("leftHandSide") or {}
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                place = n.get("subExpression") or {}
            if place is not None and _state_root(place, self.program) == root:
                return False
            if n.get("nodeType") == "FunctionCall" and n.get("kind") == "functionCall":
                inner = n.get("expression") or {}
                if inner.get("nodeType") == "Identifier" and inner.get("name") in ("require", "assert", "revert", "keccak256"):
                    continue
                if not self._leaves_root(n, root, depth + 1):
                    return False
        return True

    def _fixed_in_loop(self, node: Dict[str, Any], counter: int, state_roots: Any, local_roots: Any, everything: bool) -> bool:
        """Whether an expression reads only the counter and values the loop does not write, with no call but a conversion."""
        for n in walk(node):
            if n.get("nodeType") == "FunctionCall" and n.get("kind") != "typeConversion":
                return False
            ref = n.get("referencedDeclaration")
            if n.get("nodeType") != "Identifier" or ref == counter:
                continue
            decl = self.program.node(ref)
            if decl is None or decl.get("nodeType") != "VariableDeclaration":
                continue
            if decl.get("stateVariable"):
                if (everything or ref in state_roots) and ref not in self.constants:
                    return False
            elif ref in local_roots:
                return False
        return True

    def bound_counter(
        self, head: State, s: Dict[str, Any], fr: Frame, steps: Dict[int, int], written: frozenset, iterations: Any
    ) -> None:
        """
        For a loop on i < n or i <= n with i moved up by one per pass, the bound i <= n (or n + 1) at the head.

        It holds from the second arrival at the head on, since every pass
        starts with the guard true. The limit must be a literal, or an
        argument or local the loop does not write.
        """
        condition = s.get("condition") or {}
        if condition.get("nodeType") != "BinaryOperation" or condition.get("operator") not in ("<", "<="):
            return
        left, right = condition.get("leftExpression") or {}, condition.get("rightExpression") or {}
        ref = left.get("referencedDeclaration") if left.get("nodeType") == "Identifier" else None
        if ref is None or steps.get(ref) != 1:
            return
        if right.get("nodeType") == "Identifier":
            decl = self.program.node(right.get("referencedDeclaration")) or {}
            if decl.get("nodeType") != "VariableDeclaration" or decl.get("stateVariable") or decl.get("id") in written:
                return
        elif right.get("nodeType") != "Literal":
            return
        counter = head.vars.get(("l", ref))
        try:
            limit = to_int(self.content(head, self.eval(head, right, fr)))
        except Unsupported:
            return
        if not (z3.is_expr(counter) and z3.is_int(counter)):
            return
        head.assume(z3.Or(iterations == 1, counter <= (limit if condition["operator"] == "<" else limit + 1)))

    def induction_steps(self, s: Dict[str, Any], fr: Frame) -> Dict[int, int]:
        """
        Local variables a loop moves by a fixed step on every pass, with the step.

        A local counts when each of its writes in the loop is x++, x--, ++x,
        --x, x += k or x -= k with k a literal, made by a statement at the top
        level of the body or by the update of a for loop, under checked
        arithmetic, and the body has no continue. Such a statement runs once
        on every pass that comes back to the head, so after n passes the local
        has moved by n steps. Under wrapping arithmetic the count could wrap,
        so nothing is claimed there, except for a counter i of a loop on
        i < n moved up by one: i is below n before the step, so the step
        cannot wrap. This also covers unchecked { ++i; } alone at the top level
        of the body.
        """
        wrapping = not self.checked or fr.unchecked
        body = s.get("body") or {}
        if any(n.get("nodeType") == "Continue" for n in walk(body)):
            return {}
        top = list(body.get("statements") or []) if body.get("nodeType") == "Block" else [body]
        if s.get("nodeType") == "ForStatement" and s.get("loopExpression") is not None:
            top.append(s["loopExpression"])

        guard = s.get("condition") or {}
        guarded = (guard.get("leftExpression") or {}).get("referencedDeclaration") if (
            guard.get("nodeType") == "BinaryOperation" and guard.get("operator") == "<"
        ) else None

        def step_of(statement: Dict[str, Any]) -> Optional[Tuple[int, int]]:
            if statement.get("nodeType") == "UncheckedBlock" and len(statement.get("statements") or []) == 1:
                inner = step_of(statement["statements"][0])
                return inner if inner is not None and inner[0] == guarded and inner[1] == 1 else None
            if statement.get("nodeType") != "ExpressionStatement":
                return None
            e = statement.get("expression") or {}
            if e.get("nodeType") == "UnaryOperation" and e.get("operator") in ("++", "--"):
                target, step = e.get("subExpression") or {}, 1 if e["operator"] == "++" else -1
            elif e.get("nodeType") == "Assignment" and e.get("operator") in ("+=", "-="):
                value = e.get("rightHandSide") or {}
                if value.get("nodeType") != "Literal" or not str(value.get("value") or "").isdigit():
                    return None
                target, step = e.get("leftHandSide") or {}, int(value["value"]) * (1 if e["operator"] == "+=" else -1)
            else:
                return None
            if target.get("nodeType") != "Identifier":
                return None
            decl = self.program.node(target.get("referencedDeclaration")) or {}
            if decl.get("nodeType") != "VariableDeclaration" or decl.get("stateVariable"):
                return None
            return target["referencedDeclaration"], step

        steps: Dict[int, int] = {}
        counted: Dict[int, int] = {}
        for statement in top:
            found = step_of(statement)
            if found is not None:
                steps[found[0]] = steps.get(found[0], 0) + found[1]
                counted[found[0]] = counted.get(found[0], 0) + 1
        inside = [s.get("body"), s.get("loopExpression"), s.get("condition")]
        for n in (m for part in inside if part for m in walk(part)):
            target = None
            if n.get("nodeType") == "Assignment":
                target = n.get("leftHandSide") or {}
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                target = n.get("subExpression") or {}
            if target is not None and target.get("nodeType") == "Identifier":
                ref = target.get("referencedDeclaration")
                if ref in counted:
                    counted[ref] -= 1
        found = {ref: step for ref, step in steps.items() if counted[ref] == 0}
        if wrapping:
            return {ref: step for ref, step in found.items() if ref == guarded and step == 1}
        return found

    def resized(self, node: Dict[str, Any]) -> Tuple[Set[int], bool]:
        """
        Storage arrays whose length a statement may change.

        A loop that only writes a[i] leaves a.length alone, so the loop head can
        keep the length it had on entry. The length changes through push, pop,
        delete or assignment of the whole array, a length assignment in old
        Solidity, or a call into a function that may do any of these. Any such
        operation through a local storage pointer makes the answer unclear,
        since the pointer could name the whole array.
        """
        out: Set[int] = set()
        unclear = False

        def whole(expr: Optional[Dict[str, Any]]) -> None:
            nonlocal unclear
            if expr is None:
                return
            if expr.get("nodeType") == "MemberAccess" and expr.get("memberName") == "length":
                expr = expr.get("expression")
            if expr is None or expr.get("nodeType") != "Identifier":
                return
            root, unknown = self.root_of(expr)
            if unknown or root is None:
                return
            if root[0] == "s":
                out.add(root[1])
            else:
                decl = self.program.node(root[1]) or {}
                unclear = unclear or decl.get("storageLocation") == "storage"

        for n in walk(node):
            kind = n.get("nodeType")
            if kind == "Assignment":
                whole(n.get("leftHandSide"))
            elif kind == "UnaryOperation" and n.get("operator") == "delete":
                whole(n.get("subExpression"))
            elif kind == "InlineAssembly":
                unclear = True
            elif kind == "FunctionCall":
                callee = n.get("expression") or {}
                if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in ("push", "pop"):
                    whole(callee.get("expression"))
                    continue
                effect = self.call_effect(n, set())
                if effect is not None:
                    out |= set(effect[0])
                    unclear = unclear or effect[1]
        return out, unclear

    def havoc_ref_root(self, st: State, ref: Ref) -> None:
        if ref.root[0] == "s":
            decl = self.program.node(ref.root[1])
            st.vars[ref.root] = self.fresh_into(st, self.type_of_decl(decl), str(decl.get("name")))
        elif ref.root[0] == "m":
            current = st.vars.get(ref.root)
            t = getattr(current, "type", None)
            if t is None:
                raise Unsupported("memory slot of unknown type")
            st.vars[ref.root] = self.fresh_into(st, t, f"mem{ref.root[1]}")

    def root_of(self, expr: Optional[Dict[str, Any]]) -> Tuple[Optional[Tuple[str, int]], bool]:
        node = expr
        while node is not None:
            kind = node.get("nodeType")
            if kind == "IndexAccess":
                node = node.get("baseExpression")
            elif kind == "MemberAccess":
                node = node.get("expression")
            elif kind == "TupleExpression" and len(node.get("components") or []) == 1:
                node = node["components"][0]
            elif kind == "Identifier":
                decl = self.program.node(node.get("referencedDeclaration"))
                if decl is None or decl.get("nodeType") != "VariableDeclaration":
                    return None, False
                if decl.get("stateVariable"):
                    return ("s", decl["id"]), False
                return ("l", decl["id"]), False
            else:
                return None, True
        return None, False

    def modified(self, node: Dict[str, Any], active: Optional[Set[int]] = None) -> Tuple[frozenset, frozenset, bool, bool]:
        key = node.get("id")
        if isinstance(key, int) and key in self._modified and active is None:
            return self._modified[key]
        active = set(active or ())
        if isinstance(key, int):
            active.add(key)
        state_roots: Set[int] = set()
        local_roots: Set[int] = set()
        everything = False
        balance = False

        def note(expr: Optional[Dict[str, Any]]) -> None:
            nonlocal everything
            if expr is None:
                return
            if expr.get("nodeType") == "TupleExpression" and len(expr.get("components") or []) > 1:
                for part in expr.get("components") or []:
                    note(part)
                return
            root, unknown = self.root_of(expr)
            if unknown:
                base = expr
                while base is not None and base.get("nodeType") in ("IndexAccess", "MemberAccess"):
                    base = base.get("baseExpression") if base.get("nodeType") == "IndexAccess" else base.get("expression")
                origins, unclear = self.storage_origin(base) if base is not None and base.get("nodeType") in (
                    "FunctionCall",
                    "Conditional",
                ) else ([], True)
                if unclear:
                    everything = True
                for kind, ident in origins:
                    (state_roots if kind == "s" else local_roots).add(ident)
            elif root is not None:
                (state_roots if root[0] == "s" else local_roots).add(root[1])

        for n in walk(node):
            kind = n.get("nodeType")
            if kind == "Assignment":
                note(n.get("leftHandSide"))
            elif kind == "UnaryOperation" and n.get("operator") in ("++", "--", "delete"):
                note(n.get("subExpression"))
            elif kind == "InlineAssembly":
                everything = True
            elif kind == "FunctionCall":
                effect = self.call_effect(n, active)
                if effect is None:
                    continue
                roots, all_state, pays, written_args = effect
                state_roots |= roots
                everything = everything or all_state
                balance = balance or pays
                for argument in written_args:
                    note(argument)
        result = (frozenset(state_roots), frozenset(local_roots), everything, balance)
        if isinstance(key, int) and len(active) == 1:
            self._modified[key] = result
        return result

    def pointer_targets(self, node: Dict[str, Any], local_ids: Iterable[int], depth: int = 0) -> Tuple[frozenset, bool]:
        """
        State variables that local storage pointers of a function may name.

        A write through a local storage pointer changes the state variable the
        pointer was bound to, which the root of the written expression does
        not show. The pointer is followed to the expressions it was bound or
        assigned to. A parameter is left to the caller, which already counts
        the argument it passed. A pointer bound to anything that cannot be
        followed makes the answer unknown.
        """
        roots, unknown, _ = self._follow_pointers(node, local_ids, depth)
        return roots, unknown

    def _follow_pointers(
        self, node: Dict[str, Any], local_ids: Iterable[int], depth: int
    ) -> Tuple[frozenset, bool, Set[int]]:
        params: Set[int] = {
            decl["id"]
            for decl in (node.get("parameters") or {}).get("parameters") or []
            if isinstance(decl.get("id"), int)
        }
        sources: Dict[int, List[Optional[Dict[str, Any]]]] = {}
        for n in walk(node):
            kind = n.get("nodeType")
            if kind == "VariableDeclarationStatement":
                decls = n.get("declarations") or []
                for decl in decls:
                    if decl is None or not isinstance(decl.get("id"), int):
                        continue
                    sources.setdefault(decl["id"], []).append(n.get("initialValue") if len(decls) == 1 else None)
            elif kind == "Assignment" and n.get("operator") == "=":
                lhs = n.get("leftHandSide") or {}
                if lhs.get("nodeType") == "Identifier" and isinstance(lhs.get("referencedDeclaration"), int):
                    sources.setdefault(lhs["referencedDeclaration"], []).append(n.get("rightHandSide"))
                elif lhs.get("nodeType") == "TupleExpression":
                    for part in lhs.get("components") or []:
                        if part and part.get("nodeType") == "Identifier" and isinstance(part.get("referencedDeclaration"), int):
                            sources.setdefault(part["referencedDeclaration"], []).append(None)
        roots: Set[int] = set()
        reached: Set[int] = set()
        unknown = False
        seen: Set[int] = set()
        stack = list(local_ids)
        while stack:
            lid = stack.pop()
            if lid in seen:
                continue
            seen.add(lid)
            decl = self.program.node(lid) or {}
            if decl.get("storageLocation") != "storage":
                continue
            if lid in params:
                reached.add(lid)
            found = sources.get(lid)
            if not found:
                if lid not in params:
                    unknown = True
                continue
            for expr in found:
                more, unclear = self.storage_origin(expr, depth)
                unknown = unknown or unclear
                for kind, ident in more:
                    if kind == "s":
                        roots.add(ident)
                    else:
                        stack.append(ident)
        return frozenset(roots), unknown, reached

    def storage_origin(self, expr: Optional[Dict[str, Any]], depth: int = 0) -> Tuple[List[Tuple[str, int]], bool]:
        """
        The state variables, or local pointers, a storage reference expression may name.
        """
        if expr is None:
            return [], True
        kind = expr.get("nodeType")
        if kind == "Conditional":
            left, a = self.storage_origin(expr.get("trueExpression"), depth)
            right, b = self.storage_origin(expr.get("falseExpression"), depth)
            return left + right, a or b
        if kind == "TupleExpression" and len(expr.get("components") or []) == 1:
            return self.storage_origin(expr["components"][0], depth)
        if kind in ("IndexAccess", "MemberAccess"):
            base = expr.get("baseExpression") if kind == "IndexAccess" else expr.get("expression")
            if base is not None and base.get("nodeType") in ("FunctionCall", "Conditional", "IndexAccess", "MemberAccess"):
                root, unknown = self.root_of(expr)
                if not unknown and root is not None:
                    return [root], False
                return self.storage_origin(base, depth)
        if kind == "FunctionCall":
            return self._returned_storage(expr, depth)
        root, unknown = self.root_of(expr)
        if unknown or root is None:
            return [], True
        return [root], False

    def _returned_storage(self, call: Dict[str, Any], depth: int) -> Tuple[List[Tuple[str, int]], bool]:
        if call.get("kind") != "functionCall" or depth >= 4:
            return [], True
        callee = call.get("expression") or {}
        decl = self.program.called(self.contract, callee)
        if decl is None:
            return [], True
        arguments = list(call.get("arguments") or [])
        owner = self.program.owner(decl["id"])
        if callee.get("nodeType") == "MemberAccess" and owner is not None and owner.get("contractKind") == "library":
            base = callee.get("expression") or {}
            base_decl = self.program.node(base.get("referencedDeclaration"))
            if not (base_decl is not None and base_decl.get("nodeType") == "ContractDefinition"):
                arguments = [base] + arguments
        params = [d for d in (decl.get("parameters") or {}).get("parameters") or []]
        by_param = {p.get("id"): a for p, a in zip(params, arguments)}
        origins: List[Tuple[str, int]] = []
        unclear = False
        returns_value = any(
            n.get("nodeType") == "Return" and n.get("expression") is not None for n in walk(decl.get("body"))
        )
        assigned = {
            (n.get("leftHandSide") or {}).get("referencedDeclaration")
            for n in walk(decl.get("body"))
            if n.get("nodeType") == "Assignment"
        }
        pending: List[int] = [
            d["id"]
            for d in (decl.get("returnParameters") or {}).get("parameters") or []
            if isinstance(d.get("id"), int) and d.get("name") and (not returns_value or d["id"] in assigned)
        ]
        for n in walk(decl.get("body")):
            if n.get("nodeType") == "InlineAssembly":
                unclear = True
            if n.get("nodeType") == "Return" and n.get("expression") is not None:
                more, why = self.storage_origin(n["expression"], depth + 1)
                unclear = unclear or why
                for kind, ident in more:
                    if kind == "s":
                        origins.append((kind, ident))
                    else:
                        pending.append(ident)
        roots, why, reached = self._follow_pointers(decl, pending, depth + 1)
        unclear = unclear or why
        origins += [("s", r) for r in roots]
        for pid in reached:
            argument = by_param.get(pid)
            more, why = self.storage_origin(argument, depth + 1)
            unclear = unclear or why
            for kind, ident in more:
                origins.append((kind, ident))
        return origins, unclear

    def call_effect(self, call: Dict[str, Any], active: Set[int]):
        if call.get("kind") != "functionCall":
            return None
        callee = call.get("expression") or {}
        if callee.get("nodeType") == "FunctionCallOptions":
            callee = callee.get("expression") or {}
        while (
            callee.get("nodeType") == "FunctionCall"
            and (callee.get("expression") or {}).get("nodeType") == "MemberAccess"
            and (callee.get("expression") or {}).get("memberName") in ("value", "gas")
        ):
            callee = (callee.get("expression") or {}).get("expression") or {}
        arguments = call.get("arguments") or []
        if callee.get("nodeType") == "NewExpression":
            if is_reference_type(type_string(call)):
                return None
            return frozenset(), not self.own_writes_only, True, []
        decl = self.program.node(callee.get("referencedDeclaration"))
        if callee.get("nodeType") == "MemberAccess":
            member = callee.get("memberName")
            base_type = type_string(callee.get("expression"))
            if member in ("push", "pop") and is_reference_type(base_type):
                root, unknown = self.root_of(callee.get("expression"))
                if unknown:
                    return frozenset(), True, False, []
                return (frozenset([root[1]]) if root and root[0] == "s" else frozenset()), False, False, [callee.get("expression")]
            if base_type.startswith("address"):
                if member in ("transfer", "send"):
                    return frozenset(), False, True, []
                if member == "staticcall":
                    return None
                if member == "call":
                    return frozenset(), not self.own_writes_only, True, []
                if member in ("delegatecall", "callcode"):
                    return frozenset(), True, True, []
        if decl is not None and decl.get("nodeType") == "FunctionDefinition":
            owner = self.program.owner(decl["id"])
            internal = (
                callee.get("nodeType") == "Identifier"
                or (owner is not None and owner.get("contractKind") == "library")
                or self.is_super_or_base(callee)
            )
            if not internal:
                if decl.get("stateMutability") in ("view", "pure"):
                    return None
                return frozenset(), not self.own_writes_only, True, []
            target = self.program.resolve_function(self.contract, decl) if callee.get("nodeType") == "Identifier" else decl
            if target.get("body") is None:
                return frozenset(), True, True, []
            if target["id"] in active:
                return frozenset(), True, True, []
            roots, local_roots, everything, pays = self.modified(target, active)
            pointed, unclear = self.pointer_targets(target, local_roots)
            roots |= pointed
            everything = everything or unclear
            for invocation in target.get("modifiers") or []:
                mod_decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
                if mod_decl is not None and mod_decl.get("nodeType") == "ModifierDefinition":
                    resolved = self.program.resolve_modifier(self.contract, mod_decl)
                    mod_roots, mod_locals, mod_all, mod_pays = self.modified(resolved, active)
                    pointed, unclear = self.pointer_targets(resolved, mod_locals)
                    roots |= mod_roots | pointed
                    everything = everything or mod_all or unclear
                    pays = pays or mod_pays
            params = (target.get("parameters") or {}).get("parameters") or []
            written = [a for a, p in zip(arguments, params) if is_reference_type(type_string(p))]
            if callee.get("nodeType") == "MemberAccess" and owner is not None and owner.get("contractKind") == "library":
                written.append(callee.get("expression"))
            return frozenset(roots), everything, pays, written
        indirect = (decl is not None and decl.get("nodeType") == "VariableDeclaration") or callee.get("nodeType") in (
            "IndexAccess",
            "Conditional",
            "FunctionCall",
            "TupleExpression",
        )
        callee_type = type_string(callee)
        if indirect and callee_type.startswith("function "):
            if " pure" in callee_type or " view" in callee_type:
                return None
            if " external" in callee_type:
                return frozenset(), not self.own_writes_only, True, []
            return frozenset(), True, True, []
        return None

    def writes_of_entry(self, fn: Dict[str, Any]) -> Tuple[frozenset, bool, bool]:
        """
        State a public function may write, with its modifiers and storage pointers.

        Returns the written state variables, whether the set is unknown, and
        whether the function may change the contract's balance.
        """
        roots, local_roots, everything, pays = self.modified(fn)
        pointed, unclear = self.pointer_targets(fn, local_roots)
        written = set(roots) | set(pointed)
        everything = everything or unclear
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "ModifierDefinition":
                continue
            resolved = self.program.resolve_modifier(self.contract, decl)
            mod_roots, mod_locals, mod_all, mod_pays = self.modified(resolved)
            pointed, unclear = self.pointer_targets(resolved, mod_locals)
            written |= set(mod_roots) | set(pointed)
            everything = everything or mod_all or unclear
            pays = pays or mod_pays
            for argument in invocation.get("arguments") or []:
                for n in walk(argument):
                    if n.get("nodeType") == "FunctionCall":
                        effect = self.call_effect(n, set())
                        if effect is not None:
                            written |= set(effect[0])
                            everything = everything or effect[1]
                            pays = pays or effect[2]
        return frozenset(written), everything, pays

    def is_super_or_base(self, callee: Dict[str, Any]) -> bool:
        if callee.get("nodeType") != "MemberAccess":
            return False
        base = callee.get("expression") or {}
        if base.get("nodeType") != "Identifier":
            return False
        if base.get("name") == "super":
            return True
        decl = self.program.node(base.get("referencedDeclaration"))
        return decl is not None and decl.get("nodeType") == "ContractDefinition"

    def declared_in(self, fn: Dict[str, Any]) -> List[int]:
        key = fn["id"]
        if key not in self._decls_in:
            self._decls_in[key] = [
                n["id"] for n in walk(fn) if n.get("nodeType") == "VariableDeclaration" and isinstance(n.get("id"), int)
            ]
        return self._decls_in[key]

    def const_value(self, node: Optional[Dict[str, Any]]) -> Optional[int]:
        if node is None:
            return None
        ts = type_string(node)
        match = re.fullmatch(r"int_const (-?\d+)", ts)
        if match:
            return int(match.group(1))
        kind = node.get("nodeType")
        if kind == "Literal" and node.get("kind") == "number":
            return literal_int(node)
        if kind == "TupleExpression" and len(node.get("components") or []) == 1:
            return self.const_value(node["components"][0])
        if kind == "MemberAccess" and node.get("memberName") in ("max", "min"):
            bounds = type_bounds(node.get("expression") or {})
            if bounds is not None:
                return bounds[1] if node["memberName"] == "max" else bounds[0]
        if kind == "UnaryOperation" and node.get("operator") == "-":
            inner = self.const_value(node.get("subExpression"))
            return None if inner is None else -inner
        if kind == "BinaryOperation":
            a = self.const_value(node.get("leftExpression"))
            b = self.const_value(node.get("rightExpression"))
            if a is None or b is None:
                return None
            op = node.get("operator")
            try:
                if op == "+":
                    return a + b
                if op == "-":
                    return a - b
                if op == "*":
                    return a * b
                if op == "/":
                    return tdiv(a, b)
                if op == "%":
                    return a - b * tdiv(a, b)
                if op == "**":
                    return a**b if 0 <= b <= 4096 else None
                if op == "<<":
                    return a << b
                if op == ">>":
                    return a >> b
                if op == "&":
                    return a & b
                if op == "|":
                    return a | b
                if op == "^":
                    return a ^ b
            except ZeroDivisionError:
                return None
            return None
        if kind == "Identifier":
            decl = self.program.node(node.get("referencedDeclaration"))
            if decl is not None and (decl.get("constant") or decl.get("mutability") == "constant") and decl.get("value"):
                return self.const_value(decl["value"])
            return None
        if kind == "MemberAccess" and node.get("memberName") in ("max", "min"):
            inner = node.get("expression") or {}
            if inner.get("nodeType") == "FunctionCall" and (inner.get("expression") or {}).get("name") == "type":
                arg_type = type_string((inner.get("arguments") or [None])[0])
                target = scalar_type(arg_type.replace("type(", "").rstrip(")"))
                if target is not None and target.is_int:
                    lo, hi = target.bounds()
                    return hi if node["memberName"] == "max" else lo
            return None
        if kind == "FunctionCall" and node.get("kind") == "typeConversion":
            inner = self.const_value((node.get("arguments") or [None])[0])
            target = scalar_type(ts)
            if inner is None or target is None or not target.is_int:
                return None
            return python_wrap(inner, target)
        return None

    def eval(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        kind = e.get("nodeType")
        ts = type_string(e)
        if ts.startswith("int_const") or ts.startswith("rational_const"):
            value = self.const_value(e)
            if value is None:
                raise Unsupported("constant expression that is not an integer")
            return z3.IntVal(value)
        if kind == "Literal":
            return self.eval_literal(st, e)
        if kind == "Identifier":
            return self.eval_identifier(st, e, fr)
        if kind == "IndexAccess":
            return self.eval_index(st, e, fr)
        if kind == "MemberAccess":
            return self.eval_member(st, e, fr)
        if kind == "FunctionCall":
            return self.eval_call(st, e, fr)
        if kind == "Assignment":
            return self.eval_assignment(st, e, fr)
        if kind == "UnaryOperation":
            return self.eval_unary(st, e, fr)
        if kind == "BinaryOperation":
            return self.eval_binary(st, e, fr)
        if kind == "Conditional":
            return self.eval_conditional(st, e, fr)
        if kind == "TupleExpression":
            parts = e.get("components") or []
            if e.get("isInlineArray"):
                values = [to_int(self.content(st, self.eval(st, p, fr))) for p in parts]
                t = SType("array", value=self.type_from_string(type_string(parts[0])) if parts else UINT256, length=len(values))
                elem = z3.K(z3.IntSort(), z3.IntVal(0))
                for index, value in enumerate(values):
                    elem = z3.Store(elem, z3.IntVal(index), value)
                return self.new_slot(st, Arr(t, z3.IntVal(len(values)), elem, sum(values) if values else z3.IntVal(0)))
            if len(parts) == 1:
                return self.eval(st, parts[0], fr)
            return tuple(None if p is None else self.eval(st, p, fr) for p in parts)
        if kind == "ElementaryTypeNameExpression":
            return None
        if kind == "IndexRangeAccess":
            return self.new_slot(st, self.fresh_into(st, DYNAMIC_BYTES, "slice"))
        raise Unsupported(f"expression {kind}")

    def eval_literal(self, st: State, e: Dict[str, Any]) -> Any:
        if e.get("kind") == "bool":
            return z3.BoolVal(e.get("value") == "true")
        if e.get("kind") == "number":
            value = literal_int(e)
            if value is None:
                raise Unsupported("non-integer literal")
            return z3.IntVal(value)
        text = e.get("value")
        length = len(str(text).encode()) if text is not None else len(str(e.get("hexValue") or "")) // 2
        elem, _ = self.fresh(BYTE, "literal", 1)
        return self.new_slot(st, Arr(DYNAMIC_BYTES, z3.IntVal(length), elem))

    def eval_identifier(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        name = e.get("name")
        decl = self.program.node(e.get("referencedDeclaration"))
        if decl is None:
            if name == "this":
                return self.this
            if name == "now":
                return self.global_value(st, "block.timestamp")
            if name in LEGACY_BUILTINS:
                raise Unsupported(f"{name} used as a value")
            raise Unsupported(f"identifier {name}")
        if decl.get("nodeType") != "VariableDeclaration":
            raise Unsupported(f"identifier {name} used as a value")
        if decl["id"] in self.constants or (is_constant_decl(decl) and decl.get("value") is not None):
            value = self.const_value(decl.get("value"))
            if value is not None:
                return z3.IntVal(value)
            value = fixed_bytes_literal(decl)
            if value is not None:
                return z3.IntVal(value)
            return self.eval(st, decl["value"], fr)
        if decl.get("stateVariable"):
            ref = Ref(("s", decl["id"]))
            if is_reference_type(type_string(e)) or self.type_of_decl(decl).kind in ("array", "mapping", "struct"):
                return ref
            return self.read(st, ref)
        key = ("l", decl["id"])
        if key not in st.vars:
            raise Unsupported(f"local {name} read before it is bound")
        return st.vars[key]

    def lvalue(self, st: State, e: Dict[str, Any], fr: Frame) -> Ref:
        kind = e.get("nodeType")
        if kind == "Identifier":
            decl = self.program.node(e.get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "VariableDeclaration":
                raise Unsupported(f"cannot assign to {e.get('name')}")
            if decl.get("stateVariable"):
                return Ref(("s", decl["id"]))
            current = st.vars.get(("l", decl["id"]))
            if isinstance(current, Ref):
                return current
            return Ref(("l", decl["id"]))
        if kind == "IndexAccess":
            base = self.lvalue_or_temp(st, e["baseExpression"], fr)
            if e.get("indexExpression") is None:
                raise Unsupported("index access without an index")
            key = self.key_of(self.content(st, self.eval(st, e["indexExpression"], fr)))
            container = self.read(st, base)
            if isinstance(container, Arr):
                st.assume(key >= 0)
                st.assume(key < container.length)
            elif not isinstance(container, Map):
                raise Unsupported("index into a value that is not an array or mapping")
            return base.extend(("i", key))
        if kind == "MemberAccess":
            base = self.lvalue_or_temp(st, e["expression"], fr)
            member = e.get("memberName")
            if member == "length":
                return base.extend(("len",))
            return base.extend(("f", member))
        if kind == "TupleExpression" and len(e.get("components") or []) == 1:
            return self.lvalue(st, e["components"][0], fr)
        value = self.eval(st, e, fr)
        if isinstance(value, Ref):
            return value
        return self.new_slot(st, value)

    def lvalue_or_temp(self, st: State, e: Dict[str, Any], fr: Frame) -> Ref:
        if e.get("nodeType") in ("Identifier", "IndexAccess", "MemberAccess", "TupleExpression"):
            return self.lvalue(st, e, fr)
        value = self.eval(st, e, fr)
        if isinstance(value, Ref):
            return value
        return self.new_slot(st, value)

    def key_of(self, value: Any) -> Any:
        """
        The key a mapping is indexed with.

        A bytes or string key is replaced by an uninterpreted function of its
        length and contents, so equal keys give equal entries; distinct keys
        may share an entry, which only adds behaviours the proof must cover.
        """
        if z3.is_expr(value) and z3.is_bool(value):
            return to_int(value)
        if z3.is_expr(value) and z3.is_int(value):
            return value
        if isinstance(value, Arr) and z3.is_expr(value.length) and z3.is_array(value.elem):
            sort = value.elem.sort()
            label = sort.sexpr()
            if label not in self.byte_keys:
                self.byte_keys[label] = z3.Function(f"bytes_key_{len(self.byte_keys)}", z3.IntSort(), sort, z3.IntSort())
            return self.byte_keys[label](to_int(value.length), value.elem)
        raise Unsupported("mapping key that is not a value type")

    def element_facts(self, st: State, container: Any, value: Any, t: Optional[SType], key: Any = None) -> None:
        if t is not None:
            for fact in self.bounded(value, t):
                st.assume(fact)
        if (
            isinstance(container, (Arr, Map))
            and container.total is not None
            and container.type.value is not None
            and container.type.value.unsigned
            and z3.is_expr(value)
            and z3.is_int(value)
        ):
            if isinstance(container, Arr):
                if key is None:
                    return
                st.assume(z3.Implies(z3.And(key >= 0, key < container.length), value <= container.total))
            else:
                st.assume(value <= container.total)

    def eval_index(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        base_type = type_string(e.get("baseExpression"))
        fixed = re.fullmatch(r"bytes(\d+)", base_type.strip())
        if fixed:
            self.eval(st, e["baseExpression"], fr)
            self.eval(st, e["indexExpression"], fr)
            return self.fresh_into(st, BYTE, "byte")
        ref = self.lvalue(st, e, fr)
        if is_reference_type(type_string(e)):
            return ref
        parent = Ref(ref.root, ref.path[:-1])
        container = self.read(st, parent)
        value = element(container, ref.path[-1][1])
        self.element_facts(st, container, value, scalar_type(type_string(e)), ref.path[-1][1])
        if ref.root in self.initial_storage and z3.is_expr(value) and z3.is_int(value):
            self.bound_initial(ref)
        return value

    def is_this(self, e: Optional[Dict[str, Any]]) -> bool:
        if not e:
            return False
        if e.get("nodeType") == "Identifier" and e.get("name") == "this":
            return True
        if e.get("nodeType") == "FunctionCall" and e.get("kind") == "typeConversion":
            return self.is_this((e.get("arguments") or [None])[0])
        return False

    def eval_member(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        base = e.get("expression") or {}
        member = e.get("memberName")
        base_name = base.get("name") if base.get("nodeType") == "Identifier" else None
        if base_name in ("msg", "block", "tx") and self.program.node(base.get("referencedDeclaration")) is None:
            if f"{base_name}.{member}" in GLOBAL_TYPES:
                return self.global_value(st, f"{base_name}.{member}")
            if base_name == "msg" and member == "gas":
                return self.fresh_into(st, UINT256, "gas")
            if base_name == "msg" and member == "data":
                return self.new_slot(st, self.fresh_into(st, DYNAMIC_BYTES, "msg.data"))
            raise Unsupported(f"{base_name}.{member}")
        constant = self.const_value(e)
        if constant is not None and member in ("max", "min"):
            return z3.IntVal(constant)
        decl = self.program.node(e.get("referencedDeclaration"))
        if decl is not None and decl.get("nodeType") == "EnumValue":
            enum = self.program.node(self.program.parents.get(decl["id"]))
            members = [m["id"] for m in (enum or {}).get("members") or []]
            return z3.IntVal(members.index(decl["id"]))
        if decl is None and type_string(base).startswith("type(enum "):
            enum = self.program.node(base.get("referencedDeclaration"))
            names = [m.get("name") for m in (enum or {}).get("members") or []]
            if member in names:
                return z3.IntVal(names.index(member))
        if decl is not None and decl.get("nodeType") == "VariableDeclaration" and (
            decl["id"] in self.constants or (is_constant_decl(decl) and decl.get("value") is not None)
        ):
            return self.eval_identifier(st, {"nodeType": "Identifier", "name": decl.get("name"), "referencedDeclaration": decl["id"]}, fr)
        if member == "balance" and (type_string(base).startswith("address") or type_string(base).startswith("contract ")):
            if self.is_this(base):
                return st.vars.setdefault(("g", "balance"), self.fresh_into(st, UINT256, "balance_of_this"))
            self.eval(st, base, fr)
            return self.fresh_into(st, UINT256, "balance")
        if member in ("code", "codehash", "selector", "interfaceId", "creationCode", "runtimeCode", "name"):
            return self.fresh_into(st, UINT256, member)
        base_type = type_string(base)
        if member == "length":
            fixed = re.fullmatch(r"bytes(\d+)", base_type.strip())
            if fixed:
                return z3.IntVal(int(fixed.group(1)))
            container = self.content(st, self.eval(st, base, fr))
            if z3.is_expr(container) and base_type.split(" ")[0] in ("bytes", "string"):
                key = ("g", "bytes_length", container.get_id())
                if key not in st.vars:
                    st.vars[key] = self.fresh_into(st, UINT256, "length")
                return st.vars[key]
            if not isinstance(container, Arr):
                raise Unsupported("length of a value that is not an array")
            return container.length
        if base_type.startswith("struct "):
            ref = self.lvalue(st, e, fr)
            if is_reference_type(type_string(e)):
                return ref
            value = self.read(st, ref)
            for fact in self.bounded(value, scalar_type(type_string(e)) or UINT256):
                st.assume(fact)
            return value
        raise Unsupported(f"member {member} of {base_type}")

    def eval_assignment(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        op = e.get("operator")
        lhs = e["leftHandSide"]
        rhs = e["rightHandSide"]
        if op == "=" and lhs.get("nodeType") == "TupleExpression" and len(lhs.get("components") or []) > 1:
            values = self.eval(st, rhs, fr)
            if not isinstance(values, tuple):
                raise Unsupported("tuple assignment from a single value")
            values = tuple(self.content(st, v) if not isinstance(v, Ref) or v.root[0] != "m" else v for v in values)
            for target, value in zip(lhs["components"], values):
                if target is not None:
                    self.assign_to(st, target, value, fr)
            return values
        if op == "=":
            value = self.eval(st, rhs, fr)
            return self.assign_to(st, lhs, value, fr)
        ref = self.lvalue(st, lhs, fr)
        old = to_int(self.read(st, ref))
        right = to_int(self.content(st, self.eval(st, rhs, fr)))
        t = self.type_from_string(type_string(lhs))
        new = self.arith(st, op[:-1], old, right, t, fr, at=src_offset(e))
        self.write(st, ref, new)
        return new

    def assign_to(self, st: State, target: Dict[str, Any], value: Any, fr: Frame) -> Any:
        if target.get("nodeType") == "Identifier":
            decl = self.program.node(target.get("referencedDeclaration"))
            if decl is not None and decl.get("nodeType") == "VariableDeclaration" and not decl.get("stateVariable"):
                key = ("l", decl["id"])
                if points_to_storage(decl):
                    if not isinstance(value, Ref):
                        raise Unsupported("storage pointer assigned a value")
                    st.vars[key] = value
                    return value
                t = self.type_of_decl(decl)
                if t.kind in ("array", "struct", "mapping"):
                    if isinstance(value, Ref) and value.root[0] == "m":
                        st.vars[key] = value
                    else:
                        st.vars[key] = self.new_slot(st, self.content(st, value))
                    return st.vars[key]
                st.vars[key] = self.coerce(self.content(st, value), t)
                return st.vars[key]
        ref = self.lvalue(st, target, fr)
        content = self.content(st, value)
        t = scalar_type(type_string(target))
        if t is not None:
            content = self.coerce(content, t)
        self.write(st, ref, content)
        return content

    def wrap(self, value: Any, t: SType) -> Any:
        return bv_wrap(value, t) if self.arithmetic == "bv" else wrap(value, t)

    def bv_arith(self, st: State, op: str, a: Any, b: Any, t: SType, checked: bool) -> Any:
        if op in ("/", "%"):
            st.assume(b != 0)
        bits = t.bits
        if op in ("<<", ">>"):
            st.assume(b >= 0)
            b = z3.If(b >= bits, z3.IntVal(bits), b)
        result, safe = bv_operation(op, z3.Int2BV(a, bits), z3.Int2BV(b, bits), t.signed)
        if checked:
            for fact in safe:
                st.assume(fact)
        value = self.symbol(f"bv_{op_name(op)}", z3.IntSort())
        definition = value == z3.BV2Int(result, is_signed=t.signed)
        self.bitvector_definitions[definition.get_id()] = definition
        if op in ("+", "-", "*") or (op in ("/", "%") and not t.signed):
            self.restated_definitions.add(definition.get_id())
        st.assume(definition)
        for fact in self.integer_reading(op, a, b, value, t, checked):
            st.assume(fact)
        return value

    def integer_reading(self, op: str, a: Any, b: Any, value: Any, t: SType, checked: bool) -> List[Any]:
        """
        What a bit-vector result means as an integer.

        These facts follow from the bit-vector operation and the operand
        ranges, so adding them changes nothing about which states are
        possible. They let the solver reason about the result with integer
        arithmetic, which is much cheaper than unfolding the conversion
        between integers and bit-vectors.
        """
        lo, hi = t.bounds()
        facts = [value >= lo, value <= hi]
        if op in ("+", "-", "*"):
            exact = a + b if op == "+" else a - b if op == "-" else a * b
            facts.append(value == (exact if checked else wrap(exact, t)))
        elif op in ("/", "%") and t.signed:
            quotient = sdiv(a, b)
            exact = quotient if op == "/" else a - b * quotient
            facts.append(z3.Implies(z3.Not(z3.And(a == lo, b == -1)), value == exact))
        elif op in ("/", "%"):
            facts.append(value == (a / b if op == "/" else a % b))
        elif op == "&" and t.unsigned:
            facts += [value <= a, value <= b]
        elif op == "|" and t.unsigned:
            facts += [value >= a, value >= b]
        return facts

    def note_wrap(self, st: State, op: str, a: Any, b: Any, t: SType, at: Optional[int]) -> None:
        """
        Record, under the operation's offset, whether an unchecked + - * wrapped.

        The flag says whether the exact result left the type's range on this
        path; an operation that runs more than once, in an internal function
        called twice for instance, has wrapped if any run did.
        """
        if at is None or op not in WRAPPING_OPS or not t.unsigned or not t.bits:
            return
        exact = a + b if op == "+" else a - b if op == "-" else a * b
        wrapped = z3.Or(exact < 0, exact > t.bounds()[1])
        key = ("wrap", at)
        st.vars[key] = z3.Or(st.vars[key], wrapped) if key in st.vars else wrapped

    def arith(self, st: State, op: str, a: Any, b: Any, t: SType, fr: Frame, at: Optional[int] = None) -> Any:
        checked = self.checked and not fr.unchecked
        if not checked:
            self.note_wrap(st, op, a, b, t, at)
        if self.arithmetic == "bv" and op in BITVECTOR_OPS and t.is_int and t.bits:
            if not checked or t.signed or op in BIT_LEVEL_OPS:
                return self.bv_arith(st, op, a, b, t, checked)
        if op == "+":
            result = a + b
        elif op == "-":
            result = a - b
        elif op == "*":
            result = a * b
        elif op == "/":
            st.assume(b != 0)
            result = sdiv(a, b) if t.signed else a / b
        elif op == "%":
            st.assume(b != 0)
            result = a - b * sdiv(a, b) if t.signed else a % b
            return result
        elif op == "**":
            exponent = z3.simplify(b)
            if z3.is_int_value(exponent) and 0 <= exponent.as_long() <= 64:
                result = z3.IntVal(1)
                for _ in range(exponent.as_long()):
                    result = result * a
            else:
                return self.fresh_into(st, t, "power")
        elif op in ("<<", ">>"):
            amount = z3.simplify(b)
            if not z3.is_int_value(amount):
                return self.fresh_into(st, t, "shift")
            factor = z3.IntVal(1 << min(amount.as_long(), 512))
            if op == ">>":
                return a / factor if not t.signed else self.fresh_into(st, t, "shift")
            return self.wrap(a * factor, t)
        elif op in ("&", "|", "^"):
            mask = z3.simplify(b)
            if op == "&" and z3.is_int_value(mask) and t.unsigned:
                width = mask.as_long() + 1
                if width & (width - 1) == 0:
                    return a % width
            result = self.fresh_into(st, t, "bits")
            if t.unsigned and op == "&":
                st.assume(result <= a)
                st.assume(result <= b)
            if t.unsigned and op == "|":
                st.assume(result >= a)
                st.assume(result >= b)
            return result
        else:
            raise Unsupported(f"operator {op}")
        if checked:
            for fact in self.bounded(result, t):
                st.assume(fact)
            return result
        return self.wrap(result, t)

    def eval_unary(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        op = e.get("operator")
        sub = e["subExpression"]
        if op in ("++", "--"):
            ref = self.lvalue(st, sub, fr)
            old = to_int(self.read(st, ref))
            t = self.type_from_string(type_string(sub))
            new = self.arith(st, "+" if op == "++" else "-", old, z3.IntVal(1), t, fr, at=src_offset(e))
            self.write(st, ref, new)
            return new if e.get("prefix") else old
        if op == "delete":
            ref = self.lvalue(st, sub, fr)
            current = self.read(st, ref)
            t = getattr(current, "type", None) or scalar_type(type_string(sub)) or UINT256
            self.write(st, ref, self.default(t))
            return None
        value = self.content(st, self.eval(st, sub, fr))
        if op == "!":
            return z3.Not(to_bool(value))
        t = self.type_from_string(type_string(e))
        if op == "-":
            return self.arith(st, "-", z3.IntVal(0), to_int(value), t, fr)
        if op == "~":
            if self.arithmetic == "bv" and t.is_int and t.bits:
                return z3.BV2Int(~z3.Int2BV(to_int(value), t.bits), is_signed=t.signed)
            if t.signed:
                return -to_int(value) - 1
            return t.bounds()[1] - to_int(value)
        raise Unsupported(f"unary {op}")

    def eval_binary(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        op = e.get("operator")
        if op in ("&&", "||"):
            return self.short_circuit(st, e, fr)
        left = self.content(st, self.eval(st, e["leftExpression"], fr))
        right = self.content(st, self.eval(st, e["rightExpression"], fr))
        if op in ("==", "!="):
            if z3.is_expr(left) and z3.is_bool(left) and z3.is_expr(right) and z3.is_bool(right):
                return left == right if op == "==" else left != right
            left, right = to_int(left), to_int(right)
            return left == right if op == "==" else left != right
        if op in ("<", "<=", ">", ">="):
            left, right = to_int(left), to_int(right)
            return {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}[op]
        t = self.type_from_string(type_string(e))
        return self.arith(st, op, to_int(left), to_int(right), t, fr, at=src_offset(e))

    def short_circuit(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        op = e["operator"]
        left = to_bool(self.content(st, self.eval(st, e["leftExpression"], fr)))
        taken = st.copy()
        taken.assume(left if op == "&&" else z3.Not(left))
        marker = taken.facts
        values = dict(taken.vars)
        right = to_bool(self.content(taken, self.eval(taken, e["rightExpression"], fr)))
        result = z3.And(left, right) if op == "&&" else z3.Or(left, right)
        unchanged = taken.facts is marker and all(taken.vars.get(k) is v for k, v in values.items()) and len(taken.vars) == len(values)
        if unchanged:
            return result
        skipped = st.copy()
        skipped.assume(z3.Not(left) if op == "&&" else left)
        merged = self.merge(taken, skipped)
        if merged is None:
            st.assume(z3.BoolVal(False))
            return result
        st.become(merged)
        return result

    def eval_conditional(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        cond = to_bool(self.content(st, self.eval(st, e["condition"], fr)))
        yes = st.copy()
        yes.assume(cond)
        no = st.copy()
        no.assume(z3.Not(cond))
        a = self.eval(yes, e["trueExpression"], fr)
        b = self.eval(no, e["falseExpression"], fr)
        if isinstance(a, Ref) or isinstance(b, Ref):
            a = self.content(yes, a)
            b = self.content(no, b)
        if yes.dead:
            st.become(no)
            return b
        if no.dead:
            st.become(yes)
            return a
        g = self.guard(cond)
        merged = self.merge(yes, no)
        st.become(merged)
        if isinstance(a, (Arr, Map, Struct)):
            return self.new_slot(st, ite(g, a, b))
        if z3.is_expr(a) and z3.is_expr(b) and a.sort() != b.sort():
            a, b = to_int(a), to_int(b)
        return ite(g, a, b)

    def convert(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        argument = (e.get("arguments") or [None])[0]
        target_ts = type_string(e)
        if argument is None:
            raise Unsupported("conversion without an argument")
        if self.is_this(argument):
            return self.this
        folded = self.const_value(e)
        if folded is not None:
            return z3.IntVal(folded)
        value = self.eval(st, argument, fr)
        if is_reference_type(target_ts):
            return value
        target = scalar_type(target_ts)
        if target is not None and target.kind == "bytes" and is_reference_type(type_string(argument)):
            return self.fresh_into(st, target, "bytes_head")
        value = self.content(st, value)
        if target is None:
            enum = self.type_from_string(target_ts)
            if enum.kind == "enum":
                value = to_int(value)
                st.assume(value >= 0)
                st.assume(value <= enum.bounds()[1])
                return value
            raise Unsupported(f"conversion to {target_ts}")
        if target.kind == "bool":
            return to_bool(value)
        value = to_int(value)
        source = scalar_type(type_string(argument))
        if source is None or not source.is_int:
            return value
        if target.kind in ("address", "contract") or source.kind in ("address", "contract"):
            return value
        if source.kind == "bytes" and target.kind == "bytes":
            if target.bits < source.bits:
                return value / (1 << (source.bits - target.bits))
            return value * (1 << (target.bits - source.bits))
        if source.kind == "bytes" or target.kind == "bytes":
            return value
        if source.signed == target.signed and source.bits <= target.bits:
            return value
        lo, hi = target.bounds()
        if source.unsigned and target.signed and source.bits < target.bits:
            return value
        return self.wrap(value, target)

    def opaque(self, st: State, values: List[Any], name: str) -> Any:
        keys: List[Any] = []
        for value in values:
            value = self.content(st, value)
            if z3.is_expr(value) and (z3.is_int(value) or z3.is_bool(value)):
                keys.append(to_int(value))
            else:
                keys.append(self.fresh_into(st, UINT256, f"{name}_arg"))
        if not keys:
            return self.uf(name, 0)()
        pair = self.uf("pair", 2)
        folded = keys[0]
        for item in keys[1:]:
            folded = pair(folded, item)
        return self.uf(name, 1)(folded)

    def eval_call(self, st: State, e: Dict[str, Any], fr: Frame) -> Any:
        kind = e.get("kind")
        if kind == "typeConversion":
            return self.convert(st, e, fr)
        callee = e.get("expression") or {}
        arguments = e.get("arguments") or []
        if kind == "structConstructorCall":
            decl = self.program.node((callee or {}).get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "StructDefinition":
                raise Unsupported("struct constructor")
            t = self.type_from_definition(decl, 0)
            names = e.get("names") or [n for n, _ in t.fields]
            values = {name: self.content(st, self.eval(st, a, fr)) for name, a in zip(names, arguments)}
            fields = tuple((n, values.get(n, self.default(ft))) for n, ft in t.fields)
            return self.new_slot(st, Struct(t, fields))
        options: Dict[str, Any] = {}
        if callee.get("nodeType") == "FunctionCallOptions":
            for name, option in zip(callee.get("names") or [], callee.get("options") or []):
                options[name] = option
            callee = callee.get("expression") or {}
        while callee.get("nodeType") == "FunctionCall" and is_legacy_option(callee):
            setter = callee["expression"]
            options.setdefault(str(setter["memberName"]), (callee.get("arguments") or [None])[0])
            callee = setter.get("expression") or {}
        if callee.get("nodeType") == "NewExpression":
            return self.eval_new(st, callee, arguments, options, e, fr)
        if callee.get("nodeType") == "Identifier":
            decl = self.program.node(callee.get("referencedDeclaration"))
            if decl is None:
                return self.builtin(st, str(callee.get("name")), arguments, e, fr)
            if decl.get("nodeType") == "FunctionDefinition":
                target = self.program.resolve_function(self.contract, decl)
                values = [self.eval(st, a, fr) for a in arguments]
                return self.invoke(st, target, values, fr)
            if decl.get("nodeType") == "EventDefinition":
                for argument in arguments:
                    self.eval(st, argument, fr)
                return None
            if decl.get("nodeType") == "ErrorDefinition":
                st.assume(z3.BoolVal(False))
                return None
            raise Unsupported(f"call through {decl.get('nodeType')}")
        if callee.get("nodeType") == "MemberAccess":
            return self.member_call(st, callee, arguments, options, e, fr)
        raise Unsupported(f"call of {callee.get('nodeType')}")

    def builtin(self, st: State, name: str, arguments: List[Dict[str, Any]], e: Dict[str, Any], fr: Frame) -> Any:
        if name in ("require", "assert"):
            cond = to_bool(self.content(st, self.eval(st, arguments[0], fr)))
            self.branches.append((cond, str(arguments[0].get("src") or "")))
            st.assume(cond)
            return None
        if name == "revert":
            st.assume(z3.BoolVal(False))
            return None
        if name in ("selfdestruct", "suicide"):
            for argument in arguments:
                self.eval(st, argument, fr)
            st.assume(z3.BoolVal(False))
            return None
        values = [self.eval(st, a, fr) for a in arguments]
        if name == "blockhash":
            return self.blockhash(st, to_int(self.content(st, values[0])))
        if name in ("keccak256", "sha256", "ripemd160", "sha3"):
            values = [
                _literal_key(a) if _literal_key(a) is not None else v for a, v in zip(arguments, values)
            ]
            result = self.opaque(st, values, "keccak256" if name == "sha3" else name)
            for fact in self.bounded(result, UINT256):
                st.assume(fact)
            return result
        if name == "ecrecover":
            return self.fresh_into(st, ADDRESS, "recovered")
        if name == "gasleft":
            return self.fresh_into(st, UINT256, "gas")
        if name in ("addmod", "mulmod"):
            a, b, m = (to_int(self.content(st, v)) for v in values)
            st.assume(m != 0)
            return (a + b) % m if name == "addmod" else (a * b) % m
        raise Unsupported(f"builtin {name}")

    def record_outcome(self, st: State, e: Dict[str, Any], ok: Any) -> None:
        """
        Remember whether the low-level call at this source position succeeded.

        A postcondition succeeded(p) reads the flag of the call starting at
        byte p. On a path that never reached the call it holds, which is what
        a function that skipped the call should satisfy.
        """
        try:
            offset = int(str(e.get("src")).split(":")[0])
        except ValueError:
            return
        st.vars[("ok", offset)] = ok

    def note_payment(self, st: State, e: Dict[str, Any], ok: Any, recipient: Any, amount: Any) -> None:
        """
        Remember a call to another account with its outcome symbol and the path that reaches it.

        The check that a function does not depend on one receiver sets the
        outcome to true and to false and compares what follows; the check
        that a payment does not depend on block values compares the path
        condition, receiver and amount across runs in different blocks.
        """
        offset = src_offset(e)
        if offset is not None:
            payment = Payment(ok, recipient, self.global_value(st, "msg.sender"), amount, tuple(st.facts),
                              self.loop_depth > 0)
            self.payments.setdefault(offset, []).append(payment)

    def blockhash(self, st: State, number: Any) -> Any:
        """
        The hash of a block, which the EVM only keeps for the last 256 blocks.

        For the current block, a future one, or one more than 256 blocks back,
        blockhash returns zero, so a value derived from an old block is known
        to anyone who waits.
        """
        current = to_int(self.global_value(st, "block.number"))
        known = self.opaque(st, [number], "blockhash")
        for fact in self.bounded(known, UINT256):
            st.assume(fact)
        recent = z3.And(number < current, current - number <= 256)
        return z3.If(recent, known, z3.IntVal(0))

    def returns_of(self, st: State, params: List[Dict[str, Any]], label: str) -> Any:
        values = []
        for param in params:
            t = self.type_of_decl(param)
            value = self.fresh_into(st, t, f"{label}_result")
            if t.kind in ("array", "struct", "mapping"):
                value = self.new_slot(st, value)
            values.append(value)
        if not values:
            return None
        return values[0] if len(values) == 1 else tuple(values)

    def call_out(self, st: State, recipient: Any = None, ok: Any = None) -> None:
        """
        The effect of an external call on this contract's state.

        While the constructor runs, the contract has no code yet, so nothing
        the callee does can run one of its functions; the callee can only
        send it ether, which may raise its balance.
        """
        if not self.reentering:
            self.calls_made += 1
        if self.in_constructor:
            before = st.vars.get(("g", "balance"))
            after = self.fresh_into(st, UINT256, "balance_of_this")
            if before is not None:
                st.assume(after >= before)
            st.vars[("g", "balance")] = after
            return
        if self.reentry is not None:
            self.reentry(self, st)
        elif self.reentry_targets is not None:
            self.reenter_once(st, recipient, ok)
        else:
            self.havoc_storage(st)

    def guards(self, fn: Dict[str, Any]) -> Set[Tuple[str, Any]]:
        """
        The reentrancy guards on a function, as (modifier name, contract that defines it).

        The guard of OpenZeppelin's ReentrancyGuard keeps its flag in a storage
        slot reached through inline assembly, which the engine does not follow,
        so the guard is recognised by its modifier instead.
        """
        out: Set[Tuple[str, Any]] = set()
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is not None and decl.get("nodeType") == "ModifierDefinition" and decl.get("name") in REENTRANCY_GUARDS:
                out.add((decl["name"], decl.get("scope")))
        return out

    def entry_guards(self, fn: Dict[str, Any], depth: int = 0) -> Set[Tuple[str, Any]]:
        """
        The reentrancy guards a call to fn passes before it can change anything.

        These are the guards on fn itself and, when its body starts with a
        call to an internal function, as mint() starts with
        mintInternal(mintAmount), the guards that function passes first. The
        first statement may call nothing else but view and pure functions.
        """
        out = set(self.guards(fn))
        if out or depth > 3:
            return out
        statements = (fn.get("body") or {}).get("statements") or []
        if not statements:
            return out
        target = None
        for n in walk(statements[0]):
            if n.get("nodeType") != "FunctionCall" or n.get("kind") != "functionCall":
                continue
            callee = n.get("expression") or {}
            decl = self.program.node(callee.get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "FunctionDefinition":
                return out
            if decl.get("stateMutability") in ("view", "pure") and not decl.get("_legacy"):
                continue
            resolved = self.program.called(self.contract, callee) if callee.get("nodeType") == "Identifier" else None
            if target is not None or resolved is None:
                return out
            target = resolved
        if target is None:
            return out
        return self.entry_guards(target, depth + 1)

    def reenter_once(self, st: State, recipient: Any, ok: Any) -> None:
        """
        The effect of at most one call back into this contract during an external call.

        The callee may call any public function of the contract once, with any
        arguments, as msg.sender; the state after the external call is either
        the state before it or the state that call leaves. The call back sends
        no ether: a deposit made during the call leaves the same state as one
        made right after it, so allowing it would only blame the order of two
        independent transactions. A callee that
        reverts undoes its re-entry, so a call whose success flag is false
        changes nothing. External calls made by the re-entered function do not
        re-enter again, which bounds the model at depth one. A function behind
        the same nonReentrant guard as the running one is not tried, since
        that call reverts. When there are too many functions to try, or one
        cannot be executed symbolically, storage is reset as before.
        """
        if self.reentering:
            return
        targets = [
            fn for fn in self.reentry_targets or []
            if not any(scope in self.held_guards for _, scope in self.entry_guards(fn))
        ]
        if len(targets) > MAX_REENTRY_TARGETS:
            self.havoc_storage(st)
            return
        before = st.copy()
        pick = self.fresh_into(before, UINT256, "reentered")
        outer_symbols = dict(self.entry_symbols)
        inner_symbols: Dict[str, Any] = {}
        merged: Optional[State] = None
        self.reentering = True
        try:
            for number, fn in enumerate(targets, 1):
                inner = before.copy()
                inner.assume(pick == number)
                if ok is not None:
                    inner.assume(ok)
                inner.vars.pop(("g", "msg.value"), None)
                if recipient is not None:
                    inner.vars[("g", "msg.sender")] = recipient
                else:
                    inner.vars.pop(("g", "msg.sender"), None)
                self.entry_symbols = {}
                self.enter(inner, fn, payable_value=False)
                end = self.run_entry(inner, fn)
                name = str(fn.get("name") or fn.get("kind") or "fallback")
                for key, value in self.entry_symbols.items():
                    if key != "msg.sender":
                        inner_symbols[f"re-entry {self.reentries + 1} into {name}: {key}"] = value
                if end is None or end.dead:
                    continue
                for key in set(end.vars) | set(before.vars):
                    if key[0] in ("l", "ok", "wrap") or key in CALL_CONTEXT:
                        if key in before.vars:
                            end.vars[key] = before.vars[key]
                        else:
                            end.vars.pop(key, None)
                merged = self.merge(merged, end)
        except Unsupported:
            self.entry_symbols = outer_symbols
            self.havoc_storage(st)
            return
        finally:
            self.reentering = False
        stay = before.copy()
        stay.assume(pick == 0)
        merged = self.merge(merged, stay)
        self.reentries += 1
        names = ", ".join(f"{i} = {fn.get('name') or fn.get('kind')}" for i, fn in enumerate(targets, 1))
        self.entry_symbols = outer_symbols
        self.entry_symbols.update(inner_symbols)
        self.entry_symbols[f"re-entry {self.reentries} (0 = none, {names})"] = pick
        if merged is not None:
            st.become(merged)

    def pay(self, st: State, recipient: Any, amount: Any, success: Any) -> None:
        balance = st.vars.setdefault(("g", "balance"), self.fresh_into(st, UINT256, "balance_of_this"))
        st.assume(z3.Implies(success, amount <= balance))
        moved = z3.And(success, recipient != self.this)
        st.vars[("g", "balance")] = z3.If(moved, balance - amount, balance)
        paid = st.vars.get(PAID)
        if paid is not None:
            st.vars[PAID] = z3.Store(paid, recipient, z3.Select(paid, recipient) + z3.If(moved, amount, 0))

    def member_call(
        self,
        st: State,
        callee: Dict[str, Any],
        arguments: List[Dict[str, Any]],
        options: Dict[str, Any],
        e: Dict[str, Any],
        fr: Frame,
    ) -> Any:
        member = callee.get("memberName")
        base = callee.get("expression") or {}
        base_type = type_string(base)
        base_name = base.get("name") if base.get("nodeType") == "Identifier" else None
        decl = self.program.node(callee.get("referencedDeclaration"))
        if base_name == "abi" and self.program.node(base.get("referencedDeclaration")) is None:
            if member == "decode":
                if arguments:
                    self.eval(st, arguments[0], fr)
                return self.decoded(st, e)
            if member == "encodeCall" and arguments:
                target = arguments[0]
                values = [z3.IntVal(int(target.get("referencedDeclaration") or 0))]
                for a in arguments[1:]:
                    parts = a.get("components") if a.get("nodeType") == "TupleExpression" else [a]
                    values.extend(self.eval(st, part, fr) for part in parts or [] if part)
                return self.opaque(st, values, f"abi_{member}")
            values = [self.eval(st, a, fr) for a in arguments]
            return self.opaque(st, values, f"abi_{member}")
        if base_name == "super":
            target = self.program.resolve_function(self.contract, decl, after=fr.contract.get("id"))
            values = [self.eval(st, a, fr) for a in arguments]
            return self.invoke(st, target, values, fr)
        if member in ("push", "pop") and is_reference_type(base_type):
            return self.push_pop(st, base, member, arguments, fr)
        if base_name == "block" and member == "blockhash" and self.program.node(base.get("referencedDeclaration")) is None:
            return self.blockhash(st, to_int(self.content(st, self.eval(st, arguments[0], fr))))
        if member in ("value", "gas") and base_type.startswith("function "):
            for argument in arguments:
                self.eval(st, argument, fr)
            return None
        if base_type.startswith("address") and member == "callcode":
            member = "delegatecall"
        if base_type.startswith("address") and member in ("transfer", "send", "call", "delegatecall", "staticcall"):
            recipient = to_int(self.content(st, self.eval(st, base, fr)))
            values = [self.eval(st, a, fr) for a in arguments]
            if member == "transfer":
                self.assumptions.add(TRANSFER_ASSUMPTION)
                ok = self.fresh_into(st, BOOL, "transferred")
                amount = to_int(self.content(st, values[0]))
                self.note_payment(st, e, ok, recipient, amount)
                self.pay(st, recipient, amount, z3.BoolVal(True))
                st.assume(ok)
                return None
            if member == "send":
                self.assumptions.add(TRANSFER_ASSUMPTION)
                ok = self.fresh_into(st, BOOL, "sent")
                amount = to_int(self.content(st, values[0]))
                self.note_payment(st, e, ok, recipient, amount)
                self.pay(st, recipient, amount, ok)
                self.record_outcome(st, e, ok)
                return ok
            ok = self.fresh_into(st, BOOL, "call_ok")
            self.record_outcome(st, e, ok)
            single = type_string(e) == "bool"
            if member == "staticcall":
                return ok if single else (ok, self.new_slot(st, self.fresh_into(st, DYNAMIC_BYTES, "returndata")))
            if "gas" in options:
                self.eval(st, options["gas"], fr)
            amount = z3.IntVal(0)
            if "value" in options:
                amount = to_int(self.content(st, self.eval(st, options["value"], fr)))
            if member == "call":
                self.note_payment(st, e, ok, recipient, amount)
            if "value" in options:
                self.pay(st, recipient, amount, ok)
            if member == "delegatecall":
                if not self.reentering:
                    self.calls_made += 1
                self.run_on_own_storage(st, ok)
            else:
                self.call_out(st, recipient, ok)
            if single:
                return ok
            return ok, self.new_slot(st, self.fresh_into(st, DYNAMIC_BYTES, "returndata"))
        if decl is not None and decl.get("nodeType") == "FunctionDefinition":
            owner = self.program.owner(decl["id"])
            if (owner is not None and owner.get("contractKind") == "library") or (owner is None and decl.get("body") is not None):
                values = [self.eval(st, a, fr) for a in arguments]
                base_decl = self.program.node(base.get("referencedDeclaration")) if base.get("nodeType") == "Identifier" else None
                if not (base_decl is not None and base_decl.get("nodeType") == "ContractDefinition"):
                    values = [self.eval(st, base, fr)] + values
                return self.invoke(st, decl, values, fr)
            if self.is_super_or_base(callee):
                values = [self.eval(st, a, fr) for a in arguments]
                return self.invoke(st, decl, values, fr)
            target = to_int(self.content(st, self.eval(st, base, fr)))
            values = [self.eval(st, a, fr) for a in arguments]
            if decl.get("stateMutability") not in ("view", "pure"):
                if "value" in options:
                    amount = to_int(self.content(st, self.eval(st, options["value"], fr)))
                    self.pay(st, target, amount, z3.BoolVal(True))
                self.call_out(st, target)
            return self.returns_of(st, (decl.get("returnParameters") or {}).get("parameters") or [], str(decl.get("name")))
        if decl is not None and decl.get("nodeType") == "VariableDeclaration":
            self.eval(st, base, fr)
            for argument in arguments:
                self.eval(st, argument, fr)
            t = self.type_from_string(type_string(e)) if not type_string(e).startswith("tuple") else UINT256
            return self.fresh_into(st, t, str(decl.get("name") or "getter"))
        if member in ("wrap", "unwrap") and base_type.startswith("type(") and len(arguments) == 1:
            value = self.content(st, self.eval(st, arguments[0], fr))
            if z3.is_expr(value):
                return value
        raise Unsupported(f"call of member {member} on {base_type}")

    def decoded(self, st: State, e: Dict[str, Any]) -> Any:
        ts = type_string(e)
        parts = [ts] if not ts.startswith("tuple(") else [p.strip() for p in ts[6:-1].split(",") if p.strip()]
        values = []
        for part in parts:
            t = self.type_from_string(part)
            value = self.fresh_into(st, t, "decoded")
            values.append(self.new_slot(st, value) if t.kind in ("array", "struct", "mapping") else value)
        if not values:
            return None
        return values[0] if len(values) == 1 else tuple(values)

    def push_pop(self, st: State, base: Dict[str, Any], member: str, arguments: List[Dict[str, Any]], fr: Frame) -> Any:
        ref = self.lvalue(st, base, fr)
        container = self.read(st, ref)
        if not isinstance(container, Arr) or container.type.length is not None:
            raise Unsupported(f"{member} on a value that is not a dynamic array")
        length = container.length
        elem_type = container.type.value
        if member == "push":
            if arguments:
                value = self.content(st, self.eval(st, arguments[0], fr))
                if elem_type is not None and elem_type.is_scalar:
                    value = self.coerce(value, elem_type)
            else:
                value = self.default(elem_type)
            st.assume(length < UINT256_MAX)
            grown = with_element(replace(container, length=length + 1), length, value)
            self.write(st, ref, grown)
            if not arguments:
                return ref.extend(("i", length)) if elem_type.kind in ("array", "struct", "mapping") else value
            return None
        st.assume(length > 0)
        last = length - 1
        cleared = with_element(container, last, self.default(elem_type))
        self.write(st, ref, replace(cleared, length=last))
        return None

    def eval_new(
        self,
        st: State,
        callee: Dict[str, Any],
        arguments: List[Dict[str, Any]],
        options: Dict[str, Any],
        e: Dict[str, Any],
        fr: Frame,
    ) -> Any:
        type_name = callee.get("typeName") or {}
        if type_name.get("nodeType") in ("ArrayTypeName", "ElementaryTypeName"):
            t = self.type_from_name(type_name, 0)
            length = to_int(self.content(st, self.eval(st, arguments[0], fr)))
            st.assume(length <= (1 << 64))
            value = self.default(t)
            return self.new_slot(st, replace(value, length=length))
        for argument in arguments:
            self.eval(st, argument, fr)
        if self.reentry_targets is None:
            self.call_out(st)
        return self.fresh_into(st, ADDRESS, "created")

    def modifiers_of(self, fn: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
        out = []
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is not None and decl.get("nodeType") == "ModifierDefinition":
                out.append((invocation, self.program.resolve_modifier(self.contract, decl)))
        return out

    def run_body(self, st: State, fn: Dict[str, Any], fr: Frame, index: int = 0) -> Flow:
        modifiers = self.modifiers_of(fn)
        if index >= len(modifiers):
            if fn.get("body") is None:
                raise Unsupported(f"function {fn.get('name')} has no body")
            return self.exec_stmt(st, fn["body"], fr)
        invocation, definition = modifiers[index]
        values = [self.eval(st, a, fr) for a in invocation.get("arguments") or []]
        params = (definition.get("parameters") or {}).get("parameters") or []
        for decl, value in zip(params, values):
            self.bind(st, decl, value)

        def placeholder(state: State) -> Flow:
            inner = self.run_body(state, fn, fr, index + 1)
            return Flow(normal=self.merge(inner.normal, inner.returned))

        return self.exec_stmt(st, definition.get("body"), replace(fr, placeholder=placeholder))

    def bind_call(self, st: State, fn: Dict[str, Any], values: List[Any]) -> None:
        params = (fn.get("parameters") or {}).get("parameters") or []
        if len(params) != len(values):
            raise Unsupported(f"call of {fn.get('name')} with {len(values)} arguments")
        for decl, value in zip(params, values):
            self.bind(st, decl, value)
        for decl in (fn.get("returnParameters") or {}).get("parameters") or []:
            st.vars[("l", decl["id"])] = self.local_default(st, decl) if decl.get("storageLocation") != "storage" else None

    def safe_math_op(self, fn: Dict[str, Any]) -> Optional[str]:
        """
        The operator a helper computes, if its body is one of the standard safe-math forms.

        The forms are those of SafeMath: c = a + b with require(c >= a);
        require(b <= a) before a - b; a zero check, c = a * b and
        require(c / a == b); require(b > 0) before a / b; require(b != 0)
        before a % b. On unsigned integers of one width each form returns
        the exact result when it fits and reverts otherwise, which is
        checked arithmetic, so a call to such a helper is modelled as the
        checked operation instead of running its body with wrapping
        arithmetic. A message argument to require is ignored.
        """
        key = fn.get("id")
        if key in self.safe_math:
            return self.safe_math[key]
        self.safe_math[key] = None
        params = (fn.get("parameters") or {}).get("parameters") or []
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        if fn.get("body") is None or fn.get("stateMutability") != "pure" or len(returns) != 1 or len(params) not in (2, 3):
            return None
        kinds = {type_string(p.get("typeName")) for p in params[:2] + returns}
        if len(kinds) != 1 or not re.fullmatch(r"uint\d*", next(iter(kinds))):
            return None
        if len(params) == 3 and not type_string(params[2].get("typeName")).startswith("string"):
            return None
        names = {params[0]["id"]: "A", params[1]["id"]: "B"}
        if returns[0].get("name"):
            names[returns[0]["id"]] = "C"
        shape = _shape_statements((fn.get("body") or {}).get("statements") or [], names)
        self.safe_math[key] = SAFE_MATH_FORMS.get(shape)
        return self.safe_math[key]

    def checked_operation(self, st: State, op: str, a: Any, b: Any, t: SType) -> Any:
        """a op b on unsigned integers, where the paths that leave the range revert."""
        if op in ("/", "%"):
            st.assume(b != 0)
            result = a / b if op == "/" else a % b
        else:
            result = a + b if op == "+" else a - b if op == "-" else a * b
        for fact in self.bounded(result, t):
            st.assume(fact)
        return result

    def invoke(self, st: State, fn: Dict[str, Any], values: List[Any], fr: Frame) -> Any:
        if self.reentering:
            return self.invoke_inner(st, fn, values, fr)
        added = {scope for name, scope in self.guards(fn) if name == "nonReentrant"} - self.held_guards
        self.held_guards |= added
        try:
            return self.invoke_inner(st, fn, values, fr)
        finally:
            self.held_guards -= added

    def invoke_inner(self, st: State, fn: Dict[str, Any], values: List[Any], fr: Frame) -> Any:
        op = self.safe_math_op(fn)
        if op is not None and len(values) >= 2:
            a, b = (self.content(st, v) for v in values[:2])
            if all(z3.is_expr(x) and z3.is_int(x) for x in (a, b)):
                returns = (fn.get("returnParameters") or {}).get("parameters") or []
                return self.checked_operation(st, op, a, b, self.type_of_decl(returns[0]))
        if fn.get("body") is None or fn["id"] in fr.stack or fr.depth >= self.inline_limit:
            if fn.get("body") is None or fn.get("stateMutability") not in ("view", "pure") or fn.get("_legacy"):
                if self.reentry_targets is None:
                    self.call_out(st)
                else:
                    self.havoc_storage(st)
            return self.returns_of(st, (fn.get("returnParameters") or {}).get("parameters") or [], str(fn.get("name")))
        self.bind_call(st, fn, values)
        frame = self.frame_for(fn, fr.depth + 1, fr.stack)
        flow = self.run_body(st, fn, frame)
        end = self.merge(flow.normal, flow.returned)
        if end is None:
            st.assume(z3.BoolVal(False))
            return self.returns_of(st, (fn.get("returnParameters") or {}).get("parameters") or [], "unreachable")
        st.become(end)
        results = [st.vars.get(("l", d["id"])) for d in (fn.get("returnParameters") or {}).get("parameters") or []]
        for key in [("l", i) for i in self.declared_in(fn)]:
            st.vars.pop(key, None)
        if not results:
            return None
        return results[0] if len(results) == 1 else tuple(results)

    def enter(self, st: State, fn: Dict[str, Any], payable_value: bool = True) -> None:
        """
        Bind fresh arguments and call context for an external entry into fn.

        The ether sent with a call to a payable function is added to the
        balance the contract had before the call, so a property of the state
        between transactions is stated on the balance without it.
        """
        for decl in (fn.get("parameters") or {}).get("parameters") or []:
            t = self.type_of_decl(decl)
            name = str(decl.get("name") or "arg")
            value = self.fresh_into(st, t, name)
            self.entry_symbols[name] = value
            if isinstance(value, Arr) and t.length is None:
                self.entry_symbols[f"{name}_length"] = value.length
            st.vars[("l", decl["id"])] = self.new_slot(st, value) if t.kind in ("array", "struct", "mapping") else value
        for decl in (fn.get("returnParameters") or {}).get("parameters") or []:
            st.vars[("l", decl["id"])] = self.local_default(st, decl) if decl.get("storageLocation") != "storage" else None
        if not self.reentering:
            self.held_guards = {scope for name, scope in self.guards(fn) if name == "nonReentrant"}
        sender = self.global_value(st, "msg.sender")
        st.assume(sender != 0)
        self.entry_symbols["msg.sender"] = sender
        if fn.get("stateMutability") == "payable" and payable_value:
            value = self.global_value(st, "msg.value")
            before = st.vars.setdefault(("g", "balance"), self.fresh_into(st, UINT256, "balance_of_this"))
            st.vars[("g", "balance")] = before + value
            st.assume(before + value <= UINT256.bounds()[1])
            self.entry_symbols["msg.value"] = value
        else:
            st.vars[("g", "msg.value")] = z3.IntVal(0)
        for name in ("block.timestamp", "block.number", "tx.origin"):
            self.entry_symbols[name] = self.global_value(st, name)

    def run_entry(self, st: State, fn: Dict[str, Any]) -> Optional[State]:
        frame = self.frame_for(fn)
        flow = self.run_body(st, fn, frame)
        return self.merge(flow.normal, flow.returned)

    def construct(self, st: State, ctor_args: Optional[Dict[int, List[Any]]] = None) -> Optional[State]:
        """Run every state initialiser and constructor in linearisation order."""
        self.in_constructor = True
        try:
            self.zero_storage(st)
            derived = self.program.constructor(self.contract)
            if derived is not None:
                self.enter(st, derived)
            else:
                st.vars[("g", "msg.value")] = z3.IntVal(0)
                self.global_value(st, "msg.sender")
            supplied: Dict[int, List[Dict[str, Any]]] = {}
            for base in self.program.bases(self.contract):
                for spec in base.get("baseContracts") or []:
                    target = (spec.get("baseName") or {}).get("referencedDeclaration")
                    if spec.get("arguments"):
                        supplied[target] = spec["arguments"]
                ctor = self.program.constructor(base)
                for invocation in (ctor or {}).get("modifiers") or []:
                    target = (invocation.get("modifierName") or {}).get("referencedDeclaration")
                    target_decl = self.program.node(target)
                    if target_decl is not None and target_decl.get("nodeType") == "ContractDefinition":
                        supplied[target] = invocation.get("arguments") or []
            outer = Frame(function=derived or {"id": self.contract["id"]}, contract=self.contract)
            for base in self.program.bases(self.contract):
                ctor = self.program.constructor(base)
                if ctor is None or base is self.contract:
                    continue
                params = (ctor.get("parameters") or {}).get("parameters") or []
                given = supplied.get(base["id"])
                if params and given is None:
                    for decl in params:
                        st.vars[("l", decl["id"])] = self.fresh_into(st, self.type_of_decl(decl), str(decl.get("name")))
                elif params:
                    values = [self.eval(st, a, outer) for a in given]
                    for decl, value in zip(params, values):
                        self.bind(st, decl, value)
            for base in reversed(self.program.bases(self.contract)):
                fr = Frame(function=self.program.constructor(base) or {"id": base["id"]}, contract=base)
                for member in base.get("nodes") or []:
                    if member.get("nodeType") == "VariableDeclaration" and member.get("stateVariable"):
                        if member["id"] in self.constants or member.get("value") is None:
                            continue
                        value = self.eval(st, member["value"], fr)
                        self.write(st, Ref(("s", member["id"])), self.content(st, value))
                ctor = self.program.constructor(base)
                if ctor is None:
                    continue
                frame = self.frame_for(ctor)
                flow = self.run_body(st, ctor, frame)
                end = self.merge(flow.normal, flow.returned)
                if end is None:
                    return None
                st = end
            return st
        finally:
            self.in_constructor = False
