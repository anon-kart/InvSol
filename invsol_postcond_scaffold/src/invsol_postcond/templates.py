from __future__ import annotations

import re

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

MIN_SUPPORT = 2


@dataclass
class DynamicInvariant:
    """One candidate produced by a named template, with its evidence."""

    template: str
    expr: str
    scope: str
    function: str = ""
    support: int = 0
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "template": self.template,
            "expr": self.expr,
            "scope": self.scope,
            "function": self.function,
            "support": self.support,
            "note": self.note,
        }


def _state_types(ir: Dict[str, Any]) -> Dict[str, str]:
    contract = ir.get("contract") or ir
    state = contract.get("state") or {}
    out: Dict[str, str] = {}
    for variable in state.get("variables") or []:
        if variable.get("name"):
            out[variable["name"]] = str(variable.get("type") or "")
    return out


def _mapping_value_types(ir: Dict[str, Any]) -> Dict[str, str]:
    contract = ir.get("contract") or ir
    state = contract.get("state") or {}
    return {
        entry["name"]: str(entry.get("value") or "")
        for entry in (state.get("mappings") or [])
        if entry.get("name")
    }


def _functions_with_external_calls(ir: Dict[str, Any]) -> Set[str]:
    contract = ir.get("contract") or ir
    out: Set[str] = set()
    for fn in contract.get("functions") or []:
        if fn.get("external_calls"):
            out.add(fn.get("name") or "")
    return out


def monotonic_counter(calls: Sequence[Any]) -> List[DynamicInvariant]:
    """
    Values that never decrease from one call boundary to the next.

    A counter that only ever grows is the shape InvCon calls MonotonicCounter.
    A value that never changed at all is excluded, because reporting it as
    monotonic would say nothing about the contract.
    """
    seen: Dict[str, int] = {}
    grew: Dict[str, bool] = {}

    for call in calls:
        for name, after in call.post.values.items():
            before = call.pre.values.get(name)
            if before is None:
                continue
            if after < before:
                seen[name] = -1
                continue
            if seen.get(name, 0) >= 0:
                seen[name] = seen.get(name, 0) + 1
                grew[name] = grew.get(name, False) or after > before

    out: List[DynamicInvariant] = []
    for name, support in sorted(seen.items()):
        if support < MIN_SUPPORT or not grew.get(name):
            continue
        out.append(
            DynamicInvariant(
                template="MonotonicCounter",
                expr=f"{name} >= old({name})",
                scope="contract",
                support=support,
            )
        )
    return out


def allowance_non_negativity(
    calls: Sequence[Any], value_types: Dict[str, str]
) -> List[DynamicInvariant]:
    """
    Mapping values that stay non-negative even though they are reduced.

    On an unsigned mapping this is only worth reporting once a decrease has
    actually been observed, since otherwise the bound holds by typing alone and
    carries no information about the contract.
    """
    support: Dict[str, int] = {}
    decreased: Dict[str, bool] = {}
    negative: Set[str] = set()

    for call in calls:
        for name, after in call.post.mappings.items():
            before = call.pre.mappings.get(name) or {}
            for key, value in after.items():
                if value < 0:
                    negative.add(name)
                    continue
                support[name] = support.get(name, 0) + 1
                if key in before and value < before[key]:
                    decreased[name] = True

    out: List[DynamicInvariant] = []
    for name in sorted(support):
        if name in negative or not decreased.get(name):
            continue
        if support[name] < MIN_SUPPORT:
            continue
        out.append(
            DynamicInvariant(
                template="AllowanceNonNegativity",
                expr=f"forall k in observed({name}): {name}[k] >= 0",
                scope="contract",
                support=support[name],
                note=f"value type {value_types.get(name, 'unknown')}, decrease observed",
            )
        )
    return out


def distinct_address_precondition(
    calls: Sequence[Any], state_types: Dict[str, str]
) -> List[DynamicInvariant]:
    """
    Address arrays whose observed entries were never repeated.

    Duplicate entries are what make a payout loop pay someone twice, so an
    array that stays free of them is worth stating.
    """
    support: Dict[str, int] = {}
    repeated: Set[str] = set()

    for call in calls:
        for snapshot in (call.pre, call.post):
            for name, entries in snapshot.elements.items():
                if "address" not in state_types.get(name, ""):
                    continue
                values = list(entries.values())
                if len(values) < 2:
                    continue
                if len(set(values)) != len(values):
                    repeated.add(name)
                    continue
                support[name] = support.get(name, 0) + 1

    return [
        DynamicInvariant(
            template="DistinctAddressPrecondition",
            expr=f"forall j, k (j != k): {name}[j] != {name}[k]",
            scope="contract",
            support=support[name],
        )
        for name in sorted(support)
        if name not in repeated and support[name] >= MIN_SUPPORT
    ]


def sum_mapping_bound(calls: Sequence[Any]) -> List[DynamicInvariant]:
    """
    Mappings whose observed entries always summed to at most some scalar.

    This is the SumMappingBound shape from Section 3.4.1, the mapping analogue
    of totalSupply bounding the balances.
    """
    support: Dict[str, int] = {}
    broken: Set[str] = set()

    for call in calls:
        for snapshot in (call.pre, call.post):
            for name, entries in snapshot.mappings.items():
                if not entries:
                    continue
                total = sum(entries.values())
                for scalar, value in snapshot.values.items():
                    if scalar.endswith("_length"):
                        continue
                    pair = f"{name}|{scalar}"
                    if total > value:
                        broken.add(pair)
                    else:
                        support[pair] = support.get(pair, 0) + 1

    out: List[DynamicInvariant] = []
    for pair in sorted(support):
        if pair in broken or support[pair] < MIN_SUPPORT:
            continue
        name, scalar = pair.split("|", 1)
        out.append(
            DynamicInvariant(
                template="SumMappingBound",
                expr=f"sum(observed({name})) <= {scalar}",
                scope="contract",
                support=support[pair],
            )
        )
    return out


def _entry_names(call: Any, location: str, key: str, state_types: Dict[str, str]) -> List[str]:
    """
    Source expressions for a recorded mapping entry or struct field.

    The probe logs an entry by the value of its key, so the key is named after
    whatever in the call carried that value: the sender or a parameter. A
    struct field arrives flattened, as Acc_balance, and is read back as
    Acc[key].balance.
    """
    keys = [
        "msg.sender" if arg == "msg_sender" else arg
        for arg, value in sorted(call.pre.args.items())
        if value == key
    ]
    base, field_name = location, ""
    if location not in state_types:
        for cut in range(location.find("_"), len(location)):
            if cut > 0 and location[cut] == "_" and location[:cut] in state_types:
                base, field_name = location[:cut], location[cut + 1 :]
                break
    suffix = f".{field_name}" if field_name else ""
    return [f"{base}[{k}]{suffix}" for k in keys]


def reentrancy_guarded_state(
    calls: Sequence[Any], with_external_calls: Set[str], state_types: Optional[Dict[str, str]] = None
) -> List[DynamicInvariant]:
    """
    How the state of a function that makes an external call moves across it.

    Section 3.4.1 asks for state that does not move across an external call
    boundary, which is what makes a reentrant re-entry harmless. A value that
    never changed gives x == old(x). A value or a mapping entry that only ever
    moved one way, such as the caller's balance in a withdrawal, gives
    x <= old(x) or x >= old(x): one uninterrupted run of the function moves it
    that way, and a call back into the contract between the external call and
    the function's own update is what can break it.
    """
    state_types = state_types or {}
    support: Dict[str, int] = {}
    changed: Set[str] = set()
    moves: Dict[str, List[int]] = {}

    def observe(pair: str, before: int, after: int) -> None:
        moves.setdefault(pair, []).append((after > before) - (after < before))

    for call in calls:
        if call.function not in with_external_calls:
            continue
        for name, before in call.pre.values.items():
            after = call.post.values.get(name)
            if after is None:
                continue
            pair = f"{call.function}|{name}"
            observe(pair, before, after)
            if after != before:
                changed.add(pair)
            else:
                support[pair] = support.get(pair, 0) + 1
        for location, entries in call.pre.mappings.items():
            later = call.post.mappings.get(location) or {}
            for key, before in entries.items():
                if key not in later:
                    continue
                for name in _entry_names(call, location, key, state_types):
                    observe(f"{call.function}|{name}", before, later[key])

    out: List[DynamicInvariant] = []
    for pair in sorted(support):
        if pair in changed or support[pair] < MIN_SUPPORT:
            continue
        function, name = pair.split("|", 1)
        out.append(
            DynamicInvariant(
                template="ReentrancyGuardedState",
                expr=f"{name} == old({name})",
                scope="function",
                function=function,
                support=support[pair],
                note="held across an external call",
            )
        )
    for pair in sorted(moves):
        directions = set(moves[pair]) - {0}
        if len(directions) != 1 or len(moves[pair]) < MIN_SUPPORT:
            continue
        function, name = pair.split("|", 1)
        direction = directions.pop()
        out.append(
            DynamicInvariant(
                template="ReentrancyGuardedState",
                expr=f"{name} {'<=' if direction < 0 else '>='} old({name})",
                scope="function",
                function=function,
                support=len(moves[pair]),
                note="moved one way across an external call",
            )
        )
    return out


def valid_sender_constraint(
    calls: Sequence[Any], state_types: Dict[str, str]
) -> List[DynamicInvariant]:
    """
    Mappings whose observed keys always came from a recorded address array.

    A mapping keyed by an authorised set is the ValidSenderConstraint shape:
    every key that was touched also appears in the array the contract keeps.
    """
    support: Dict[str, int] = {}
    outside: Set[str] = set()

    for call in calls:
        # Only the post-state counts. A function that records a caller writes
        # the mapping entry before appending to the array, so its entry
        # snapshot shows a key that is not yet a member.
        for snapshot in (call.post,):
            arrays = {
                name: set(entries.values())
                for name, entries in snapshot.elements.items()
                if "address" in state_types.get(name, "") and entries
            }
            for mapping, entries in snapshot.mappings.items():
                if not entries:
                    continue
                for array, members in arrays.items():
                    pair = f"{mapping}|{array}"
                    if set(entries) <= members:
                        support[pair] = support.get(pair, 0) + 1
                    else:
                        outside.add(pair)

    out: List[DynamicInvariant] = []
    for pair in sorted(support):
        if pair in outside or support[pair] < MIN_SUPPORT:
            continue
        mapping, array = pair.split("|", 1)
        out.append(
            DynamicInvariant(
                template="ValidSenderConstraint",
                expr=f"forall k in observed({mapping}): k in {array}",
                scope="contract",
                support=support[pair],
            )
        )
    return out


SENDER = r"(?:msg\.sender|tx\.origin)"


def _conditions(ir: Dict[str, Any]) -> Dict[str, List[str]]:
    """Sender checks by function, from require statements and modifiers."""
    contract = ir.get("contract") or ir
    found: Dict[str, List[str]] = {}
    for fn in contract.get("functions") or []:
        found.setdefault(fn.get("name") or "", []).extend(fn.get("requires") or [])
    for dep in contract.get("access_dependencies") or []:
        found.setdefault(dep.get("function") or "", []).append(dep.get("condition") or "")
    return found


def _checks_sender(condition: str, name: str) -> bool:
    word = re.escape(name)
    return bool(
        re.search(rf"{SENDER}\s*[!=]=\s*{word}\b", condition)
        or re.search(rf"\b{word}\s*[!=]=\s*{SENDER}", condition)
    )


def sender_roles(calls: Sequence[Any], ir: Dict[str, Any], state_types: Dict[str, str]) -> List[DynamicInvariant]:
    """
    Who may act for a role variable such as owner, and who may replace it.

    A role variable is an address in storage that some check compares with
    msg.sender or tx.origin, in a function or in a modifier, even one no
    function uses; a modifier of the form if (msg.sender == V) _; counts
    too. The role is proposed to change only by its holder:
    V != old(V) ==> msg.sender == old(V). An address that only the holder
    may set, such as a pending owner in a two-step handover, may also make
    the change, and so may the holder of another role whose check guards a
    function that writes V, such as a CEO appointing a CFO. This needs the
    role seen in at least MIN_SUPPORT snapshots.
    A function whose own check names the role alone, without another sender
    allowed by ||, gets msg.sender == old(V) as its postcondition unless an
    observed call came from someone else. This one needs no observation at
    all, since the check states the intent; a check written against
    tx.origin lets other senders through, which the auditor then shows.
    """
    contract = ir.get("contract") or ir
    conditions = _conditions(ir)
    modifier_checks = [c for conds in (contract.get("modifier_requires") or {}).values() for c in conds]
    skip_guards = contract.get("modifier_guards") or {}
    addresses = [name for name, t in state_types.items() if t.strip().startswith("address") and "[" not in t]
    every_check = list(conditions.values()) + [modifier_checks] + list(skip_guards.values())
    roles = [v for v in addresses if any(_checks_sender(c, v) for conds in every_check for c in conds)]
    observed: Dict[str, int] = {}
    for call in calls:
        for name in call.pre.addresses:
            observed[name] = observed.get(name, 0) + 1

    out: List[DynamicInvariant] = []
    for role in roles:
        guarded = {f for f, conds in conditions.items() if any(_checks_sender(c, role) for c in conds)}
        out.extend(_guarded_postconditions(calls, conditions, guarded, role))
        if observed.get(role, 0) < MIN_SUPPORT:
            continue
        admitted = guarded | {
            fn.get("name")
            for fn in contract.get("functions") or []
            if any(_checks_sender(c, role) for m in fn.get("modifiers") or [] for c in skip_guards.get(m, []))
        }
        delegates = sorted(
            {
                w.get("var")
                for fn in contract.get("functions") or []
                if fn.get("name") in admitted
                for w in fn.get("storage_writes") or []
                if w.get("var") in addresses and w.get("var") != role and w.get("key") is None
            }
        )
        appointers = sorted(
            {
                other
                for fn in contract.get("functions") or []
                if any(w.get("var") == role and w.get("key") is None for w in fn.get("storage_writes") or [])
                for other in roles
                if other != role
                and any(_checks_sender(c, other) and "||" not in c for c in conditions.get(fn.get("name") or "", []))
            }
            - set(delegates)
        )
        delegates = delegates + appointers
        allowed = " || ".join(f"msg.sender == old({who})" for who in [role] + delegates)
        out.append(
            DynamicInvariant(
                template="ValidSenderConstraint",
                expr=f"{role} != old({role}) ==> " + (f"({allowed})" if delegates else allowed),
                scope="contract",
                support=observed.get(role, 0),
                note="role guarded by a sender check",
            )
        )
    members = _members(conditions, modifier_checks, state_types)
    out.extend(_member_roles(calls, contract, members))
    out.extend(_destruction(contract, roles, members, addresses))
    return out


DESTROY = ("selfdestruct", "suicide")


def _destruction(
    contract: Dict[str, Any], roles: List[str], members: Dict[str, str], addresses: List[str]
) -> List[DynamicInvariant]:
    """
    Only a role holder may destroy the contract.

    Ending the contract is a change like handing over a role, so the same
    rule applies: destroyed() ==> (msg.sender == old(V) || ...), over the
    roles and memberships the contract checks, and the addresses that a
    destroying function compares with the sender in its own if statements,
    as in if (msg.sender == owner) selfdestruct(owner);. A contract that
    checks no sender at all gives no one that right, which reads
    destroyed() == false. The candidate is proposed only when some function
    other than the constructor calls selfdestruct.
    """
    destroying = [
        fn for fn in contract.get("functions") or []
        if fn.get("name") != "constructor" and not fn.get("is_constructor")
        and any(call in DESTROY for call in fn.get("internal_calls") or [])
    ]
    if not destroying:
        return []
    branches = contract.get("branch_conditions") or {}
    tested = [c for fn in destroying for c in branches.get(fn.get("name") or "", [])]
    named = list(roles) + [a for a in addresses if a not in roles and any(_checks_sender(c, a) for c in tested)]
    holders = [f"msg.sender == old({role})" for role in named] + [members[name] for name in sorted(members)]
    if holders:
        expr = "destroyed() ==> " + (holders[0] if len(holders) == 1 else "(" + " || ".join(holders) + ")")
    else:
        expr = "destroyed() == false"
    return [
        DynamicInvariant(
            template="ValidSenderConstraint",
            expr=expr,
            scope="contract",
            support=0,
            note="only a role holder may destroy the contract",
        )
    ]


def _guarded_postconditions(
    calls: Sequence[Any], conditions: Dict[str, List[str]], guarded: Set[str], role: str
) -> List[DynamicInvariant]:
    out: List[DynamicInvariant] = []
    for function in sorted(guarded):
        if any("||" in c for c in conditions[function] if _checks_sender(c, role)):
            continue
        seen = [c for c in calls if c.function == function and role in c.pre.addresses and "msg_sender" in c.pre.args]
        if any(c.pre.args["msg_sender"] != c.pre.addresses[role] for c in seen):
            continue
        out.append(
            DynamicInvariant(
                template="ValidSenderConstraint",
                expr=f"msg.sender == old({role})",
                scope="function",
                function=function,
                support=len(seen),
                note="no observed call came from anyone else",
            )
        )
    return out


def _members(conditions: Dict[str, List[str]], modifier_checks: List[str], state_types: Dict[str, str]) -> Dict[str, str]:
    """Membership mappings that a sender check uses, with the expression a member satisfies."""
    checks = [c for conds in conditions.values() for c in conds] + modifier_checks
    members: Dict[str, str] = {}
    for name, t in state_types.items():
        if not t.replace(" ", "").startswith("mapping(address=>"):
            continue
        value = t.replace(" ", "").split("=>", 1)[1].rstrip(")")
        if value not in ("bool", "address", "addresspayable"):
            continue
        entry = rf"\b{re.escape(name)}\[\s*{SENDER}\s*\]"
        if any(re.search(rf"{entry}\s*(?:!=\s*(?:0|address\(0\)|false)|==\s*true|(?=\s*(?:\)|&&|\|\||$)))", c) for c in checks):
            members[name] = f"old({name}[msg.sender])" if value == "bool" else f"old({name}[msg.sender]) != 0"
    return members


def _member_roles(calls: Sequence[Any], contract: Dict[str, Any], members: Dict[str, str]) -> List[DynamicInvariant]:
    """
    Roles held as membership in a mapping keyed by address, such as owners.

    A mapping from addresses to flags or addresses counts when a check
    accepts a sender by its entry being set: M[msg.sender],
    M[msg.sender] == true, or M[msg.sender] != 0. Mappings to amounts are
    left out, since a balance check is not a membership check. Every
    function other than the constructor that writes the mapping at a key
    other than msg.sender is then proposed to be callable only by a member,
    old(M[msg.sender]) != 0, so that only members add or remove others.
    A function that writes only the sender's own entry, such as a sign-up,
    is left out.
    """
    out: List[DynamicInvariant] = []
    if not members:
        return out
    for fn in contract.get("functions") or []:
        name = fn.get("name") or ""
        if not name or name == "constructor" or fn.get("is_constructor"):
            continue
        written = {
            w.get("var") for w in fn.get("storage_writes") or []
            if (w.get("key") or "").replace(" ", "") not in ("msg.sender", "tx.origin")
        }
        for mapping, member in sorted(members.items()):
            if mapping in written:
                out.append(
                    DynamicInvariant(
                        template="ValidSenderConstraint",
                        expr=member,
                        scope="function",
                        function=name,
                        support=len(calls),
                        note=f"only a member may change {mapping}",
                    )
                )
    return out


def explore(calls: Sequence[Any], ir: Dict[str, Any]) -> List[DynamicInvariant]:
    """
    Run every template over the observed calls.

    Each template needs the same relation to hold on at least MIN_SUPPORT
    observations and never to be contradicted, so a single lucky execution
    cannot produce a candidate.
    """
    state_types = _state_types(ir)
    value_types = _mapping_value_types(ir)
    external = _functions_with_external_calls(ir)

    found: List[DynamicInvariant] = []
    found.extend(monotonic_counter(calls))
    found.extend(allowance_non_negativity(calls, value_types))
    found.extend(distinct_address_precondition(calls, state_types))
    found.extend(sum_mapping_bound(calls))
    found.extend(reentrancy_guarded_state(calls, external, state_types))
    found.extend(valid_sender_constraint(calls, state_types))
    found.extend(sender_roles(calls, ir, state_types))
    found.extend(fixed_state(calls, ir, state_types))
    found.extend(bounded_work(calls, ir, state_types))
    return found


VALUE_TYPE = re.compile(r"^(address( payable)?|bool|u?int\d*|bytes\d+)$")


def fixed_state(calls: Sequence[Any], ir: Dict[str, Any], state_types: Dict[str, str]) -> List[DynamicInvariant]:
    """
    State that only the constructor sets keeps its value: V == old(V).

    The candidates are state variables of a value type, not declared
    constant or immutable, that no function other than the constructor
    assigns, read from the code, and that no recorded call changed. Ordinary functions then cannot break the
    relation, so a refutation shows a write the functions themselves do not
    contain: code that a delegatecall runs on this contract's storage, or an
    array element written far enough out to reach another variable.
    """
    contract = ir.get("contract") or ir
    written: Set[str] = set(contract.get("fixed_by_code") or [])
    for fn in contract.get("functions") or []:
        if fn.get("name") == "constructor" or fn.get("is_constructor"):
            continue
        written.update(w.get("var") for w in fn.get("storage_writes") or [])
    changed: Set[str] = set()
    for call in calls:
        for before, after in ((call.pre.values, call.post.values), (call.pre.addresses, call.post.addresses)):
            for name, value in before.items():
                if name in after and after[name] != value:
                    changed.add(name)
    out: List[DynamicInvariant] = []
    for name, kind in sorted(state_types.items()):
        if name in written or name in changed or not VALUE_TYPE.match(kind.strip()):
            continue
        out.append(
            DynamicInvariant(
                template="FixedState",
                expr=f"{name} == old({name})",
                scope="contract",
                support=len(calls),
                note="assigned only by the constructor",
            )
        )
    return out


BLOCK_GAS_LIMIT = 8_000_000
SLOT_CLEAR_GAS = 5_000
WORK_BOUND = BLOCK_GAS_LIMIT // SLOT_CLEAR_GAS
DYNAMIC_ARRAY = re.compile(r"\[\]\s*$")


def bounded_work(calls: Sequence[Any], ir: Dict[str, Any], state_types: Dict[str, str]) -> List[DynamicInvariant]:
    """
    An array that one call goes through as a whole stays small enough for a block.

    A loop bounded by A.length, or a statement that replaces or deletes the
    whole of a storage array, costs gas in proportion to the array's length.
    Clearing a slot costs about 5,000 gas, so with a block gas limit of 8
    million a single call can handle at most 1,600 elements. For such an
    array that some function other than the constructor writes, the
    candidate is the contract invariant A.length <= 1600. A refutation shows
    a function that lets the array grow past what one call can process, so
    the function that goes through it can no longer finish. The candidate is
    kept when a recorded run already went past the bound, since that run is
    the first sign of the problem.
    """
    contract = ir.get("contract") or ir
    arrays = {name for name, kind in state_types.items() if DYNAMIC_ARRAY.search(kind.strip())}
    written: Set[str] = set()
    processed: Set[str] = set()
    for fn in contract.get("functions") or []:
        if fn.get("name") == "constructor" or fn.get("is_constructor"):
            continue
        for write in fn.get("storage_writes") or []:
            name = write.get("var")
            if name not in arrays:
                continue
            written.add(name)
            if write.get("key") is None and write.get("kind") in ("assign", "update"):
                processed.add(name)
        for loop in fn.get("loops") or []:
            guard = str(loop.get("guard") or "")
            processed.update(name for name in arrays if re.search(rf"\b{re.escape(name)}\.length\b", guard))
    out: List[DynamicInvariant] = []
    for name in sorted(processed & written):
        out.append(
            DynamicInvariant(
                template="BoundedWork",
                expr=f"{name}.length <= {WORK_BOUND}",
                scope="contract",
                support=len(calls),
                note="processed as a whole by one call",
            )
        )
    return out


def tally(found: Sequence[DynamicInvariant]) -> Dict[str, int]:
    counts: Dict[str, int] = {
        "MonotonicCounter": 0,
        "AllowanceNonNegativity": 0,
        "DistinctAddressPrecondition": 0,
        "SumMappingBound": 0,
        "ReentrancyGuardedState": 0,
        "ValidSenderConstraint": 0,
        "FixedState": 0,
        "BoundedWork": 0,
    }
    for item in found:
        counts[item.template] = counts.get(item.template, 0) + 1
    return counts
