from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .bridge import HARNESS_PRAGMA, LegacyTarget, call_statement, caller_value, deployment, helper_functions
from .bridge import prank as bridge_prank
from .fuzz_plan import FuzzPlan, plan_for_model

ACTORS = ["actorA", "actorB", "actorC"]
DEFAULT_ROUNDS = 12
MAX_DEPENDENT_PAIRS = 6
DEPENDENT_DEPOSIT = "10 ether"
ALIAS = "M"

ELEMENTARY = re.compile(r"^(u?int\d*|address|bool|bytes\d*|string)$")
NUMERIC_LITERAL = re.compile(r"^\d+$")


def clean_type(type_string: str) -> str:
    text = (type_string or "").strip()
    text = re.sub(r"\s+(memory|calldata|storage)(\s+(ref|pointer))?$", "", text)
    text = re.sub(r"\s+(memory|calldata|storage)\b", "", text)
    return text.strip()


def _qualified(name: str) -> str:
    return f"{ALIAS}.{name}"


def _scalar(
    sol_type: str, seed: str, slot: int, bounds: Dict[str, Tuple[str, str]], pname: str, legacy: bool = False
) -> Optional[str]:
    t = clean_type(sol_type)
    draw = f"_draw({seed}, {slot})"
    if legacy and re.fullmatch(r"enum ([\w.]+)", t):
        return "uint8(0)"
    if legacy and re.fullmatch(r"contract ([\w.]+)", t):
        return f"_someone({draw})"
    if t == "address payable":
        return f"payable(_someone({draw}))"
    if t == "address":
        return f"_someone({draw})"
    if t == "bool":
        return f"({draw} % 2 == 0)"
    if re.fullmatch(r"uint(\d*)", t):
        bound = bounds.get(pname)
        if bound:
            return f"{t}(bound({draw}, {bound[0]}, {bound[1]}))"
        bits = int(t[4:] or 256)
        if bits >= 256:
            return f"_amount({draw})"
        return f"{t}(_amount({draw}) % (uint256(1) << {bits}))"
    if re.fullmatch(r"int(\d*)", t):
        return f"{t}(int256({draw} % 2001) - 1000)"
    if t == "bytes32":
        return f"keccak256(abi.encode({draw}))"
    if re.fullmatch(r"bytes([1-9]|[12]\d|3[01])", t):
        return f"{t}(keccak256(abi.encode({draw})))"
    if t == "bytes":
        return f"abi.encodePacked({draw})"
    if t == "string":
        return '"invsol"'
    match = re.fullmatch(r"enum ([\w.]+)", t)
    if match:
        return f"{_qualified(match.group(1))}(0)"
    match = re.fullmatch(r"contract ([\w.]+)", t)
    if match:
        return f"{_qualified(match.group(1))}(payable(_someone({draw})))"
    return None


def _array_param(
    sol_type: str, seed: str, slot: int, var: str
) -> Optional[Tuple[List[str], str]]:
    t = clean_type(sol_type)
    match = re.fullmatch(r"(.+?)\[(\d*)\]", t)
    if not match:
        return None
    element, size = match.group(1).strip(), match.group(2)
    if "[" in element or not (ELEMENTARY.match(element) or element == "address payable"):
        return None
    probe = _scalar(element, "_s", 0, {}, "")
    if probe is None:
        return None
    lines: List[str] = []
    if size:
        lines.append(f"{element}[{size}] memory {var};")
        count = size
    else:
        lines.append(f"{element}[] memory {var} = new {element}[](1 + _draw({seed}, {slot}) % 4);")
        count = f"{var}.length"
    lines.append(f"for (uint256 _k = 0; _k < {count}; _k++) {{")
    lines.append(f"    {var}[_k] = {_scalar(element, f'_draw({seed}, {slot} + 100 + _k)', 0, {}, '')};")
    lines.append("}")
    return lines, var


def _literal_bounds(plan: Optional[FuzzPlan]) -> Dict[str, Tuple[str, str]]:
    found: Dict[str, Tuple[str, str]] = {}
    for b in (plan.bounds if plan else []):
        if b.reason == "default":
            continue
        if b.sol_type.startswith("uint") and NUMERIC_LITERAL.match(str(b.low)) and NUMERIC_LITERAL.match(str(b.high)):
            if int(b.low) <= int(b.high):
                found[b.name] = (str(b.low), str(b.high))
    return found


IRREVERSIBLE = {"renounceOwnership", "renounceRole"}


def _mutating(fn: Dict[str, Any], state_names: Set[str]) -> bool:
    if fn.get("synthetic") or fn.get("overridden"):
        return False
    if (fn.get("visibility") or "") not in {"public", "external"}:
        return False
    if (fn.get("mutability") or "") in {"view", "pure"}:
        return False
    if fn.get("name") in {"constructor", "receive", "fallback", ""} or fn.get("name") in state_names:
        return False
    # Giving up ownership early would make every guarded function revert for
    # the rest of the run, so the sequence would stop exploring them.
    if fn.get("name") in IRREVERSIBLE:
        return False
    return True


def _state_names(contract: Dict[str, Any]) -> Set[str]:
    state = contract.get("state") or {}
    names = {v.get("name") for v in (state.get("variables") or []) if v.get("name")}
    names |= {m.get("name") for m in (state.get("mappings") or []) if m.get("name")}
    return names


def _call_helper(
    index: int, fn: Dict[str, Any], plan: Optional[FuzzPlan], legacy: bool = False
) -> Optional[List[str]]:
    name = fn.get("name") or ""
    bounds = _literal_bounds(plan)
    body: List[str] = []
    args: List[str] = []
    for slot, param in enumerate(fn.get("params") or []):
        sol_type = param.get("type") or ""
        if "[" in clean_type(sol_type):
            built = _array_param(sol_type, "seed", slot, f"_arr{slot}")
            if built is None:
                return None
            lines, var = built
            body.extend(lines)
            args.append(var)
            continue
        expr = _scalar(sol_type, "seed", slot, bounds, param.get("name") or "", legacy)
        if expr is None:
            return None
        args.append(expr)

    if (fn.get("mutability") or "") != "payable":
        value = ""
    elif legacy:
        value = "_value(_draw(seed, 99))"
    else:
        value = "_draw(seed, 99) % 1 ether"
    call = call_statement(fn, args, value, legacy)
    if call is None:
        return None
    caller = plan.caller_expr if plan and plan.caller_expr else None
    prank = bridge_prank(caller_value(caller, legacy) if caller else "_actor(_draw(seed, 98))", legacy)

    lines = [f"    function _call{index}(uint256 seed) internal {{"]
    if caller:
        # Privileged calls are made in about one round in four. Run as often
        # as user calls, an owner action such as listing bots or lowering a
        # limit soon leaves every user call reverting.
        lines.append("        if (seed % 4 != 0) return;")
    lines.extend(f"        {line}" for line in body)
    lines.append(f"        {prank}")
    lines.append(f"        {call}")
    lines.append("    }")
    return lines


def _sender_entries(fn: Dict[str, Any]) -> Set[str]:
    """State the function reads or writes at msg.sender, such as balances[msg.sender]."""
    found = set()
    for access in list(fn.get("storage_reads") or []) + list(fn.get("storage_writes") or []):
        if access.get("key") == "msg.sender" and access.get("var"):
            found.add(access["var"])
    return found


def dependent_pairs(
    functions: List[Dict[str, Any]], state_names: Set[str], plans: Dict[str, FuzzPlan]
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """
    Pairs of functions that pass state to each other through the caller's entry.

    The first takes ether and touches an entry keyed by msg.sender, such as a
    deposit into balances[msg.sender]; the second touches the same entry, such
    as a withdrawal from it. Functions limited to a privileged caller are left
    out, since their caller is fixed.
    """
    pairs = []
    for first in functions:
        if (first.get("mutability") or "") != "payable" or not _mutating(first, state_names):
            continue
        shared = _sender_entries(first)
        if not shared or (plans.get(first.get("name") or "") or FuzzPlan(function="")).caller_expr:
            continue
        for second in functions:
            if second is first or not _mutating(second, state_names):
                continue
            if (plans.get(second.get("name") or "") or FuzzPlan(function="")).caller_expr:
                continue
            if shared & _sender_entries(second):
                pairs.append((first, second))
    return pairs[:MAX_DEPENDENT_PAIRS]


def _fixed_args(fn: Dict[str, Any], who: str, number: str, legacy: bool) -> Optional[List[str]]:
    args: List[str] = []
    for slot, param in enumerate(fn.get("params") or []):
        t = clean_type(param.get("type") or "")
        if re.fullmatch(r"uint(\d*)", t):
            args.append(f"{t}({number})")
        elif t in ("address", "address payable"):
            args.append(who if t == "address" else f"payable({who})")
        else:
            expr = _scalar(param.get("type") or "", "seed", slot, {}, param.get("name") or "", legacy)
            if expr is None or "[" in t:
                return None
            args.append(expr)
    return args


def _pair_helper(
    index: int, first: Dict[str, Any], second: Dict[str, Any], legacy: bool
) -> Optional[List[str]]:
    """
    One caller deposits through the first function, then uses the second twice.

    Each number argument of the deposit is 0, so a lock time or a fee does not
    stand in the way, and each of the follow-up is 1, a sum any non-empty
    entry covers. Time and the block number move on before each follow-up
    call, which opens one-call-per-block rules and time locks.
    """
    deposit = _fixed_args(first, "who", "0", legacy)
    follow = _fixed_args(second, "who", "1", legacy)
    if deposit is None or follow is None:
        return None
    put = call_statement(first, deposit, DEPENDENT_DEPOSIT, legacy)
    use = call_statement(second, follow, "", legacy)
    if put is None or use is None:
        return None
    lines = [
        f"    function _call{index}(uint256 seed) internal {{",
        "        address who = _actor(seed % 3);",
        f"        {bridge_prank('who', legacy)}",
        f"        {put}",
    ]
    for _ in range(2):
        lines += [
            "        vm.warp(block.timestamp + 1 weeks);",
            "        vm.roll(block.number + 1);",
            f"        {bridge_prank('who', legacy)}",
            f"        {use}",
        ]
    lines.append("    }")
    return lines


def _plain_transfer_helper(index: int, payable: bool, legacy: bool) -> List[str]:
    """
    A call with empty calldata, which runs the receive or fallback function.

    Many older contracts take deposits or run their game in the fallback
    function, which no named call reaches.
    """
    target = "uut" if legacy else "address(uut)"
    value = "_value(_draw(seed, 99))" if payable else "0"
    return [
        f"    function _call{index}(uint256 seed) internal {{",
        f"        {bridge_prank('_actor(_draw(seed, 98))', legacy)}",
        f'        (bool done, ) = {target}.call{{value: {value}}}("");',
        "        if (!done) return;",
        "    }",
    ]


def generate_sequence_harness(
    model: Dict[str, Any],
    *,
    contract_name: str,
    import_path: str,
    pragma: str,
    deploy_args: Optional[str] = None,
    constructor_args: Optional[str] = "",
    rounds: int = DEFAULT_ROUNDS,
    skip: Optional[Set[int]] = None,
    checked: bool = True,
    legacy: Optional[LegacyTarget] = None,
) -> Tuple[str, Dict[int, str]]:
    """
    Emit a test that calls every state-changing function in many rounds.

    Forge prints the logs of only one run of a fuzz test, so a fuzz test gives
    the trace of a single call. This harness instead calls each function once
    per round inside one test, with arguments drawn from a fixed hash of the
    round and function index, so a single trace holds a long sequence of calls
    on one evolving contract state. Functions whose parameters cannot be built
    (structs, nested arrays) are left out, and any helper listed in `skip` is
    omitted, which is how compile errors are pruned.

    A legacy target, a contract whose compiler is older than forge-std
    allows, is deployed from its artifact and called through ABI-encoded
    calls, so the harness stays a 0.8 file. Such a harness also calls the
    fallback function, sends the fixed deposits older contracts ask for, and
    lets a week pass and a block be mined between rounds, so time locks and
    one-call-per-block rules open up. It also has a test in which one caller
    makes a deposit and then uses it, for each pair of functions that share
    an entry keyed by msg.sender; random rounds seldom line such a pair up.
    """
    contract = model.get("contract") or model
    functions = list(contract.get("functions") or [])
    state_names = _state_names(contract)
    plans = {p.function: p for p in plan_for_model(model)}
    skip = skip or set()

    helpers: List[List[str]] = []
    mapping: Dict[int, str] = {}
    index = 0
    for fn in functions:
        if not _mutating(fn, state_names):
            continue
        index += 1
        if index in skip:
            continue
        helper = _call_helper(index, fn, plans.get(fn.get("name") or ""), legacy is not None)
        if helper is None:
            continue
        mapping[index] = fn.get("name") or ""
        helpers.append(helper)

    plain = [fn for fn in functions if fn.get("name") in ("receive", "fallback") and not fn.get("synthetic")]
    if plain and legacy is not None:
        index += 1
        if index not in skip:
            payable = any((fn.get("mutability") or "") == "payable" for fn in plain)
            mapping[index] = "fallback"
            helpers.append(_plain_transfer_helper(index, payable, legacy is not None))

    pair_indices: List[int] = []
    if legacy is not None:
        for first, second in dependent_pairs(functions, state_names, plans):
            index += 1
            if index in skip:
                continue
            helper = _pair_helper(index, first, second, True)
            if helper is not None:
                pair_indices.append(index)
                helpers.append(helper)

    declarations: List[str] = []
    deploy_lines: List[str] = []
    if legacy is not None:
        declarations, deploy_lines = deployment(legacy, deploy_args, functions)
        L: List[str] = ["// SPDX-License-Identifier: UNLICENSED", f"pragma solidity {HARNESS_PRAGMA};"]
        L += [
            "",
            'import "forge-std/Test.sol";',
            "",
            f"contract {contract_name}_Sequence is Test {{",
            "    address internal uut;",
        ]
        L += declarations
    else:
        L = ["// SPDX-License-Identifier: UNLICENSED", f"pragma solidity {pragma};"]
        if not checked:
            L.append("pragma experimental ABIEncoderV2;")
        L += [
            "",
            'import "forge-std/Test.sol";',
            f'import "{import_path}" as {ALIAS};',
            "",
            f"contract {contract_name}_Sequence is Test {{",
            f"    {_qualified(contract_name)} internal uut;",
        ]
    for i, actor in enumerate(ACTORS):
        L.append(f"    address internal {actor} = address(uint160(0xA110 + {i}));")
    L += [
        "",
        "    function setUp() public {",
        "        vm.deal(address(this), 1000 ether);",
    ]
    for actor in ACTORS:
        L.append(f"        vm.deal({actor}, 100 ether);")
    if legacy is not None:
        L.extend(f"        {line}" for line in deploy_lines)
    elif deploy_args or constructor_args is None:
        L += [
            f'        bytes memory code = abi.encodePacked(type({_qualified(contract_name)}).creationCode, hex"{deploy_args or ""}");',
            "        address made;",
            "        assembly {",
            "            made := create(0, add(code, 0x20), mload(code))",
            "        }",
            '        require(made != address(0), "deployment reverted");',
            f"        uut = {_qualified(contract_name)}(payable(made));",
        ]
    else:
        L.append(f"        uut = new {_qualified(contract_name)}({constructor_args});")
    L += [
        "    }",
        "",
        "    function onERC721Received(address, address, uint256, bytes calldata) external pure returns (bytes4) {",
        "        return 0x150b7a02;",
        "    }",
        "",
        "    function onERC1155Received(address, address, uint256, uint256, bytes calldata) external pure returns (bytes4) {",
        "        return 0xf23a6e61;",
        "    }",
        "",
        "    function onERC1155BatchReceived(address, address, uint256[] calldata, uint256[] calldata, bytes calldata)",
        "        external",
        "        pure",
        "        returns (bytes4)",
        "    {",
        "        return 0xbc197c81;",
        "    }",
        "",
        "    receive() external payable {}",
        "",
        "    function _draw(uint256 seed, uint256 slot) internal pure returns (uint256) {",
        "        return uint256(keccak256(abi.encode(seed, slot)));",
        "    }",
        "",
        "    function _actor(uint256 r) internal view returns (address) {",
        "        uint256 pick = r % 4;",
        "        if (pick == 0) return actorA;",
        "        if (pick == 1) return actorB;",
        "        if (pick == 2) return actorC;",
        "        return address(this);",
        "    }",
        "",
        "    function _someone(uint256 r) internal view returns (address) {",
    ]
    for position, declaration in enumerate(declarations):
        variable = declaration.split()[-1].rstrip(";")
        L.append(f"        if (r % {2 * len(declarations) + 2} == {2 + position}) return {variable};")
    L += [
        "        if (r % 2 == 0) return _actor(r >> 1);",
        "        return address(uint160(0xB0B0 + (r >> 1) % 32));",
        "    }",
    ]
    if legacy is not None:
        # Older contracts often take a fixed deposit (1 or 10 ether) or a
        # minimum one, and play their game in the fallback function.
        L += [
            "",
            "    function _value(uint256 r) internal pure returns (uint256) {",
            "        uint256 pick = r % 6;",
            "        if (pick == 0) return 0;",
            "        if (pick == 1) return 1 ether;",
            "        if (pick == 2) return 2 ether;",
            "        if (pick == 3) return 10 ether;",
            "        if (pick == 4) return (r >> 8) % 1 ether;",
            "        return (r >> 8) % 5 ether;",
            "    }",
        ]
    L += [
        "",
        "    function _amount(uint256 r) internal pure returns (uint256) {",
        "        uint256 pick = r % 6;",
        "        if (pick == 0) return 0;",
        "        if (pick == 1) return 1;",
        "        if (pick == 2) return (r >> 8) % 100;",
        "        if (pick == 3) return (r >> 8) % 1e6;",
        "        if (pick == 4) return ((r >> 8) % 1000) * 1e18;",
        "        return r >> 8;",
        "    }",
    ]
    if legacy is not None:
        L.extend(helper_functions())
    for helper in helpers:
        L.append("")
        L.extend(helper)
    order = list(mapping)
    L += ["", "    function _dispatch(uint256 k, uint256 seed) internal {"]
    for position, index in enumerate(order):
        L.append(f"        if (k == {position}) return _call{index}(seed);")
    L += ["    }", ""]
    L += [
        "    function test_sequence() public {",
        f"        uint256 n = {len(order)};",
        f"        for (uint256 r = 0; r < {rounds}; r++) {{",
    ]
    if legacy is not None:
        L += [
            "            if (r > 0) {",
            "                vm.warp(block.timestamp + 1 weeks);",
            "                vm.roll(block.number + 1);",
            "            }",
        ]
    L += [
        "            uint256 start = uint256(keccak256(abi.encode(r))) % (n == 0 ? 1 : n);",
        "            for (uint256 j = 0; j < n; j++) {",
        "                uint256 k = (start + j) % n;",
        "                _dispatch(k, uint256(keccak256(abi.encode(r, k))));",
        "            }",
        "        }",
        "    }",
    ]
    if pair_indices:
        L += ["", "    function test_dependent_calls() public {"]
        L += [f'        _call{i}(uint256(keccak256(abi.encode("pair", uint256({i})))));' for i in pair_indices]
        L.append("    }")
    L += ["}", ""]
    return "\n".join(L), mapping


def helpers_at_lines(source: str, lines: List[int]) -> Set[int]:
    """
    Map compiler error lines in a generated harness back to call helpers.
    """
    starts: List[Tuple[int, int]] = []
    for number, text in enumerate(source.splitlines(), start=1):
        match = re.match(r"\s*function _call(\d+)\(", text)
        if match:
            starts.append((number, int(match.group(1))))
    found: Set[int] = set()
    for line in lines:
        owner = None
        for start, index in starts:
            if start <= line:
                owner = index
        if owner is not None:
            found.add(owner)
    return found
