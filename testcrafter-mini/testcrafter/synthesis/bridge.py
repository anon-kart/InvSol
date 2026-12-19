from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

HARNESS_PRAGMA = ">=0.8.13 <0.9.0"

ARRAY_SUFFIX = re.compile(r"((?:\[\d*\])+)$")
PERSON_WORDS = (
    "owner", "admin", "wallet", "beneficiary", "player", "recipient", "receiver",
    "user", "sender", "creator", "manager", "operator", "investor", "partner",
)


@dataclass
class Helper:
    """A contract from the same file that the target may need at deployment."""

    name: str
    artifact: str
    params: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class LegacyTarget:
    """
    A contract the harness cannot import because its compiler is too old.

    forge-std's Test needs Solidity 0.8.13, so a harness for a 0.4 contract
    stays a 0.8 file. It deploys the contract from its compiled artifact and
    calls it with ABI-encoded data, which needs no Solidity declaration of
    the contract at all.
    """

    artifact: str
    constructor: Dict[str, Any] = field(default_factory=dict)
    helpers: List[Helper] = field(default_factory=list)


def clean(sol_type: str) -> str:
    text = (sol_type or "").strip()
    text = re.sub(r"\s+(memory|calldata|storage)(\s+(ref|pointer))?\b", "", text)
    return text.strip()


def canonical_type(sol_type: str) -> Optional[str]:
    """
    The ABI type of a Solidity type, or None when calls cannot be encoded.

    Contracts travel as addresses and enums as uint8. Structs need the
    tuple encoding of ABI coder v2 and mappings cannot be passed at all.
    """
    t = clean(sol_type)
    suffix = ""
    match = ARRAY_SUFFIX.search(t)
    if match:
        suffix = match.group(1)
        t = t[: match.start()].strip()
    if t.startswith("struct ") or t.startswith("mapping") or t.startswith("function"):
        return None
    if t in ("address payable",) or t.startswith("contract ") or t.startswith("interface "):
        base = "address"
    elif t.startswith("enum "):
        base = "uint8"
    elif t == "uint":
        base = "uint256"
    elif t == "int":
        base = "int256"
    elif t == "byte":
        base = "bytes1"
    elif re.fullmatch(r"(u?int\d*|address|bool|bytes\d*|string)", t):
        base = t
    else:
        return None
    return base + suffix


def signature(fn: Dict[str, Any]) -> Optional[str]:
    """The canonical signature a call to this function is encoded with."""
    types: List[str] = []
    for param in fn.get("params") or []:
        found = canonical_type(param.get("type") or "")
        if found is None:
            return None
        types.append(found)
    return f"{fn.get('name')}({','.join(types)})"


def encoded_call(fn: Dict[str, Any], args: List[str]) -> Optional[str]:
    sig = signature(fn)
    if sig is None:
        return None
    if args:
        return f'abi.encodeWithSignature("{sig}", {", ".join(args)})'
    return f'abi.encodeWithSignature("{sig}")'


def caller_value(caller_expr: str, legacy: bool) -> str:
    """The account a role getter names, read through the ABI when legacy."""
    if caller_expr.startswith("address("):
        return caller_expr
    if not legacy:
        return f"uut.{caller_expr}"
    return f'_addressAt("{caller_expr}")'


def call_statement(fn: Dict[str, Any], args: List[str], value: str, legacy: bool) -> Optional[str]:
    """A call that records a trace and never reverts the test."""
    name = fn.get("name") or ""
    if not legacy:
        options = f"{{value: {value}}}" if value else ""
        return f"try uut.{name}{options}({', '.join(args)}) {{}} catch {{}}"
    data = encoded_call(fn, args)
    if data is None:
        return None
    return f"_send({value or '0'}, {data});"


def prank(who: str, legacy: bool, start: bool = False) -> str:
    """
    Impersonate an account for the next call, or until stopPrank when start.

    A legacy harness sets tx.origin to the same account, as for a transaction
    an external account sends itself; older contracts often check
    msg.sender == tx.origin to keep contracts out.
    """
    if legacy:
        return f"{'_startAs' if start else '_as'}({who});"
    return f"vm.{'startPrank' if start else 'prank'}({who});"


def helper_functions() -> List[str]:
    """Functions a legacy harness uses to deploy and reach contracts by address."""
    return [
        "",
        "    function _deploy(string memory artifact, bytes memory args, uint256 amount) internal returns (address made) {",
        "        bytes memory code = abi.encodePacked(vm.getCode(artifact), args);",
        "        assembly {",
        "            made := create(amount, add(code, 0x20), mload(code))",
        "        }",
        "    }",
        "",
        "    function _send(uint256 amount, bytes memory data) internal {",
        "        (bool done, ) = uut.call{value: amount}(data);",
        "        if (!done) return;",
        "    }",
        "",
        "    function _as(address who) internal {",
        "        vm.prank(who, who);",
        "    }",
        "",
        "    function _startAs(address who) internal {",
        "        vm.startPrank(who, who);",
        "    }",
        "",
        "    function _addressAt(string memory getter) internal view returns (address who) {",
        "        (bool done, bytes memory out) = uut.staticcall(abi.encodeWithSignature(getter));",
        "        if (done && out.length >= 32) who = abi.decode(out, (address));",
        "    }",
    ]


def helper_for(sol_type: str, name: str, helpers: Dict[str, str]) -> Optional[str]:
    """
    The deployed helper an address parameter most likely expects.

    A parameter typed as a contract from the file, or named after one (log or
    _log for Log), gets that contract. Otherwise, when the file has exactly
    one helper, an address parameter whose name does not describe a person
    gets it, since a lone helper is what such a contract is wired to.
    """
    wanted = clean(sol_type)
    named = wanted.split(" ", 1)[1].lower() if wanted.startswith("contract ") else ""
    key = name.lower().strip("_")
    for candidate in (named, key):
        if candidate and candidate in helpers:
            return helpers[candidate]
    if named:
        return None
    if len(helpers) == 1 and key and not any(word in key for word in PERSON_WORDS):
        return next(iter(helpers.values()))
    return None


def _literal(sol_type: str, index: int, helpers: Dict[str, str], name: str) -> Optional[str]:
    t = canonical_type(sol_type)
    if t is None:
        return None
    if t.endswith("]"):
        element = t[: t.rindex("[")]
        if t.endswith("[]"):
            return f"new {element}[](0)"
        return None
    if t == "address":
        return helper_for(sol_type, name, helpers) or "address(this)"
    if t.startswith("uint") or t.startswith("int"):
        return f"{t}({10 * (index + 1)})"
    if t == "bool":
        return "true"
    if t == "string":
        return '"invsol"'
    if t.startswith("bytes") and t != "bytes":
        return f"{t}(0)"
    if t == "bytes":
        return 'hex""'
    return None


def deployment(
    target: LegacyTarget,
    deploy_args: Optional[str] = None,
    functions: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[str], List[str]]:
    """
    State declarations and setUp lines that deploy the target and its helpers.

    Every helper contract the target refers to is deployed first and kept in a
    state variable, so address arguments can also be drawn from them. A
    constructor or a one-argument setter whose parameter matches a helper
    (see helper_for) is given the deployed instance, which wires up contracts
    that call a companion, such as a logging contract, on every deposit.
    Helpers are created without reverting, so one that cannot be deployed
    leaves its address zero rather than failing the test. A payable
    constructor is funded with 1 ether, which is what contracts that demand
    a deposit at deployment usually ask for.
    """
    declarations: List[str] = []
    lines: List[str] = []
    addresses: Dict[str, str] = {}
    for position, helper in enumerate(target.helpers):
        args = [_literal(p.get("type") or "", i, {}, p.get("name") or "") for i, p in enumerate(helper.params)]
        if any(a is None for a in args):
            continue
        variable = f"helper{position}"
        declarations.append(f"    address internal {variable};")
        lines.append(f'{variable} = _deploy("{helper.artifact}", abi.encode({", ".join(args)}), 0);')
        addresses[helper.name.lower()] = variable
    if deploy_args:
        encoded = f'hex"{deploy_args}"'
    else:
        params = target.constructor.get("params") or []
        args = [_literal(p.get("type") or "", i, addresses, p.get("name") or "") for i, p in enumerate(params)]
        encoded = f"abi.encode({', '.join(args)})" if args and all(a is not None for a in args) else 'bytes("")'
    value = "1 ether" if (target.constructor.get("mutability") or "") == "payable" else "0"
    lines.append(f'uut = _deploy("{target.artifact}", {encoded}, {value});')
    lines.append('require(uut != address(0), "deployment reverted");')
    for fn in functions or []:
        params = fn.get("params") or []
        if len(params) != 1 or fn.get("synthetic") or (fn.get("visibility") or "") not in ("public", "external"):
            continue
        if fn.get("name") in ("constructor", "fallback", "receive"):
            continue
        if (fn.get("mutability") or "") in ("view", "pure", "constant"):
            continue
        if canonical_type(params[0].get("type") or "") != "address":
            continue
        wired = helper_for(params[0].get("type") or "", params[0].get("name") or "", addresses)
        if wired is not None:
            lines.append(f'_send(0, abi.encodeWithSignature("{signature(fn)}", {wired}));')
    return declarations, lines


def helpers_from_ast(units: List[Dict[str, Any]], target: str, file_name: str) -> List[Helper]:
    """
    Contracts from the target's file that it refers to by type or by name.

    A contract counts when the target, or a contract it inherits, uses it as
    a type, or when a variable or parameter of the target is named after it.
    Abstract contracts, interfaces, libraries and the target's own bases are
    left out.
    """
    contracts: Dict[str, Dict[str, Any]] = {}
    by_id: Dict[int, Dict[str, Any]] = {}
    for unit in units:
        for node in unit.get("nodes") or []:
            if isinstance(node, dict) and node.get("nodeType") == "ContractDefinition":
                contracts[str(node.get("name"))] = node
                by_id[node.get("id")] = node
    main = contracts.get(target)
    if main is None:
        return []
    lineage = [by_id[i] for i in main.get("linearizedBaseContracts") or [] if i in by_id] or [main]
    bases = {str(c.get("name")) for c in lineage}
    used: set = set()
    names: set = set()
    stack: List[Any] = list(lineage)
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            text = str((item.get("typeDescriptions") or {}).get("typeString") or "")
            for match in re.finditer(r"\bcontract (\w+)", text):
                used.add(match.group(1))
            if item.get("nodeType") == "VariableDeclaration" and item.get("name"):
                names.add(str(item["name"]).lower().strip("_"))
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            stack.extend(item)
    out: List[Helper] = []
    for name, node in contracts.items():
        if name in bases or node.get("contractKind") != "contract" or node.get("fullyImplemented") is False:
            continue
        if node.get("abstract"):
            continue
        if name not in used and name.lower() not in names:
            continue
        params: List[Dict[str, Any]] = []
        for member in node.get("nodes") or []:
            if member.get("nodeType") != "FunctionDefinition":
                continue
            if member.get("kind") == "constructor" or member.get("isConstructor"):
                params = [
                    {"name": p.get("name") or "", "type": str((p.get("typeDescriptions") or {}).get("typeString") or "")}
                    for p in (member.get("parameters") or {}).get("parameters") or []
                ]
        out.append(Helper(name=name, artifact=f"{file_name}:{name}", params=params))
    return out
