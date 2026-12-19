from __future__ import annotations

import json
import shutil
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


def _json_objects(text: str) -> List[Any]:
    decoder = json.JSONDecoder()
    found: List[Any] = []
    position = 0
    while True:
        start = text.find("{", position)
        if start == -1:
            return found
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            position = start + 1
            continue
        found.append(obj)
        position = end


def units_from(data: Any) -> List[Dict[str, Any]]:
    """
    Every SourceUnit in solc output.

    Accepts the text printed by --ast-compact-json, which holds one JSON object
    per source file, standard JSON output, or an already decoded unit.
    """
    if isinstance(data, str):
        units: List[Dict[str, Any]] = []
        for obj in _json_objects(data):
            units.extend(units_from(obj))
        return units
    if isinstance(data, list):
        units = []
        for item in data:
            units.extend(units_from(item))
        return units
    if not isinstance(data, dict):
        return []
    if data.get("nodeType") == "SourceUnit":
        return [data]
    if isinstance(data.get("sources"), dict):
        units = []
        for source in data["sources"].values():
            if isinstance(source, dict):
                units.extend(units_from(source.get("ast", source)))
        return units
    if "ast" in data:
        return units_from(data["ast"])
    return []


def upgrade_function(fn: Dict[str, Any]) -> None:
    """
    Give a function from a pre-0.5 AST the fields later compilers emit.

    Before 0.5 a constructor could be a function named after its contract,
    marked only by isConstructor, and the fallback function had an empty name.
    Neither node has a kind, and compilers before 0.4.16 also lack
    stateMutability. Both are filled in so the rest of the auditor can treat
    every version alike. Such a function is marked _legacy, since those
    compilers did not stop a view function from writing state.
    """
    if "kind" not in fn:
        fn["_legacy"] = True
        if fn.get("isConstructor"):
            fn["kind"] = "constructor"
            fn["name"] = ""
        elif not fn.get("name"):
            fn["kind"] = "fallback"
        else:
            fn["kind"] = "function"
    if "stateMutability" not in fn:
        if fn.get("payable"):
            fn["stateMutability"] = "payable"
        elif fn.get("constant"):
            fn["stateMutability"] = "view"
        else:
            fn["stateMutability"] = "nonpayable"


def load_units(path: str) -> List[Dict[str, Any]]:
    return units_from(Path(path).read_text(encoding="utf-8"))


def _solc_for(path: str) -> str:
    try:
        from invsol_ast.utils.solc_select import select_solc_for
    except ImportError:
        select_solc_for = None
    if select_solc_for is not None:
        solc, _ = select_solc_for(path)
        if solc:
            return solc
    found = shutil.which("solc")
    if not found:
        raise FileNotFoundError("solc was not found on PATH")
    return found


def compile_units(path: str, solc: Optional[str] = None) -> List[Dict[str, Any]]:
    binary = solc or _solc_for(path)
    evm = os.environ.get("INVSOL_EVM_VERSION")
    proc = subprocess.run(
        [binary, "--ast-compact-json", str(path)] + (["--evm-version", evm] if evm else []),
        capture_output=True,
        text=True,
    )
    units = units_from(proc.stdout)
    if not units:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"solc produced no AST for {path}: {detail[:2000]}")
    return units


def walk(node: Any) -> Iterator[Dict[str, Any]]:
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "nodeType" in item:
                yield item
            for value in item.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(reversed(item))


def signature(fn: Dict[str, Any]) -> Tuple[str, Tuple[str, ...]]:
    params = (fn.get("parameters") or {}).get("parameters") or []
    types = tuple(
        str((p.get("typeDescriptions") or {}).get("typeString") or "")
        .replace(" storage pointer", "")
        .replace(" storage ref", "")
        .replace(" memory", "")
        .replace(" calldata", "")
        for p in params
    )
    return str(fn.get("name") or ""), types


class Program:
    """Index over the AST of every source unit solc returned."""

    def __init__(self, units: List[Dict[str, Any]]) -> None:
        self.units = list(units)
        self.nodes: Dict[int, Dict[str, Any]] = {}
        self.parents: Dict[int, int] = {}
        self.contracts: Dict[str, Dict[str, Any]] = {}
        for unit in self.units:
            self._index(unit)
        for node in self.nodes.values():
            if node.get("nodeType") == "FunctionDefinition":
                upgrade_function(node)
            if node.get("nodeType") == "ContractDefinition":
                self.contracts[str(node.get("name"))] = node
        self._descendants: Dict[int, frozenset] = {}

    def _index(self, root: Dict[str, Any]) -> None:
        stack: List[Tuple[Any, Optional[int]]] = [(root, None)]
        while stack:
            item, parent = stack.pop()
            if isinstance(item, dict):
                node_id = item.get("id") if "nodeType" in item else None
                if isinstance(node_id, int):
                    self.nodes[node_id] = item
                    if parent is not None:
                        self.parents[node_id] = parent
                    parent = node_id
                for value in item.values():
                    if isinstance(value, (dict, list)):
                        stack.append((value, parent))
            elif isinstance(item, list):
                for value in item:
                    stack.append((value, parent))

    def node(self, node_id: Any) -> Optional[Dict[str, Any]]:
        if isinstance(node_id, int):
            return self.nodes.get(node_id)
        return None

    def contract(self, name: str) -> Dict[str, Any]:
        if name not in self.contracts:
            raise KeyError(f"contract {name!r} is not in the AST")
        return self.contracts[name]

    def owner(self, node_id: int) -> Optional[Dict[str, Any]]:
        current = self.parents.get(node_id)
        while current is not None:
            node = self.nodes.get(current)
            if node and node.get("nodeType") == "ContractDefinition":
                return node
            current = self.parents.get(current)
        return None

    def descendants(self, node: Dict[str, Any]) -> frozenset:
        key = node.get("id")
        if isinstance(key, int) and key in self._descendants:
            return self._descendants[key]
        ids = frozenset(n["id"] for n in walk(node) if isinstance(n.get("id"), int))
        if isinstance(key, int):
            self._descendants[key] = ids
        return ids

    def bases(self, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        ids = contract.get("linearizedBaseContracts") or [contract.get("id")]
        return [self.nodes[i] for i in ids if i in self.nodes]

    def state_variables(self, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for base in reversed(self.bases(contract)):
            for member in base.get("nodes") or []:
                if member.get("nodeType") == "VariableDeclaration" and member.get("stateVariable"):
                    out.append(member)
        return out

    def functions(self, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Callable functions after overriding, most derived definition first."""
        seen = set()
        out: List[Dict[str, Any]] = []
        for base in self.bases(contract):
            for member in base.get("nodes") or []:
                if member.get("nodeType") != "FunctionDefinition":
                    continue
                kind = member.get("kind") or "function"
                if kind == "constructor":
                    continue
                key = (kind, signature(member))
                if key in seen:
                    continue
                seen.add(key)
                out.append(member)
        return out

    def constructor(self, contract: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for member in contract.get("nodes") or []:
            if member.get("nodeType") == "FunctionDefinition" and member.get("kind") == "constructor":
                return member
        return None

    def resolve_function(
        self, contract: Dict[str, Any], decl: Dict[str, Any], after: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        The definition a call to decl runs in contract.

        Internal calls to virtual functions dispatch on the most derived
        override. With after set, the search starts below that base, which is
        how super calls resolve.
        """
        owner = self.owner(decl["id"])
        if owner is not None and owner.get("contractKind") == "library":
            return decl
        wanted = signature(decl)
        chain = self.bases(contract)
        if after is not None:
            ids = [b.get("id") for b in chain]
            if after in ids:
                chain = chain[ids.index(after) + 1:]
        for base in chain:
            for member in base.get("nodes") or []:
                if (
                    member.get("nodeType") == "FunctionDefinition"
                    and signature(member) == wanted
                    and member.get("body") is not None
                ):
                    return member
        return decl

    def called(self, contract: Dict[str, Any], callee: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        The function definition a call runs in contract, if it has a body.

        A call by name dispatches on the most derived override, so a call
        to a virtual function declared without a body still finds the code
        that runs.
        """
        decl = self.node(callee.get("referencedDeclaration"))
        if decl is None or decl.get("nodeType") != "FunctionDefinition":
            return None
        if callee.get("nodeType") == "Identifier":
            decl = self.resolve_function(contract, decl)
        return decl if decl.get("body") is not None else None

    def resolve_modifier(self, contract: Dict[str, Any], decl: Dict[str, Any]) -> Dict[str, Any]:
        name = decl.get("name")
        for base in self.bases(contract):
            for member in base.get("nodes") or []:
                if (
                    member.get("nodeType") == "ModifierDefinition"
                    and member.get("name") == name
                    and member.get("body") is not None
                ):
                    return member
        return decl
