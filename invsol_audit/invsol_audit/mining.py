from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .candidates import distinct_entries
from .errorcodes import ErrorCodes
from .solast import Program, walk

BOUND_OPS = {"<=": "<=", "<": "<=", ">=": ">=", ">": ">="}


@dataclass
class Mined:
    """Candidates read from the structure of the source, with their pattern."""

    contract: Dict[str, str] = field(default_factory=dict)
    post: Dict[str, Dict[str, str]] = field(default_factory=dict)

    def add_contract(self, expr: str, origin: str) -> None:
        self.contract.setdefault(expr, origin)

    def add_post(self, function: str, expr: str, origin: str) -> None:
        self.post.setdefault(function, {}).setdefault(expr, origin)


class Miner:
    """
    Proposes invariants from the shape of state updates.

    The patterns are those of Table I that a single function body shows: a
    bound a require statement places on an updated value, a mapping and a
    scalar that change by the same amount, an array of keys whose entries are
    filled in as they are added, and a state variable set from an argument.
    Nothing here is reported on its own; every candidate goes to the auditor.
    """

    def __init__(self, program: Program, contract: str, source: bytes) -> None:
        self.program = program
        self.contract = program.contract(contract)
        self.codes = ErrorCodes(program, self.contract)
        self.source = source
        self.state = {
            v["id"]: v for v in program.state_variables(self.contract) if not v.get("constant")
        }

    def text(self, node: Optional[Dict[str, Any]]) -> str:
        if not node:
            return ""
        try:
            start, length = (int(x) for x in str(node.get("src") or "").split(":")[:2])
        except ValueError:
            return ""
        raw = self.source[start:start + length].decode("utf-8", errors="replace")
        return re.sub(r"\s+", " ", raw).strip()

    def state_of(self, node: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if node and node.get("nodeType") == "Identifier":
            return self.state.get(node.get("referencedDeclaration"))
        return None

    def type_of(self, decl: Dict[str, Any]) -> str:
        return str((decl.get("typeDescriptions") or {}).get("typeString") or "")

    def is_param(self, node: Dict[str, Any], fn: Dict[str, Any]) -> bool:
        params = {p["id"] for p in (fn.get("parameters") or {}).get("parameters") or []}
        return node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in params

    def is_simple(self, node: Optional[Dict[str, Any]], fn: Dict[str, Any]) -> bool:
        if not node:
            return False
        if node.get("nodeType") == "Literal" and node.get("kind") in ("number", "bool"):
            return True
        if self.is_param(node, fn):
            return True
        if node.get("nodeType") == "MemberAccess" and node.get("memberName") in ("sender", "value"):
            base = node.get("expression") or {}
            return base.get("nodeType") == "Identifier" and base.get("name") == "msg"
        return False

    def is_constant(self, node: Optional[Dict[str, Any]]) -> bool:
        if not node:
            return False
        ts = str((node.get("typeDescriptions") or {}).get("typeString") or "")
        if ts.startswith("int_const"):
            return True
        decl = self.program.node(node.get("referencedDeclaration")) if node.get("nodeType") == "Identifier" else None
        return bool(decl and (decl.get("constant") or decl.get("mutability") in ("constant", "immutable")))

    def functions(self) -> List[Dict[str, Any]]:
        return [
            fn
            for fn in self.program.functions(self.contract)
            if fn.get("body") is not None
            and fn.get("stateMutability") not in ("view", "pure")
            and (fn.get("visibility") in ("public", "external") or fn.get("kind") in ("receive", "fallback"))
        ]

    def writers(self) -> List[Dict[str, Any]]:
        """Every function with a body that may write state, the constructor and internal helpers included."""
        return [
            fn
            for fn in self.program.functions(self.contract)
            if fn.get("body") is not None and fn.get("stateMutability") not in ("view", "pure")
        ]

    def requires(self, fn: Dict[str, Any]) -> List[Dict[str, Any]]:
        found = []
        for n in walk(fn.get("body") or {}):
            callee = n.get("expression") or {}
            if (
                n.get("nodeType") == "FunctionCall"
                and callee.get("nodeType") == "Identifier"
                and callee.get("name") == "require"
                and self.program.node(callee.get("referencedDeclaration")) is None
                and n.get("arguments")
            ):
                found.append(n["arguments"][0])
        return found

    def writes(self, fn: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """Every update in the body as (operator, target, value)."""
        out = []
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") == "Assignment":
                out.append((n.get("operator"), n.get("leftHandSide") or {}, n.get("rightHandSide") or {}))
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--"):
                one = {"nodeType": "Literal", "kind": "number", "value": "1"}
                out.append(("+=" if n["operator"] == "++" else "-=", n.get("subExpression") or {}, one))
            elif n.get("nodeType") == "UnaryOperation" and n.get("operator") == "delete":
                target = n.get("subExpression") or {}
                kind = str((target.get("typeDescriptions") or {}).get("typeString") or "")
                out.append(("=", target, {"nodeType": "_Zero", "_type": kind}))
        return out

    def root(self, node: Dict[str, Any]) -> Optional[int]:
        while node and node.get("nodeType") in ("IndexAccess", "MemberAccess"):
            node = node.get("baseExpression") or node.get("expression") or {}
        if node and node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in self.state:
            return node["referencedDeclaration"]
        return None

    def pushes(self, fn: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
        out = []
        for n in walk(fn.get("body") or {}):
            callee = n.get("expression") or {}
            if n.get("nodeType") == "FunctionCall" and callee.get("nodeType") == "MemberAccess" and callee.get("memberName") == "push":
                base = callee.get("expression") or {}
                if self.state_of(base) is not None:
                    args = n.get("arguments") or []
                    out.append((base, args[0] if args else None))
        return out

    def mine(self) -> Mined:
        mined = Mined()
        bounds: Dict[str, Set[str]] = {}
        mirrors: Set[Tuple[str, str]] = set()
        for fn in self.functions():
            name = str(fn.get("name") or fn.get("kind"))
            writes = self.writes(fn)
            written = {self.root(target) for _, target, _ in writes} | {
                base.get("referencedDeclaration") for base, _ in self.pushes(fn)
            }
            for found in self.bounds_from_requires(fn, written):
                target, limit = found
                bounds.setdefault(target, set()).add(limit)
                mined.add_contract(f"{target} <= {limit}", "fact:require-bound")
            for mapping, scalar in self.mirrored(writes, self.copies(fn)):
                mirrors.add((mapping, scalar))
                mined.add_contract(f"sum({mapping}) == {scalar}", "fact:mirror-sum")
                mined.add_contract(f"sum({mapping}) <= {scalar}", "fact:mirror-sum")
            for expr in self.registry(fn, writes):
                mined.add_contract(expr, "fact:registry")
            for expr in self.assignments(fn, writes):
                mined.add_post(name, expr, "fact:assignment")
            counts: Dict[Optional[int], int] = {}
            for _, target, _ in writes:
                counts[self.root(target)] = counts.get(self.root(target), 0) + 1
            for expr in self.modifier_stores(fn, counts):
                mined.add_post(name, expr, "fact:assignment")
            for expr in self.called_stores(fn, counts):
                mined.add_post(name, expr, "fact:assignment")
            for expr in self.returned_state(fn):
                mined.add_post(name, expr, "fact:returned-state")
            for expr in self.loop_stores(fn):
                mined.add_post(name, expr, "fact:loop-store")
            for expr in self.stored_checks(fn):
                mined.add_post(name, expr, "fact:assignment")
                if not re.search(r"[\[(]", expr):
                    mined.add_contract(expr, "fact:checked-store")
            for expr in self.sender_stores(fn):
                mined.add_post(name, expr, "fact:assignment")
            for expr in self.return_bounds(fn):
                mined.add_post(name, expr, "fact:return-check")
            carried, kept = self.carried_bounds(fn)
            for expr in carried:
                mined.add_post(name, expr, "fact:carried-bound")
            for expr in kept:
                mined.add_contract(expr, "fact:carried-bound")
        public = {id(fn) for fn in self.functions()}
        for fn in self.writers():
            if id(fn) in public:
                continue
            for mapping, scalar in self.mirrored(self.writes(fn), self.copies(fn)):
                mirrors.add((mapping, scalar))
                mined.add_contract(f"sum({mapping}) == {scalar}", "fact:mirror-sum")
                mined.add_contract(f"sum({mapping}) <= {scalar}", "fact:mirror-sum")
        for mapping, scalar in sorted(mirrors):
            for limit in sorted(bounds.get(scalar, ())):
                mined.add_contract(f"sum({mapping}) <= {limit}", "fact:mirror-sum")
        for expr in self.state_bounds():
            mined.add_contract(expr, "fact:state-bound")
        for expr in self.compared_pairs():
            mined.add_contract(expr, "fact:compared")
        for fn in self.functions():
            name = str(fn.get("name") or fn.get("kind"))
            for expr in self.effects(fn):
                mined.add_post(name, expr, "fact:effect")
        return mined

    def written_through_calls(self, fn: Dict[str, Any], depth: int = 0, seen: Optional[Set[Any]] = None) -> Set[int]:
        """State variables a function writes, in its own body or in internal functions it calls."""
        seen = set() if seen is None else seen
        if fn.get("id") in seen or depth > 4:
            return set()
        seen.add(fn.get("id"))
        out: Set[int] = set()
        for _, target, _ in self.writes(fn):
            root = self.root(target)
            if root is not None:
                out.add(root)
        for base, _ in self.pushes(fn):
            if base.get("referencedDeclaration") in self.state:
                out.add(base["referencedDeclaration"])
        for target in self.called(fn):
            out |= self.written_through_calls(target, depth + 1, seen)
        return out

    def directions(self, fn: Dict[str, Any], depth: int = 0, seen: Optional[Set[Any]] = None) -> Dict[int, Set[str]]:
        """
        How each state variable is changed by a function and what it calls.

        "+" and "-" mark an increase or decrease by some amount, as in
        x += a, x = x + a or x = x.add(a); "+1" and "-1" mark a step of one.
        A plain store adds nothing, since no change by an amount follows from it.
        """
        seen = set() if seen is None else seen
        out: Dict[int, Set[str]] = {}
        if fn.get("id") in seen or depth > 4:
            return out
        seen.add(fn.get("id"))
        copies = self.copies(fn)
        for op, target, value in self.writes(fn):
            root = self.root(target)
            if root is None:
                continue
            found = out.setdefault(root, set())
            one = value.get("nodeType") == "Literal" and str(value.get("value")) == "1"
            if op in ("+=", "-="):
                found.add(op[0] + ("1" if one else ""))
                found.add(op[0])
            elif op == "=":
                step = self.step_of(target, value, copies)
                if step:
                    found.add(step)
                    if self.by_one(value):
                        found.add(step + "1")
        for target in self.called(fn):
            for root, found in self.directions(target, depth + 1, seen).items():
                out.setdefault(root, set()).update(found)
        return out

    def by_one(self, value: Dict[str, Any]) -> bool:
        """Whether a step x = x + 1, x = x - 1, x = x.add(1) or x = x.sub(1) is by one."""
        if value.get("nodeType") == "BinaryOperation":
            other = value.get("rightExpression") or {}
        else:
            other = ((value.get("arguments") or [None])[0]) or {}
        return other.get("nodeType") == "Literal" and str(other.get("value")) == "1"

    def step_amount(self, target: Dict[str, Any], value: Dict[str, Any], copies: Dict[int, str]) -> Optional[Tuple[str, str]]:
        """The direction and the text of a in x = x + a, x = x - a, x = x.add(a), x = add(x, a) and the like."""
        direction = self.step_of(target, value, copies)
        if direction is None:
            return None
        left = self.text(target)

        def other(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
            first = self.text(a) == left or copies.get(a.get("referencedDeclaration")) == left
            return b if first else a

        if value.get("nodeType") == "BinaryOperation":
            amount = other(value.get("leftExpression") or {}, value.get("rightExpression") or {})
        else:
            callee = value.get("expression") or {}
            arguments = value.get("arguments") or []
            if callee.get("nodeType") == "MemberAccess" and arguments:
                amount = arguments[0]
            elif len(arguments) == 2:
                amount = other(arguments[0], arguments[1])
            else:
                return None
        text = self.text(amount)
        return (direction, text) if text else None

    def copies(self, fn: Dict[str, Any]) -> Dict[int, str]:
        """Locals set once from a state value, as in uint a = allowed[msg.sender], with the text of that value."""
        assigned = {
            target.get("referencedDeclaration")
            for _, target, _ in self.writes(fn)
            if target.get("nodeType") == "Identifier"
        }
        out: Dict[int, str] = {}
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") != "VariableDeclarationStatement" or len(n.get("declarations") or []) != 1:
                continue
            decl, init = (n.get("declarations") or [None])[0], n.get("initialValue") or {}
            if decl and decl.get("id") not in assigned and self.root(init) is not None:
                out[decl["id"]] = self.text(init)
        return out

    def step_of(self, target: Dict[str, Any], value: Dict[str, Any], copies: Optional[Dict[int, str]] = None) -> Optional[str]:
        """
        The direction of x = x + a, x = x - a, x = x.add(a), x = x.sub(a),
        x = add(x, a) or x = sub(x, a), with target x or a local copy of x.
        """
        left = self.text(target)
        copies = copies or {}

        def same(node: Optional[Dict[str, Any]]) -> bool:
            node = node or {}
            if self.text(node) == left:
                return True
            return node.get("nodeType") == "Identifier" and copies.get(node.get("referencedDeclaration")) == left

        if value.get("nodeType") == "BinaryOperation" and value.get("operator") in ("+", "-"):
            if same(value.get("leftExpression")):
                return value["operator"]
            if value["operator"] == "+" and same(value.get("rightExpression")):
                return "+"
        if value.get("nodeType") == "FunctionCall":
            callee = value.get("expression") or {}
            if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in ("add", "sub"):
                if same(callee.get("expression")):
                    return "+" if callee["memberName"] == "add" else "-"
            arguments = value.get("arguments") or []
            if callee.get("nodeType") == "Identifier" and callee.get("name") in ("add", "sub") and len(arguments) == 2:
                if same(arguments[0]) or (callee["name"] == "add" and same(arguments[1])):
                    return "+" if callee["name"] == "add" else "-"
        return None

    def restored_by_modifiers(self, fn: Dict[str, Any]) -> Set[int]:
        """State variables a modifier of the function sets before its placeholder and again after it, as a lock does."""
        out: Set[int] = set()
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "ModifierDefinition":
                continue
            statements = (self.program.resolve_modifier(self.contract, decl).get("body") or {}).get("statements") or []
            marks = [i for i, st in enumerate(statements) if st.get("nodeType") == "PlaceholderStatement"]
            if len(marks) != 1:
                continue
            sides = []
            for part in (statements[: marks[0]], statements[marks[0] + 1:]):
                roots = set()
                for n in walk(part):
                    if n.get("nodeType") == "Assignment":
                        roots.add(self.root(n.get("leftHandSide") or {}))
                sides.append(roots)
            out |= (sides[0] & sides[1]) - {None}
        return out

    def called(self, fn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        The definitions a function runs besides its own body.

        These are its modifiers, the internal functions it calls, with
        virtual calls dispatched on the most derived override, and the
        functions it reaches through super.
        """
        out: List[Dict[str, Any]] = []
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is not None and decl.get("nodeType") == "ModifierDefinition":
                out.append(self.program.resolve_modifier(self.contract, decl))
        owner = self.program.owner(fn["id"]) if isinstance(fn.get("id"), int) else None
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") != "FunctionCall":
                continue
            callee = n.get("expression") or {}
            decl = self.program.called(self.contract, callee)
            if decl is None:
                continue
            base = callee.get("expression") or {}
            if callee.get("nodeType") == "Identifier":
                out.append(self.program.resolve_function(self.contract, decl))
            elif callee.get("nodeType") == "MemberAccess" and base.get("nodeType") == "Identifier" and base.get("name") == "super":
                after = owner.get("id") if owner is not None else None
                out.append(self.program.resolve_function(self.contract, decl, after=after))
        return out

    def moves_through_calls(
        self, fn: Dict[str, Any], depth: int = 0, seen: Optional[Set[Any]] = None
    ) -> Tuple[Set[Tuple[str, str, str]], Set[str]]:
        """
        Moves between unsigned state values, and resets of them to zero, in a function and the internal functions it calls.

        A move is X += v or X -= v (also X = X + v), where v is another
        unsigned state value Y or a local copied from Y, as in
        uint amount = pending; pending = 0; total += amount. It is returned as
        (operator, X, Y). A reset is X = 0.
        """
        seen = set() if seen is None else seen
        moves: Set[Tuple[str, str, str]] = set()
        resets: Set[str] = set()
        if fn.get("id") in seen or depth > 4:
            return moves, resets
        seen.add(fn.get("id"))
        copies: Dict[int, str] = {}
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") == "VariableDeclarationStatement" and len(n.get("declarations") or []) == 1:
                decl = (n.get("declarations") or [None])[0]
                name = self.scalar_of(n.get("initialValue") or {}, {}) if decl else None
                if name and "." not in name:
                    copies[decl["id"]] = name

        def source_of(value: Dict[str, Any]) -> Optional[str]:
            if value.get("nodeType") != "Identifier":
                return None
            name = self.scalar_of(value, {})
            if name and "." not in name:
                return name
            return copies.get(value.get("referencedDeclaration"))

        for op, target, value in self.writes(fn):
            name = self.scalar_of(target, {})
            if not name or "." in name:
                continue
            if op == "=" and (value.get("nodeType") == "_Zero" or (value.get("nodeType") == "Literal" and str(value.get("value")) == "0")):
                resets.add(name)
                continue
            if op == "=" and value.get("nodeType") == "BinaryOperation" and value.get("operator") in ("+", "-"):
                if self.scalar_of(value.get("leftExpression") or {}, {}) == name:
                    op, value = value["operator"] + "=", value.get("rightExpression") or {}
            source = source_of(value) if op in ("+=", "-=") else None
            if source and source != name:
                moves.add((op, name, source))
        for target in self.called(fn):
            more, cleared = self.moves_through_calls(target, depth + 1, seen)
            moves |= more
            resets |= cleared
        return moves, resets

    def effects(self, fn: Dict[str, Any], limit: int = 60, moves_limit: int = 24) -> List[str]:
        """
        Candidate effects of a call on the values it writes, in terms of its arguments.

        For each unsigned state value the call may write, directly, through
        its modifiers or through internal functions, and each unsigned
        argument or named return value, the value is proposed to grow by
        that amount or by one where the code increases it, and to shrink
        where the code decreases it. For a mapping keyed by
        address, the entries of the address arguments and of the sender are
        proposed the same way, and for a mapping of such mappings, the entries
        of each ordered pair of them. When a call moves an amount between two
        entries of one mapping, neither change holds if both keys are the
        same, so the change of each entry is also proposed under the condition
        that the two keys differ. Where the code moves one unsigned state value
        into another and resets it, as when a pending amount is settled into a
        total, the whole of the first is proposed to move and the first to end
        at zero. The auditor keeps only those that hold.
        """
        params = (fn.get("parameters") or {}).get("parameters") or []
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        amounts = [p["name"] for p in params + returns if p.get("name") and re.fullmatch(r"uint\d*", self.type_of(p))]
        keys = [p["name"] for p in params if p.get("name") and self.type_of(p) in ("address", "address payable")]
        keys.append("msg.sender")
        if fn.get("stateMutability") == "payable":
            amounts.append("msg.value")
        pairs = [(a, b) for a in keys for b in keys if a != b]
        plain: List[str] = []
        guarded: List[str] = []
        scalars: List[str] = []
        directions = self.directions(fn)
        for ident in sorted(self.written_through_calls(fn) - self.restored_by_modifiers(fn)):
            decl = self.state.get(ident)
            if decl is None:
                continue
            name, kind = decl["name"], self.type_of(decl)
            ways = directions.get(ident, set())
            terms: List[str] = []
            if re.fullmatch(r"uint\d*", kind):
                terms = [name]
                scalars.append(name)
            elif re.fullmatch(r"mapping\(address => uint\d*\)", kind):
                terms = [f"{name}[{k}]" for k in keys]
                if {"+", "-"} <= ways:
                    for a, b in pairs:
                        for amount in amounts:
                            guarded.append(f"{a} != {b} => {name}[{a}] == old({name}[{a}]) - {amount}")
                            guarded.append(f"{a} != {b} => {name}[{b}] == old({name}[{b}]) + {amount}")
            elif re.fullmatch(r"mapping\(address => mapping\(address => uint\d*\)\)", kind):
                terms = [f"{name}[{a}][{b}]" for a, b in pairs]
            for term in terms:
                if "+1" in ways:
                    plain.append(f"{term} == old({term}) + 1")
                if "-1" in ways:
                    plain.append(f"{term} == old({term}) - 1")
                for amount in amounts:
                    if "+" in ways:
                        plain.append(f"{term} == old({term}) + {amount}")
                    if "-" in ways:
                        plain.append(f"{term} == old({term}) - {amount}")
        found, resets = self.moves_through_calls(fn)
        moves = [f"{name} == 0" for name in sorted(resets) if name in scalars]
        for op, target, source in sorted(found):
            if target in scalars:
                moves.append(f"{target} == old({target}) {op[0]} old({source})")
        return (plain + guarded)[:limit] + moves[:moves_limit]

    def guards(self, fn: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """
        Comparisons a call must pass, as (operator, left, right).

        They come from require(c), and from if (c) revert or if (c) return
        an error code, which require the negation of c.
        """
        out = []
        for cond in self.requires(fn):
            for part in _conjuncts(cond):
                if part.get("nodeType") == "BinaryOperation" and part.get("operator") in NEGATED:
                    out.append((part["operator"], part.get("leftExpression") or {}, part.get("rightExpression") or {}))
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") != "IfStatement":
                continue
            if not (_ends_in_revert(n.get("trueBody")) or self.codes.ends_in_failure(n.get("trueBody"), fn)):
                continue
            cond = n.get("condition") or {}
            if cond.get("nodeType") == "BinaryOperation" and cond.get("operator") in NEGATED:
                out.append((NEGATED[cond["operator"]], cond.get("leftExpression") or {}, cond.get("rightExpression") or {}))
        return out

    def scalar_of(self, node: Dict[str, Any], aliases: Dict[int, str]) -> Optional[str]:
        """The one unsigned state variable a side of a comparison stands for, if any."""
        if node.get("nodeType") == "TupleExpression" and len(node.get("components") or []) == 1:
            return self.scalar_of(node["components"][0] or {}, aliases)
        if node.get("nodeType") == "Identifier":
            decl = self.state.get(node.get("referencedDeclaration"))
            if decl is not None and re.fullmatch(r"uint\d*", self.type_of(decl)):
                return decl["name"]
            return aliases.get(node.get("referencedDeclaration"))
        if node.get("nodeType") == "MemberAccess" and node.get("memberName") == "length":
            decl = self.state_of(node.get("expression"))
            if decl is not None and self.type_of(decl).endswith("[]"):
                return f"{decl['name']}.length"
        if node.get("nodeType") == "BinaryOperation" and node.get("operator") == "+":
            return self.scalar_of(node.get("leftExpression") or {}, aliases)
        return None

    def constant_of(self, node: Dict[str, Any]) -> Optional[str]:
        """The unsigned constant of the contract a side of a comparison names, if any."""
        if node.get("nodeType") != "Identifier":
            return None
        decl = self.program.node(node.get("referencedDeclaration"))
        if decl is None or not decl.get("constant") or not decl.get("stateVariable"):
            return None
        return decl["name"] if re.fullmatch(r"uint\d*", self.type_of(decl)) else None

    def compared_pairs(self) -> List[str]:
        """
        Orderings between two state values that some call checks before it updates one of them.

        A local copied from a state value, as in uint t = total + amount,
        stands for that value, and so does an argument the call stores in
        exactly one unsigned state value, as in threshold = _threshold after
        a check of _threshold. One side may be a constant of the contract, as
        in a check of a new setting against its maximum. The ordering is
        proposed as a contract invariant; whether it holds is for the auditor
        to settle.
        """
        out: List[str] = []
        bodies = list(self.program.functions(self.contract))
        for base in self.program.bases(self.contract):
            constructor = self.program.constructor(base)
            if constructor is not None:
                bodies.append(constructor)
        for fn in bodies:
            if fn.get("body") is None:
                continue
            aliases: Dict[int, str] = {}
            for n in walk(fn["body"]):
                if n.get("nodeType") != "VariableDeclarationStatement" or len(n.get("declarations") or []) != 1:
                    continue
                decl = (n.get("declarations") or [None])[0]
                if not decl or not isinstance(decl.get("id"), int):
                    continue
                name = self.scalar_of(n.get("initialValue") or {}, {})
                if name:
                    aliases[decl["id"]] = name
            stored: Dict[int, Set[str]] = {}
            for n in walk(fn["body"]):
                if n.get("nodeType") != "Assignment" or n.get("operator") != "=":
                    continue
                value = n.get("rightHandSide") or {}
                target = self.scalar_of(n.get("leftHandSide") or {}, {})
                if target and self.is_param(value, fn):
                    stored.setdefault(value["referencedDeclaration"], set()).add(target)
            for param, targets in stored.items():
                if len(targets) == 1:
                    aliases.setdefault(param, next(iter(targets)))
            for op, left, right in self.guards(fn):
                lhs, rhs = self.scalar_of(left, aliases), self.scalar_of(right, aliases)
                if (lhs is None) != (rhs is None):
                    lhs = lhs or self.constant_of(left)
                    rhs = rhs or self.constant_of(right)
                if not lhs or not rhs or lhs == rhs:
                    continue
                expr = f"{lhs} <= {rhs}" if op in ("<", "<=") else f"{rhs} <= {lhs}" if op in (">", ">=") else ""
                if expr and expr not in out:
                    out.append(expr)
        return out

    def state_bounds(self) -> List[str]:
        """
        Simple bounds on single state variables, left to the auditor to settle.

        An address set by the code is proposed to be non-zero; a counter or
        setting that is only ever assigned or increased is proposed to stay
        positive; an array filled by the constructor is proposed never to be
        empty.
        """
        decrements: Set[Optional[int]] = set()
        assigned: Set[Optional[int]] = set()
        constructor_pushes: Set[Optional[int]] = set()
        pops: Set[Optional[int]] = set()
        bodies = list(self.program.functions(self.contract))
        for base in self.program.bases(self.contract):
            constructor = self.program.constructor(base)
            if constructor is not None:
                bodies.append(constructor)
        for ident, decl in self.state.items():
            if decl.get("value") is not None:
                assigned.add(ident)
        for fn in bodies:
            if fn.get("body") is None:
                continue
            for op, target, _ in self.writes(fn):
                root = self.root(target)
                if target.get("nodeType") == "Identifier":
                    assigned.add(root)
                if op in ("-=",) and target.get("nodeType") == "Identifier":
                    decrements.add(root)
            for n in walk(fn.get("body") or {}):
                if n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("delete",):
                    decrements.add(self.root(n.get("subExpression") or {}))
                callee = n.get("expression") or {}
                if n.get("nodeType") == "FunctionCall" and callee.get("nodeType") == "MemberAccess" and callee.get("memberName") == "pop":
                    pops.add(self.root(callee.get("expression") or {}))
            if fn.get("kind") == "constructor":
                for base, _ in self.pushes(fn):
                    constructor_pushes.add(base.get("referencedDeclaration"))
        out = []
        for ident, decl in self.state.items():
            name = decl.get("name")
            kind = self.type_of(decl)
            if not name or ident not in assigned and kind not in ("address", "address payable"):
                continue
            if kind in ("address", "address payable") and ident in assigned:
                out.append(f"{name} != address(0)")
            elif re.fullmatch(r"uint\d*", kind) and ident in assigned and ident not in decrements:
                out.append(f"{name} >= 1")
        for ident in sorted(i for i in constructor_pushes if i is not None):
            decl = self.state.get(ident)
            if decl is not None and self.type_of(decl).endswith("[]"):
                out.append(f"{decl['name']}.length >= 1")
        return out

    def bounds_from_requires(self, fn: Dict[str, Any], written: Set[Optional[int]]) -> List[Tuple[str, str]]:
        out = []
        for cond in self.requires(fn):
            if cond.get("nodeType") != "BinaryOperation" or cond.get("operator") not in BOUND_OPS:
                continue
            left, right = cond.get("leftExpression") or {}, cond.get("rightExpression") or {}
            if cond["operator"] in (">=", ">"):
                left, right = right, left
            if not self.is_constant(right):
                continue
            target = self.bounded_term(left, written)
            if target:
                out.append((target, self.text(right)))
        return out

    def bounded_term(self, node: Dict[str, Any], written: Set[Optional[int]]) -> str:
        if node.get("nodeType") == "BinaryOperation" and node.get("operator") == "+":
            node = node.get("leftExpression") or {}
        decl = self.state_of(node)
        if decl is not None and decl["id"] in written and self.type_of(decl).startswith("uint"):
            return str(decl["name"])
        if node.get("nodeType") == "MemberAccess" and node.get("memberName") == "length":
            base = self.state_of(node.get("expression"))
            if base is not None and base["id"] in written:
                return f"{base['name']}.length"
        return ""

    def mirrored(
        self, writes: List[Tuple[str, Dict[str, Any], Dict[str, Any]]], copies: Optional[Dict[int, str]] = None
    ) -> List[Tuple[str, str]]:
        """
        A mapping and an unsigned scalar that one function changes by the same amount.

        Both x += a and x = x + a count, also through a local copy of x or
        the add and sub helpers, as do the decreases; such a pair is proposed
        as sum(mapping) == scalar.
        """
        by_amount: Dict[Tuple[str, str], Dict[str, Set[str]]] = {}
        for op, target, value in writes:
            amount = self.text(value)
            if op == "=":
                found = self.step_amount(target, value, copies or {})
                if found is not None:
                    op, amount = found[0] + "=", found[1]
            if not amount:
                continue
            if target.get("nodeType") == "IndexAccess":
                base = self.state_of(target.get("baseExpression"))
                if base is not None and self.type_of(base).startswith("mapping(") and op in ("+=", "-=", "="):
                    direction = "+" if op in ("+=", "=") else "-"
                    by_amount.setdefault((direction, amount), {}).setdefault("mapping", set()).add(base["name"])
            decl = self.state_of(target)
            if decl is not None and self.type_of(decl).startswith("uint") and op in ("+=", "-="):
                by_amount.setdefault(("+" if op == "+=" else "-", amount), {}).setdefault("scalar", set()).add(decl["name"])
        out = []
        for groups in by_amount.values():
            for mapping in sorted(groups.get("mapping", ())):
                for scalar in sorted(groups.get("scalar", ())):
                    out.append((mapping, scalar))
        return out

    def registry(self, fn: Dict[str, Any], writes) -> List[str]:
        out = []
        guarded = {self.text(c) for c in self.requires(fn)}
        positive = set()
        for cond in self.requires(fn):
            if cond.get("nodeType") == "BinaryOperation" and cond.get("operator") in (">", "!="):
                right = cond.get("rightExpression") or {}
                if right.get("nodeType") == "Literal" and right.get("value") == "0":
                    positive.add(self.text(cond.get("leftExpression")))
        for array, pushed in self.pushes(fn):
            if pushed is None:
                continue
            key = self.text(pushed)
            for op, target, value in writes:
                if op != "=" or target.get("nodeType") != "IndexAccess":
                    continue
                mapping = self.state_of(target.get("baseExpression"))
                if mapping is None or self.text(target.get("indexExpression")) != key:
                    continue
                name = array["name"]
                if f"{mapping['name']}[{key}] == 0" in guarded:
                    out.append(distinct_entries(name))
                    if self.text(value) in positive:
                        out.append(f"\\forall j : uint ; j < {name}.length ==> {mapping['name']}[{name}[j]] > 0")
                elif self.type_of(mapping).endswith("=> bool)"):
                    out.append(distinct_entries(name))
                    out.append(f"\\forall j : uint ; j < {name}.length ==> {mapping['name']}[{name}[j]]")
        return out

    def is_block_value(self, node: Dict[str, Any]) -> bool:
        """Whether a value is the time or number of the current block."""
        if node.get("nodeType") == "Identifier" and node.get("name") == "now":
            return self.program.node(node.get("referencedDeclaration")) is None
        base = node.get("expression") or {}
        return (
            node.get("nodeType") == "MemberAccess"
            and node.get("memberName") in ("timestamp", "number")
            and base.get("nodeType") == "Identifier"
            and base.get("name") == "block"
        )

    def value_text(
        self,
        node: Dict[str, Any],
        fn: Dict[str, Any],
        counts: Dict[Optional[int], int],
        bound: Optional[Dict[Any, str]] = None,
        depth: int = 0,
        any_state: bool = False,
    ) -> Optional[str]:
        """
        The text of a stored value, if it is built only from values the call does not change.

        These are literals, arguments, the sender and value of the call, the
        block time and number, constants, and state values the function does
        not write, joined by arithmetic, comparisons and the conditional
        operator, also when written as the add, sub, mul and div of a
        safe-math library. A call to a view or pure function whose body is a
        single return is replaced by the returned expression, with its
        parameters bound to the arguments. With any_state, every state value
        may be read, as for a store a modifier makes before the body runs.
        The value a delete leaves is the zero of the type.
        """
        bound = bound or {}
        kind = node.get("nodeType")
        if kind == "_Zero":
            return _zero_text(node.get("_type") or "")
        if kind == "TupleExpression" and len(node.get("components") or []) == 1:
            return self.value_text(node["components"][0] or {}, fn, counts, bound, depth, any_state)
        constant = re.fullmatch(r"int_const (-?\d+)", str((node.get("typeDescriptions") or {}).get("typeString") or ""))
        if constant:
            return constant.group(1)
        if kind == "Identifier" and node.get("referencedDeclaration") in bound:
            return bound[node["referencedDeclaration"]]
        if self.is_simple(node, fn) or self.is_block_value(node) or self.is_constant(node):
            text = self.text(node)
            return text if re.fullmatch(r"[\w.]+", text) else None
        if kind == "Identifier":
            decl = self.state.get(node.get("referencedDeclaration"))
            if (
                decl is not None
                and (any_state or not counts.get(decl["id"]))
                and re.fullmatch(r"u?int\d*|address|bool", self.type_of(decl))
            ):
                return decl["name"]
            return None
        if kind == "FunctionCall" and node.get("kind") == "typeConversion" and len(node.get("arguments") or []) == 1:
            inner = self.value_text(node["arguments"][0], fn, counts, bound, depth, any_state)
            name = self.text(node.get("expression"))
            target = re.fullmatch(r"type\((.+)\)", str(((node.get("expression") or {}).get("typeDescriptions") or {}).get("typeString") or ""))
            if target and not re.fullmatch(r"\w+", name or ""):
                name = "payable" if target.group(1) == "address payable" else target.group(1)
            if inner is None or not re.fullmatch(r"\w+", name or ""):
                return None
            return f"{name}({inner})"
        if kind == "Conditional":
            parts = [
                self.value_text(node.get(k) or {}, fn, counts, bound, depth, any_state)
                for k in ("condition", "trueExpression", "falseExpression")
            ]
            if any(p is None for p in parts):
                return None
            return f"({parts[0]} ? {parts[1]} : {parts[2]})"
        operator, left, right = None, None, None
        if kind == "BinaryOperation" and node.get("operator") in ("+", "-", "*", "/", "<", "<=", ">", ">=", "==", "!="):
            operator, left, right = node["operator"], node.get("leftExpression") or {}, node.get("rightExpression") or {}
        elif kind == "FunctionCall" and node.get("kind") == "functionCall":
            callee = node.get("expression") or {}
            decl = self.program.node(callee.get("referencedDeclaration"))
            owner = self.program.owner(decl["id"]) if decl is not None else None
            library = owner is not None and owner.get("contractKind") == "library"
            ops = {"add": "+", "sub": "-", "mul": "*", "div": "/"}
            if callee.get("nodeType") == "MemberAccess" and callee.get("memberName") in ops and library and len(node.get("arguments") or []) == 1:
                operator, left, right = ops[callee["memberName"]], callee.get("expression") or {}, node["arguments"][0]
            else:
                return self.inlined_text(node, fn, counts, bound, depth, any_state)
        if operator is None:
            return None
        a = self.value_text(left, fn, counts, bound, depth, any_state)
        b = self.value_text(right, fn, counts, bound, depth, any_state)
        if a is None or b is None:
            return None
        if operator in ("*", "/") and _sum_text(a):
            a = f"({a})"
        if (operator in ("*", "/") and _sum_text(b)) or (operator in ("-", "/") and _binary_text(b)):
            b = f"({b})"
        return f"{a} {operator} {b}"

    def inlined_text(
        self,
        call: Dict[str, Any],
        fn: Dict[str, Any],
        counts: Dict[Optional[int], int],
        bound: Dict[Any, str],
        depth: int,
        any_state: bool,
    ) -> Optional[str]:
        """The returned expression of a view or pure function with a single return, for a call to it."""
        if depth > 3:
            return None
        callee = call.get("expression") or {}
        decl = self.program.called(self.contract, callee)
        if decl is None:
            return None
        if decl.get("stateMutability") not in ("view", "pure"):
            return None
        owner = self.program.owner(decl["id"])
        arguments = list(call.get("arguments") or [])
        if callee.get("nodeType") == "Identifier":
            target = self.program.resolve_function(self.contract, decl)
        elif callee.get("nodeType") == "MemberAccess" and owner is not None and owner.get("contractKind") == "library":
            target = decl
            base = callee.get("expression") or {}
            base_decl = self.program.node(base.get("referencedDeclaration")) if base.get("nodeType") == "Identifier" else None
            if not (base_decl is not None and base_decl.get("nodeType") == "ContractDefinition"):
                arguments = [base] + arguments
        else:
            return None
        statements = (target.get("body") or {}).get("statements") or []
        if len(statements) != 1 or statements[0].get("nodeType") != "Return":
            return None
        params = (target.get("parameters") or {}).get("parameters") or []
        if len(params) != len(arguments):
            return None
        inner: Dict[Any, str] = {}
        for p, a in zip(params, arguments):
            text = self.value_text(a, fn, counts, bound, depth, any_state)
            if text is None:
                return None
            inner[p["id"]] = f"({text})" if _binary_text(text) else text
        return self.value_text(statements[0].get("expression") or {}, fn, counts, inner, depth + 1, any_state)

    def stored_checks(self, fn: Dict[str, Any]) -> List[str]:
        """
        A check on arguments that the call then stores, stated on the stored values.

        After require(fee <= MAX_FEE) and swapFee = fee, or if (a + b > MAX)
        revert followed by x = a and y = b, the comparison is proposed as a
        postcondition with each argument replaced by the place that keeps
        it. A local set once from the arguments, as in uint n = queue.length,
        is read as its value first. Only stores at the top level of the body
        count, each argument stored once. A library call such as
        pool.setFee(fee) counts too when the library stores the value through
        its storage parameter, as self.fee = fee, after its own check.
        """
        out = self.checked_stores(fn, {})
        for st in (fn.get("body") or {}).get("statements") or []:
            call = st.get("expression") or {}
            callee = call.get("expression") or {}
            if st.get("nodeType") != "ExpressionStatement" or call.get("nodeType") != "FunctionCall":
                continue
            if callee.get("nodeType") != "MemberAccess":
                continue
            decl = self.program.called(self.contract, callee)
            if decl is None:
                continue
            if (self.program.owner(decl["id"]) or {}).get("contractKind") != "library":
                continue
            receiver = callee.get("expression") or {}
            named = self.program.node(receiver.get("referencedDeclaration")) if receiver.get("nodeType") == "Identifier" else None
            values = list(call.get("arguments") or [])
            if not (named is not None and named.get("nodeType") == "ContractDefinition"):
                values = [receiver] + values
            params = (decl.get("parameters") or {}).get("parameters") or []
            if len(values) != len(params):
                continue
            storage = {
                str(p.get("name")): self.text(v)
                for p, v in zip(params, values)
                if p.get("storageLocation") == "storage" and p.get("name") and self.root(v) is not None
            }
            if storage:
                out.extend(self.checked_stores(decl, storage))
        return out

    def checked_stores(self, fn: Dict[str, Any], storage: Dict[str, str]) -> List[str]:
        """
        The checks of stored_checks for one body. A store through a storage
        parameter named in storage counts, with the parameter replaced by the
        state it points to.
        """
        params = {p["id"]: str(p.get("name") or "") for p in (fn.get("parameters") or {}).get("parameters") or []}
        places: Dict[int, Optional[str]] = {}
        for st in (fn.get("body") or {}).get("statements") or []:
            e = st.get("expression") or {}
            if st.get("nodeType") != "ExpressionStatement" or e.get("nodeType") != "Assignment" or e.get("operator") != "=":
                continue
            value, target = e.get("rightHandSide") or {}, e.get("leftHandSide") or {}
            ref = value.get("referencedDeclaration") if value.get("nodeType") == "Identifier" else None
            place = self.text(target) if self.root(target) is not None else self.stored_through(target, storage)
            if ref in params and place:
                places[ref] = None if ref in places else place
        assigned = {
            (target or {}).get("referencedDeclaration")
            for _, target, _ in self.writes(fn)
            if (target or {}).get("nodeType") == "Identifier"
        }
        locals_: Dict[str, str] = {}
        for n in walk(fn.get("body") or {}):
            parts = n.get("declarations") or []
            if n.get("nodeType") == "VariableDeclarationStatement" and len(parts) == 1 and parts[0] and n.get("initialValue"):
                if parts[0].get("id") not in assigned:
                    text = self.text(n["initialValue"])
                    if text:
                        locals_[str(parts[0].get("name"))] = f"({text})" if _binary_text(text) else text
        stored = {params[r]: place for r, place in places.items() if place}
        out: List[str] = []
        for op, left, right in self.guards(fn):
            text = f"{self.text(left)} {op} {self.text(right)}"
            for name, value in locals_.items():
                text = re.sub(rf"(?<![\w.]){re.escape(name)}(?!\w)", value, text)
            named = {name for name in params.values() if name and re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", text)}
            if not named or any(name not in stored for name in named):
                continue
            for name in named:
                text = re.sub(rf"(?<![\w.]){re.escape(name)}(?!\w)", stored[name], text)
            out.append(text)
        return out

    def stored_through(self, target: Dict[str, Any], storage: Dict[str, str]) -> Optional[str]:
        """The text of a place reached through a storage parameter, with the state it points to in its place."""
        base = target
        while base and base.get("nodeType") in ("IndexAccess", "MemberAccess"):
            base = base.get("baseExpression") or base.get("expression") or {}
        if base is target or not base or base.get("nodeType") != "Identifier" or base.get("name") not in storage:
            return None
        text = self.text(target)
        name = str(base.get("name"))
        if not text or not text.startswith(name):
            return None
        return storage[name] + text[len(name):]

    def carried_bounds(self, fn: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """
        Bounds a call checks before it grows a value, stated on the value after the call.

        A check require(E + a <= L), with a an argument or a literal, as in
        require(totalSupply() + quantity <= collectionSize) before a mint,
        gives the postcondition E <= L, and E < L for a strict check; so
        does if (E + a > L) revert, in the function, in a modifier before
        its placeholder or in an internal helper the body calls at its top
        level, where a may be a parameter of the modifier or helper. The
        limit may be a value plus or minus a number. A check
        require(X.length <= L) on an array the call pushes to gives
        X.length <= L + 1, and a check E < L on a value the call then moves
        up by one, as in count++, gives E <= L. A check made only inside
        if (g) gives g ==> the bound. A local copied from a value, as in
        uint ts = totalSupply() or Record memory r = records[msg.sender],
        stands for that value, and r.amount for records[msg.sender].amount.
        Unconditional bounds on a state value or on a call without arguments
        are also proposed as contract invariants.
        """
        aliases: Dict[int, str] = {}
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") != "VariableDeclarationStatement" or len(n.get("declarations") or []) != 1:
                continue
            decl = (n.get("declarations") or [None])[0]
            text = self.text(n.get("initialValue"))
            if decl and isinstance(decl.get("id"), int) and re.fullmatch(r"[\w.\[\]]+(\(\))?", text or ""):
                aliases[decl["id"]] = text
        helpers: List[Tuple[Dict[str, Any], Dict[str, str]]] = []
        for st in (fn.get("body") or {}).get("statements") or []:
            call = st.get("expression") or {}
            callee = call.get("expression") or {}
            decl = self.program.called(self.contract, callee) if callee.get("nodeType") == "Identifier" else None
            if call.get("nodeType") == "FunctionCall" and decl is not None:
                if decl.get("visibility") in ("internal", "private"):
                    helper = decl
                    names = [str(p.get("name") or "") for p in (helper.get("parameters") or {}).get("parameters") or []]
                    texts = [self.text(a) for a in call.get("arguments") or []]
                    if len(names) == len(texts):
                        rename = {
                            name: text for name, text in zip(names, texts)
                            if name and re.fullmatch(r"[\w.\[\]]+(\(\))?", text or "")
                        }
                        helpers.append((helper, rename))
        bodies = [fn] + [helper for helper, _ in helpers]
        pushed = {self.text(base) for f in bodies for base, _ in self.pushes(f)}
        stepped = {
            self.text(target)
            for f in bodies
            for op, target, value in self.writes(f)
            if op == "+=" and value.get("nodeType") == "Literal" and str(value.get("value")) == "1"
        }
        posts: List[str] = []
        invariants: List[str] = []
        sources: List[Tuple[List[Dict[str, Any]], Set[Any], Optional[Dict[str, str]]]] = [
            ((fn.get("body") or {}).get("statements") or [], set(), None)
        ]
        for helper, rename in helpers:
            params = {p.get("id") for p in (helper.get("parameters") or {}).get("parameters") or []}
            local_names = {
                str(p.get("name")) for p in (helper.get("parameters") or {}).get("parameters") or [] if p.get("name")
            }
            sources.append(((helper.get("body") or {}).get("statements") or [], params, {n: rename.get(n, "") for n in local_names}))
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "ModifierDefinition":
                continue
            definition = self.program.resolve_modifier(self.contract, decl)
            statements = []
            for st in (definition.get("body") or {}).get("statements") or []:
                if st.get("nodeType") == "PlaceholderStatement":
                    break
                statements.append(st)
            params = {p.get("id") for p in (definition.get("parameters") or {}).get("parameters") or []}
            sources.append((statements, params, None))

        def unwrap(node: Dict[str, Any]) -> Dict[str, Any]:
            while node.get("nodeType") == "TupleExpression" and len(node.get("components") or []) == 1:
                node = node["components"][0] or {}
            return node

        def side(node: Dict[str, Any]) -> Optional[str]:
            node = unwrap(node)
            if node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in aliases:
                return aliases[node["referencedDeclaration"]]
            base = node.get("expression") or {}
            if node.get("nodeType") == "MemberAccess" and base.get("referencedDeclaration") in aliases:
                return f"{aliases[base['referencedDeclaration']]}.{node.get('memberName')}"
            text = self.text(node)
            return text if re.fullmatch(r"[\w.\[\]]+(\([\w.]*\))?", text or "") else None

        def limit_of(node: Dict[str, Any]) -> Optional[str]:
            node = unwrap(node)
            if node.get("nodeType") == "BinaryOperation" and node.get("operator") in ("+", "-"):
                right = unwrap(node.get("rightExpression") or {})
                base = side(node.get("leftExpression") or {})
                if base and right.get("nodeType") == "Literal" and right.get("kind") == "number":
                    return f"{base} {node['operator']} {self.text(right)}"
                return None
            return side(node)

        def renamed(text: str, rename: Optional[Dict[str, str]]) -> Optional[str]:
            for name, value in (rename or {}).items():
                pattern = rf"(?<![\w.]){re.escape(name)}(?!\w)"
                if re.search(pattern, text):
                    if not value:
                        return None
                    text = re.sub(pattern, value, text)
            return text

        def visit(
            statements: List[Dict[str, Any]], guard: Optional[str], params: Set[Any], rename: Optional[Dict[str, str]]
        ) -> None:
            for st in statements:
                parts: List[Tuple[Dict[str, Any], str]] = []
                if st.get("nodeType") == "IfStatement" and st.get("falseBody") is None:
                    condition = unwrap(st.get("condition") or {})
                    body = st.get("trueBody") or {}
                    if _ends_in_revert(body):
                        flipped = {">": "<=", ">=": "<"}.get(str(condition.get("operator")))
                        if condition.get("nodeType") == "BinaryOperation" and flipped:
                            parts.append((condition, flipped))
                    elif guard is None:
                        text = self.text(condition)
                        if text and re.fullmatch(r"!?[\w.]+", text):
                            visit(
                                (body.get("statements") or []) if body.get("nodeType") == "Block" else [body],
                                text,
                                params,
                                rename,
                            )
                        continue
                e = st.get("expression") or {}
                callee = e.get("expression") or {}
                if st.get("nodeType") == "ExpressionStatement" and callee.get("name") == "require" and e.get("arguments"):
                    for part in _conjuncts(e["arguments"][0]):
                        part = unwrap(part)
                        if part.get("nodeType") == "BinaryOperation" and part.get("operator") in ("<=", "<"):
                            parts.append((part, part["operator"]))
                for part, op in parts:
                    left = unwrap(part.get("leftExpression") or {})
                    limit = limit_of(part.get("rightExpression") or {})
                    if limit is None:
                        continue
                    found = None
                    if left.get("nodeType") == "BinaryOperation" and left.get("operator") == "+":
                        amount = unwrap(left.get("rightExpression") or {})
                        if self.is_simple(amount, fn) or self.is_constant(amount) or amount.get("referencedDeclaration") in params:
                            found = (side(left.get("leftExpression") or {}), f"{op} {limit}")
                    elif left.get("nodeType") == "MemberAccess" and left.get("memberName") == "length":
                        if self.text(left.get("expression")) in pushed:
                            found = (self.text(left), f"<= {limit} + 1" if op == "<=" else f"<= {limit}")
                    elif op == "<" and side(left) is not None and side(left) in stepped:
                        found = (side(left), f"<= {limit}")
                    if not found or not found[0]:
                        continue
                    bound_text = renamed(f"{found[0]} {found[1]}", rename)
                    if bound_text is None or (guard and renamed(guard, rename) != guard):
                        continue
                    posts.append(f"{guard} ==> {bound_text}" if guard else bound_text)
                    if guard is None and not re.search(r" [+-] ", found[1]) and re.fullmatch(r"\w+(\(\))?", found[0]):
                        invariants.append(bound_text)

        for statements, params, rename in sources:
            visit(statements, None, params, rename)
        return posts, invariants

    def return_bounds(self, fn: Dict[str, Any]) -> List[str]:
        """
        Checks a function makes on a value it returns, as postconditions.

        A require comparing a named return value, or an element of one at a
        fixed index or at r.length - k, with arguments, their fields and
        constants, as in
        require(amountOut >= params.amountOutMinimum), is proposed as a
        postcondition, since the call returns that value. The return value
        could change after the check, so each is only a candidate.
        """
        returns = {p["id"] for p in (fn.get("returnParameters") or {}).get("parameters") or [] if p.get("name")}
        if not returns:
            return []
        out: List[str] = []

        def is_return(node: Dict[str, Any]) -> bool:
            return node.get("nodeType") == "Identifier" and node.get("referencedDeclaration") in returns

        def returned(node: Dict[str, Any]) -> bool:
            if node.get("nodeType") != "IndexAccess":
                return is_return(node)
            base, index = node.get("baseExpression") or {}, node.get("indexExpression") or {}
            if index.get("nodeType") == "Literal":
                return is_return(base)
            if index.get("nodeType") == "BinaryOperation" and index.get("operator") == "-":
                length = index.get("leftExpression") or {}
                step = index.get("rightExpression") or {}
                return (
                    is_return(base)
                    and step.get("nodeType") == "Literal"
                    and length.get("nodeType") == "MemberAccess"
                    and length.get("memberName") == "length"
                    and self.text(length.get("expression")) == self.text(base)
                )
            return False

        def plain(node: Dict[str, Any]) -> bool:
            for n in walk(node):
                kind = n.get("nodeType")
                if kind == "Identifier":
                    decl = self.program.node(n.get("referencedDeclaration"))
                    if decl is None and n.get("name") not in ("msg", "block", "tx"):
                        return False
                    if decl is not None and decl.get("nodeType") == "VariableDeclaration":
                        if not (decl.get("stateVariable") or self.is_param(n, fn) or decl.get("constant") or decl.get("mutability") == "constant"):
                            return False
                elif kind not in ("MemberAccess", "Literal", "BinaryOperation", "TupleExpression", "IndexAccess"):
                    return False
            return True

        for n in walk(fn.get("body") or {}):
            callee = n.get("expression") or {}
            if n.get("nodeType") != "FunctionCall" or callee.get("name") != "require" or not n.get("arguments"):
                continue
            for part in _conjuncts(n["arguments"][0]):
                if part.get("nodeType") != "BinaryOperation" or part.get("operator") not in ("<", "<=", ">", ">=", "==", "!="):
                    continue
                left, right = part.get("leftExpression") or {}, part.get("rightExpression") or {}
                if (returned(left) and plain(right)) or (returned(right) and plain(left)):
                    text = self.text(part)
                    if text:
                        out.append(text)
        return out

    def bound_place(self, target: Dict[str, Any], bound: Dict[Any, str]) -> Optional[str]:
        """
        The text of a state place written in a callee, with its parameters put in.

        The place must be a state mapping or array entry, or a field of one,
        whose indexes are parameters bound to the caller's arguments,
        constants or literals.
        """
        if self.root(target) is None:
            return None
        text = self.text(target)
        if not text:
            return None
        names: Dict[str, str] = {}
        for n in walk(target):
            if n.get("nodeType") != "Identifier":
                continue
            ref = n.get("referencedDeclaration")
            decl = self.program.node(ref)
            if ref in self.state or (decl is not None and (decl.get("constant") or decl.get("mutability") == "constant")):
                continue
            if ref not in bound:
                return None
            names[str(n.get("name"))] = bound[ref]
        for name, value in names.items():
            text = re.sub(rf"(?<![\w.]){re.escape(name)}(?!\w)", value, text)
        return text

    def called_stores(
        self,
        fn: Dict[str, Any],
        counts: Dict[Optional[int], int],
        statements: Optional[List[Dict[str, Any]]] = None,
        bound: Optional[Dict[Any, str]] = None,
        depth: int = 0,
    ) -> List[str]:
        """
        Stores into scalar state made by internal functions the body calls as statements.

        For a call such as _renounceOwnership() at the top level of the body,
        each top-level store X = value in the callee, with its parameters
        bound to the arguments, is proposed as X == value after the call.
        Calls made the same way inside the callee are followed up to three
        levels, and a callee's local set from a value, as in
        uint currentBlockNumber = getBlockNumber(), stands for that value.
        """
        if depth > 3:
            return []
        if statements is None:
            statements = (fn.get("body") or {}).get("statements") or []
        bound = dict(bound or {})
        out: List[str] = []
        for st in statements:
            kind = st.get("nodeType")
            e = st.get("expression") or {}
            if kind == "VariableDeclarationStatement":
                value = st.get("initialValue")
                decls = st.get("declarations") or []
                if depth and len(decls) == 1 and decls[0] and value is not None:
                    text = self.value_text(value, fn, counts, bound, 0, True)
                    if text is not None:
                        bound[decls[0]["id"]] = f"({text})" if _binary_text(text) else text
                call = value or {}
            elif kind == "ExpressionStatement" and e.get("nodeType") == "Assignment":
                left = e.get("leftHandSide") or {}
                if depth and e.get("operator") == "=" and left.get("nodeType") == "Identifier" and left.get("referencedDeclaration") in self.state:
                    value = self.value_text(e.get("rightHandSide") or {}, fn, counts, bound, 0, True)
                    if value is not None:
                        out.append(f"{left['name']} == {value}")
                elif depth and e.get("operator") == "=" and left.get("nodeType") in ("IndexAccess", "MemberAccess"):
                    place = self.bound_place(left, bound)
                    value = self.value_text(e.get("rightHandSide") or {}, fn, counts, bound, 0, True) if place else None
                    if value is not None:
                        out.append(f"{place} == {value}")
                continue
            elif kind in ("ExpressionStatement", "Return"):
                call = e
            else:
                continue
            callee = call.get("expression") or {}
            if call.get("nodeType") != "FunctionCall" or callee.get("nodeType") != "Identifier":
                continue
            decl = self.program.called(self.contract, callee)
            if decl is None:
                continue
            target = self.program.resolve_function(self.contract, decl)
            inner: Dict[Any, str] = {}
            for p, a in zip((target.get("parameters") or {}).get("parameters") or [], call.get("arguments") or []):
                text = self.value_text(a, fn, counts, bound)
                if text is not None:
                    inner[p["id"]] = text
            out.extend(self.called_stores(fn, counts, (target.get("body") or {}).get("statements") or [], inner, depth + 1))
        return out

    def sender_stores(self, fn: Dict[str, Any]) -> List[str]:
        """
        X == msg.sender for a store X = Y the body makes after checking that the sender is Y.

        The check is a require(msg.sender == Y), or an if (msg.sender != Y ...)
        revert, at the top level of the body; Y is a state value. This is how
        _acceptAdmin sets admin = pendingAdmin.
        """
        checked: Set[Any] = set()
        out: List[str] = []

        def sender_and_state(part: Dict[str, Any], operator: str) -> Optional[Any]:
            if part.get("nodeType") != "BinaryOperation" or part.get("operator") != operator:
                return None
            sides = [part.get("leftExpression") or {}, part.get("rightExpression") or {}]
            texts = [self.text(x) for x in sides]
            if "msg.sender" not in texts:
                return None
            other = sides[1 - texts.index("msg.sender")]
            if other.get("nodeType") == "Identifier" and other.get("referencedDeclaration") in self.state:
                return other["referencedDeclaration"]
            return None

        for st in (fn.get("body") or {}).get("statements") or []:
            e = st.get("expression") or {}
            callee = e.get("expression") or {}
            if st.get("nodeType") == "ExpressionStatement" and callee.get("name") == "require" and e.get("arguments"):
                for part in _conjuncts(e["arguments"][0]):
                    found = sender_and_state(part, "==")
                    if found is not None:
                        checked.add(found)
            elif st.get("nodeType") == "IfStatement" and st.get("falseBody") is None:
                parts, todo = [], [st.get("condition") or {}]
                while todo:
                    node = todo.pop()
                    if node.get("nodeType") == "BinaryOperation" and node.get("operator") == "||":
                        todo += [node.get("leftExpression") or {}, node.get("rightExpression") or {}]
                    else:
                        parts.append(node)
                body = st.get("trueBody") or {}
                ends = (body.get("statements") or [body])[-1:] if body else []
                reverts = ends and (
                    ends[0].get("nodeType") == "RevertStatement"
                    or ((ends[0].get("expression") or {}).get("expression") or {}).get("name") == "revert"
                    or self.codes.ends_in_failure(body, fn)
                )
                if reverts:
                    for part in parts:
                        found = sender_and_state(part, "!=")
                        if found is not None:
                            checked.add(found)
            elif st.get("nodeType") == "ExpressionStatement" and e.get("nodeType") == "Assignment" and e.get("operator") == "=":
                left, right = e.get("leftHandSide") or {}, e.get("rightHandSide") or {}
                if (
                    left.get("nodeType") == "Identifier"
                    and left.get("referencedDeclaration") in self.state
                    and right.get("nodeType") == "Identifier"
                    and right.get("referencedDeclaration") in checked
                ):
                    out.append(f"{left['name']} == msg.sender")
        return out

    def returned_state(self, fn: Dict[str, Any]) -> List[str]:
        """For a function with one return value, result == X for each state value X it returns directly."""
        returns = (fn.get("returnParameters") or {}).get("parameters") or []
        if len(returns) != 1:
            return []
        out: List[str] = []
        for n in walk(fn.get("body") or {}):
            value = n.get("expression") or {}
            if n.get("nodeType") != "Return" or value.get("nodeType") != "Identifier":
                continue
            decl = self.state.get(value.get("referencedDeclaration"))
            if decl is not None and re.fullmatch(r"u?int\d*|address|bool", self.type_of(decl)):
                out.append(f"result == {decl['name']}")
        return sorted(set(out))

    def modifier_stores(self, fn: Dict[str, Any], counts: Dict[Optional[int], int]) -> List[str]:
        """
        Stores into scalar state that a modifier of the function makes before its placeholder.

        Each is proposed as a postcondition of the function, with the value
        read through the helpers it calls, unless the modifier stores into the
        same variable again after its placeholder.
        """
        out: List[str] = []
        for invocation in fn.get("modifiers") or []:
            decl = self.program.node((invocation.get("modifierName") or {}).get("referencedDeclaration"))
            if decl is None or decl.get("nodeType") != "ModifierDefinition":
                continue
            definition = self.program.resolve_modifier(self.contract, decl)
            params = (definition.get("parameters") or {}).get("parameters") or []
            bound: Dict[Any, str] = {}
            for p, a in zip(params, invocation.get("arguments") or []):
                text = self.value_text(a, fn, counts)
                if text is not None:
                    bound[p["id"]] = text
            statements = (definition.get("body") or {}).get("statements") or []
            marks = [i for i, st in enumerate(statements) if st.get("nodeType") == "PlaceholderStatement"]
            later = {
                (n.get("leftHandSide") or {}).get("referencedDeclaration")
                for st in statements[marks[0] + 1:] if marks
                for n in walk(st)
                if n.get("nodeType") == "Assignment"
            }
            for st in statements:
                if st.get("nodeType") == "PlaceholderStatement":
                    break
                e = st.get("expression") or {}
                if st.get("nodeType") != "ExpressionStatement" or e.get("nodeType") != "Assignment" or e.get("operator") != "=":
                    continue
                target = e.get("leftHandSide") or {}
                if target.get("nodeType") != "Identifier" or target.get("referencedDeclaration") not in self.state:
                    continue
                if target.get("referencedDeclaration") in later:
                    continue
                value = self.value_text(e.get("rightHandSide") or {}, fn, counts, bound, 0, True)
                if value is not None:
                    out.append(f"{target['name']} == {value}")
        return out

    def loop_stores(self, fn: Dict[str, Any]) -> List[str]:
        """
        Places a counting loop sets to one value on every pass, stated over all passes.

        For for (uint i = 0; i < n; i++) { if (g) M[e] = v; } at the top level
        of the body, with v free of i and of anything the function writes, g
        and e reading only i, arguments, msg.sender, constants and state the
        function does not write, and M written nowhere else in the function,
        the postcondition is \\forall i: uint256; i < n ==> (g ==> M[e] == v).
        A local set once from such values, as n = xs.length or
        token = pairs[i].token, stands for its value. The loop may sit in an
        unchecked block at the top level of the body.
        """
        params = {p.get("id") for p in (fn.get("parameters") or {}).get("parameters") or []}
        written: Dict[Any, int] = {}
        for _, target, _ in self.writes(fn):
            written[self.root(target)] = written.get(self.root(target), 0) + 1
        single: Dict[Any, str] = {}
        initial: Dict[Any, Dict[str, Any]] = {}
        assigned = {
            (n.get("leftHandSide") or n.get("subExpression") or {}).get("referencedDeclaration")
            for n in walk(fn.get("body") or {})
            if n.get("nodeType") == "Assignment" or (n.get("nodeType") == "UnaryOperation" and n.get("operator") in ("++", "--"))
        }
        for n in walk(fn.get("body") or {}):
            parts = n.get("declarations") or []
            if n.get("nodeType") == "VariableDeclarationStatement" and len(parts) == 1 and parts[0] and n.get("initialValue"):
                single[parts[0].get("id")] = self.text(n["initialValue"])
                if parts[0].get("id") not in assigned:
                    initial[parts[0].get("id")] = n["initialValue"]

        def readable(node: Dict[str, Any], counter: Any, allow_counter: bool, depth: int = 0) -> bool:
            for n in walk(node):
                if n.get("nodeType") == "FunctionCall" and n.get("kind") != "typeConversion":
                    return False
                if n.get("nodeType") != "Identifier":
                    continue
                ref = n.get("referencedDeclaration")
                if ref == counter:
                    if not allow_counter:
                        return False
                    continue
                if ref in initial and depth < 3:
                    if not readable(initial[ref], counter, allow_counter, depth + 1):
                        return False
                    continue
                decl = self.program.node(ref)
                if ref in params or (decl is not None and (decl.get("constant") or decl.get("mutability") in ("constant", "immutable"))):
                    continue
                if decl is not None and decl.get("stateVariable") and not written.get(ref):
                    continue
                if n.get("name") in ("msg", "block", "this"):
                    continue
                return False
            return True

        def uses_counter(node: Dict[str, Any], counter: Any, depth: int) -> bool:
            for n in walk(node):
                ref = n.get("referencedDeclaration") if n.get("nodeType") == "Identifier" else None
                if ref == counter:
                    return True
                if ref in initial and depth < 3 and uses_counter(initial[ref], counter, depth + 1):
                    return True
            return False

        def written_out(node: Dict[str, Any]) -> str:
            text = self.text(node)
            for _ in range(3):
                for n in walk(node):
                    ref = n.get("referencedDeclaration") if n.get("nodeType") == "Identifier" else None
                    if ref in initial:
                        value = self.text(initial[ref])
                        value = f"({value})" if _binary_text(value) else value
                        text = re.sub(rf"(?<![\w.]){re.escape(str(n.get('name')))}(?!\w)", value, text)
            return text

        out: List[str] = []
        loops = []
        for statement in (fn.get("body") or {}).get("statements") or []:
            if statement.get("nodeType") == "UncheckedBlock":
                loops.extend(statement.get("statements") or [])
            else:
                loops.append(statement)
        for loop in loops:
            if loop.get("nodeType") != "ForStatement":
                continue
            init = loop.get("initializationExpression") or {}
            condition = loop.get("condition") or {}
            parts = init.get("declarations") or []
            start = init.get("initialValue")
            if init.get("nodeType") != "VariableDeclarationStatement" or len(parts) != 1 or not parts[0]:
                continue
            if start is not None and (start.get("nodeType") != "Literal" or str(start.get("value")) != "0"):
                continue
            counter = parts[0]
            left, limit = condition.get("leftExpression") or {}, condition.get("rightExpression") or {}
            if condition.get("operator") != "<" or left.get("referencedDeclaration") != counter.get("id"):
                continue
            step = loop.get("loopExpression") or {}
            moved = [
                n for n in walk(loop)
                if (n.get("nodeType") == "Assignment" and (n.get("leftHandSide") or {}).get("referencedDeclaration") == counter["id"])
                or (n.get("nodeType") == "UnaryOperation" and (n.get("subExpression") or {}).get("referencedDeclaration") == counter["id"])
            ]
            if len(moved) != 1 or (moved[0].get("operator") != "++") or moved[0] is not step.get("expression"):
                continue
            bound = self.text(limit)
            if limit.get("nodeType") == "Identifier" and limit.get("referencedDeclaration") in single and not written.get(limit.get("referencedDeclaration")):
                bound = single[limit["referencedDeclaration"]]
                limit = {}
            if limit and not readable(limit, counter["id"], False):
                continue
            if not bound or any(n.get("nodeType") in ("Break", "Continue", "Return") for n in walk(loop)):
                continue
            body = loop.get("body") or {}
            statements = (body.get("statements") or []) if body.get("nodeType") == "Block" else [body]
            stores = []
            for statement in statements:
                if statement.get("nodeType") == "IfStatement" and statement.get("falseBody") is None:
                    inner = statement.get("trueBody") or {}
                    for part in (inner.get("statements") or []) if inner.get("nodeType") == "Block" else [inner]:
                        stores.append((statement.get("condition"), part))
                else:
                    stores.append((None, statement))
            name = str(counter.get("name"))
            for guard, statement in stores:
                e = statement.get("expression") or {}
                if statement.get("nodeType") != "ExpressionStatement" or e.get("nodeType") != "Assignment" or e.get("operator") != "=":
                    continue
                target, value = e.get("leftHandSide") or {}, e.get("rightHandSide") or {}
                root = self.root(target)
                if root is None or written.get(root) != 1 or target.get("nodeType") == "Identifier":
                    continue
                if not readable(value, counter["id"], False) or (guard is not None and not readable(guard, counter["id"], True)):
                    continue
                indexes = []
                place = target
                while place.get("nodeType") in ("IndexAccess", "MemberAccess"):
                    if place.get("nodeType") == "IndexAccess":
                        indexes.append(place.get("indexExpression") or {})
                    place = place.get("baseExpression") or place.get("expression") or {}
                if not all(readable(k, counter["id"], True) for k in indexes):
                    continue
                if not any(uses_counter(k, counter["id"], 0) for k in indexes):
                    continue
                stored = f"{written_out(target)} == {written_out(value)}"
                body_text = f"({written_out(guard)}) ==> {stored}" if guard is not None else stored
                out.append(f"\\forall {name}: uint256; {name} < {bound} ==> {body_text}")
        return out

    def kept_locals(self, fn: Dict[str, Any], counts: Dict[Optional[int], int]) -> Dict[Any, Tuple[Any, str]]:
        """
        Locals that the body stores into a state value and does not change afterwards.

        After height = h; ...; tipHeight = height; with tipHeight written
        only there, later uses of height have the value tipHeight keeps, so
        a later store can be stated on tipHeight. Maps the id of the
        statement that stores the local to the local and the state name.
        """
        statements = (fn.get("body") or {}).get("statements") or []
        out: Dict[Any, Tuple[Any, str]] = {}
        for i, st in enumerate(statements):
            e = st.get("expression") or {}
            if st.get("nodeType") != "ExpressionStatement" or e.get("nodeType") != "Assignment" or e.get("operator") != "=":
                continue
            left, right = e.get("leftHandSide") or {}, e.get("rightHandSide") or {}
            if left.get("nodeType") != "Identifier" or right.get("nodeType") != "Identifier":
                continue
            state = self.state.get(left.get("referencedDeclaration"))
            local = self.program.node(right.get("referencedDeclaration"))
            if state is None or counts.get(state["id"]) != 1 or local is None or local.get("stateVariable"):
                continue
            if local["id"] in {p.get("id") for p in (fn.get("parameters") or {}).get("parameters") or []}:
                continue
            later = [n for later_st in statements[i + 1:] for n in walk(later_st)]
            if any(
                n.get("nodeType") in ("Assignment", "UnaryOperation")
                and ((n.get("leftHandSide") or n.get("subExpression") or {}).get("referencedDeclaration") == local["id"])
                for n in later
            ):
                continue
            out[e.get("id")] = (local["id"], str(state["name"]))
        return out

    def struct_fields(self, value: Dict[str, Any]) -> Optional[List[Tuple[str, Dict[str, Any]]]]:
        """The fields of a struct built in place, as S(a, b) or S({x: a, y: b}), with their values."""
        if value.get("nodeType") != "FunctionCall" or value.get("kind") != "structConstructorCall":
            return None
        decl = self.program.node((value.get("expression") or {}).get("referencedDeclaration"))
        if decl is None or decl.get("nodeType") != "StructDefinition":
            return None
        members = [str(m.get("name")) for m in decl.get("members") or []]
        arguments = list(value.get("arguments") or [])
        names = list(value.get("names") or []) or members
        if len(names) != len(arguments):
            return None
        return list(zip(names, arguments))

    def assignments(self, fn: Dict[str, Any], writes) -> List[str]:
        counts: Dict[Optional[int], int] = {}
        for _, target, _ in writes:
            counts[self.root(target)] = counts.get(self.root(target), 0) + 1
        for base, _ in self.pushes(fn):
            key = base.get("referencedDeclaration")
            counts[key] = counts.get(key, 0) + 1
        top = [
            s.get("expression") or {}
            for s in (fn.get("body") or {}).get("statements") or []
            if s.get("nodeType") == "ExpressionStatement"
        ]
        pointers: Dict[int, str] = {}
        for n in walk(fn.get("body") or {}):
            if n.get("nodeType") != "VariableDeclarationStatement" or len(n.get("declarations") or []) != 1:
                continue
            decl = (n.get("declarations") or [None])[0]
            init = n.get("initialValue") or {}
            if (
                decl
                and decl.get("storageLocation") == "storage"
                and init.get("nodeType") == "IndexAccess"
                and self.state_of(init.get("baseExpression")) is not None
                and self.is_simple(init.get("indexExpression"), fn)
            ):
                pointers[decl["id"]] = self.text(init)
        places: Dict[str, int] = {}
        for _, target, _ in writes:
            places[self.text(target)] = places.get(self.text(target), 0) + 1
        pointer_writes: Dict[str, int] = {}
        for _, target, _ in writes:
            base = target.get("expression") or {}
            if target.get("nodeType") == "MemberAccess" and base.get("referencedDeclaration") in pointers:
                field_text = f"{pointers[base['referencedDeclaration']]}.{target.get('memberName')}"
                pointer_writes[field_text] = pointer_writes.get(field_text, 0) + 1
        out = []
        starts = self.kept_locals(fn, counts)
        kept: Dict[Any, str] = {}
        for e in top:
            if e.get("id") in starts:
                local, name = starts[e["id"]]
                kept[local] = name
            if e.get("nodeType") == "UnaryOperation" and e.get("operator") == "delete":
                target = e.get("subExpression") or {}
                kind = str((target.get("typeDescriptions") or {}).get("typeString") or "")
                e = {"nodeType": "Assignment", "operator": "=", "leftHandSide": target, "rightHandSide": {"nodeType": "_Zero", "_type": kind}}
            if e.get("nodeType") == "Assignment" or (
                e.get("nodeType") == "UnaryOperation" and e.get("operator") in ("++", "--")
            ):
                target = (e.get("leftHandSide") if e.get("nodeType") == "Assignment" else e.get("subExpression")) or {}
                base = target.get("expression") or {}
                if target.get("nodeType") == "MemberAccess" and base.get("referencedDeclaration") in pointers:
                    left = f"{pointers[base['referencedDeclaration']]}.{target.get('memberName')}"
                    if pointer_writes.get(left) != 1:
                        continue
                    if e.get("nodeType") == "UnaryOperation":
                        out.append(f"{left} == old({left}) {'+' if e['operator'] == '++' else '-'} 1")
                        continue
                    value, op = e.get("rightHandSide") or {}, e.get("operator")
                    amount = self.value_text(value, fn, counts)
                    if amount is None:
                        continue
                    if op == "=":
                        out.append(f"{left} == {amount}")
                        if self.is_block_value(value):
                            out.append(f"{left} >= {amount}")
                    elif op == "+=":
                        out.append(f"{left} == old({left}) + {amount}")
                    elif op == "-=":
                        out.append(f"{left} == old({left}) - ({amount})" if _sum_text(amount) else f"{left} == old({left}) - {amount}")
                    continue
            if e.get("nodeType") == "Assignment" and e.get("operator") == "=":
                fields = self.struct_fields(e.get("rightHandSide") or {})
                target = e.get("leftHandSide") or {}
                if fields is not None:
                    index = target.get("indexExpression") if target.get("nodeType") == "IndexAccess" else None
                    stored = index is not None and index.get("nodeType") == "Identifier" and index.get("referencedDeclaration") in kept
                    if counts.get(self.root(target)) == 1 and self.root(target) is not None and (index is None or stored or self.is_simple(index, fn)):
                        left = self.text(target)
                        if stored:
                            left = re.sub(rf"\[{re.escape(str(index.get('name')))}\]$", f"[{kept[index['referencedDeclaration']]}]", left)
                        for name, part in fields:
                            amount = self.value_text(part, fn, counts, kept)
                            if amount is not None and not re.search(r"string|struct|\[|mapping|^bytes(?!\d)", self.type_of(part)):
                                out.append(f"{left}.{name} == {amount}")
                    continue
            if e.get("nodeType") == "Assignment":
                target, value, op = e.get("leftHandSide") or {}, e.get("rightHandSide") or {}, e.get("operator")
                amount = self.value_text(value, fn, counts)
                entry_field = target.get("nodeType") == "MemberAccess" and (target.get("expression") or {}).get("nodeType") == "IndexAccess"
                once = counts.get(self.root(target)) == 1 or (entry_field and places.get(self.text(target)) == 1)
                if not once or amount is None:
                    continue
                if entry_field:
                    if not self.is_simple((target.get("expression") or {}).get("indexExpression"), fn):
                        continue
                elif target.get("nodeType") == "IndexAccess" and not self.is_simple(target.get("indexExpression"), fn):
                    continue
                elif self.state_of(target) is None and target.get("nodeType") != "IndexAccess":
                    continue
                left = self.text(target)
                if op == "=":
                    out.append(f"{left} == {amount}")
                    if self.is_block_value(value):
                        out.append(f"{left} >= {amount}")
                elif op == "+=":
                    out.append(f"{left} == old({left}) + {amount}")
                elif op == "-=":
                    out.append(f"{left} == old({left}) - ({amount})" if _sum_text(amount) else f"{left} == old({left}) - {amount}")
            elif e.get("nodeType") == "UnaryOperation" and e.get("operator") in ("++", "--"):
                target = e.get("subExpression") or {}
                if self.state_of(target) is not None and counts.get(self.root(target)) == 1:
                    left = self.text(target)
                    out.append(f"{left} == old({left}) {'+' if e['operator'] == '++' else '-'} 1")
            elif e.get("nodeType") == "FunctionCall":
                callee = e.get("expression") or {}
                base = callee.get("expression") or {}
                if callee.get("memberName") == "push" and self.state_of(base) is not None:
                    if counts.get(base.get("referencedDeclaration")) == 1:
                        out.append(f"{base['name']}.length == old({base['name']}.length) + 1")
        return out


NEGATED = {"<": ">=", "<=": ">", ">": "<=", ">=": "<"}


def _depth_zero(text: str, operators: str) -> bool:
    depth = 0
    for i, ch in enumerate(text):
        depth += ch in "(["
        depth -= ch in ")]"
        if depth == 0 and ch in operators and 0 < i < len(text) - 1 and text[i - 1] == " " and text[i + 1] == " ":
            return True
    return False


def _sum_text(text: str) -> bool:
    return _depth_zero(text, "+-")


def _binary_text(text: str) -> bool:
    return _depth_zero(text, "+-*/")


def _conjuncts(cond: Dict[str, Any]) -> List[Dict[str, Any]]:
    if cond.get("nodeType") == "BinaryOperation" and cond.get("operator") == "&&":
        return _conjuncts(cond.get("leftExpression") or {}) + _conjuncts(cond.get("rightExpression") or {})
    return [cond]


def _zero_text(kind: str) -> Optional[str]:
    """The zero value of a simple type, as delete leaves it."""
    kind = re.sub(r" (storage|memory|calldata)\b.*$", "", kind.strip())
    if kind in ("address", "address payable"):
        return "address(0)"
    if kind == "bool":
        return "false"
    if re.fullmatch(r"u?int\d*", kind):
        return "0"
    if re.fullmatch(r"bytes\d+", kind):
        return f"{kind}(0)"
    return None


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


def mine(program: Program, contract: str, source: bytes) -> Mined:
    return Miner(program, contract, source).mine()
