from typing import Any, Dict, List, Optional

# AST stage
from .ast import (
    parser,
    normalizer,
    extractor_functions,
    extractor_loops,
    extractor_require,
    extractor_state,
    access_control,
    extractor_effects,   # NEW
)

# IR stage
from .ir import build_ir, json_exporter

# Validators
from .validators import schema_validator, consistency_checks

# Utils
from .utils import logging as log
from .utils import solc_wrapper
from .utils.errors import ValidationError

from .config import IR_VERSION


def _get_ast(path: str, solc_path: Optional[str]) -> Dict[str, Any]:
    """
    Prefer the shared solc wrapper when an explicit solc_path is given;
    otherwise fall back to parser.parse_solidity_to_ast (dev-friendly).
    """
    if solc_path:
        ast = solc_wrapper.get_ast_best_effort(path, solc_path=solc_path)
        return {"source": path, "ast": ast}
    return parser.parse_solidity_to_ast(path)


def _restrict_to_main(norm: Dict[str, Any], main_contract: str) -> List[str]:
    """
    Keep only the main contract and the contracts it inherits from.

    A verified source file usually carries the libraries, interfaces and
    unrelated helper contracts it was compiled with. Their functions cannot be
    called on the deployed contract, and two of them may share a function name,
    so they are removed before extraction. The names are returned most derived
    first, which is the order used to settle overridden functions.
    """
    contracts = norm.get("contracts") or []
    by_id = {c.get("id"): c for c in contracts}
    main = next(
        (
            c for c in contracts
            if c.get("name") == main_contract and c.get("contractKind") == "contract"
        ),
        None,
    )
    if main is None:
        raise ValidationError(f"Contract {main_contract} was not found in {norm.get('source')}.")
    chain = [
        by_id[i]
        for i in main.get("linearizedBaseContracts") or [main.get("id")]
        if i in by_id and by_id[i].get("contractKind") == "contract"
    ]
    norm["contracts"] = chain
    norm["state_access"] = _state_access(chain, by_id)
    norm["modifier_effects"] = _modifier_effects(chain)
    norm["fixed_state"] = sorted(
        {
            node.get("name")
            for contract in chain
            for node in contract.get("nodes") or []
            if node.get("nodeType") == "VariableDeclaration"
            and node.get("name")
            and (node.get("constant") or node.get("mutability") in {"constant", "immutable"})
        }
    )
    return [c.get("name") or "" for c in chain]


def _state_access(chain: List[Dict[str, Any]], by_id: Dict[Any, Dict[str, Any]]) -> Dict[str, List[str]]:
    """
    For each contract in the chain, the state variables its own functions can name.

    A function defined in a base contract cannot refer to a variable declared
    in a contract derived from it, nor to a private variable of another base,
    so probes placed inside it must only mention the variables listed here.
    """
    access: Dict[str, List[str]] = {}
    for contract in chain:
        visible: List[str] = []
        for position, base_id in enumerate(contract.get("linearizedBaseContracts") or [contract.get("id")]):
            base = by_id.get(base_id) or {}
            for node in base.get("nodes") or []:
                if node.get("nodeType") != "VariableDeclaration" or not node.get("stateVariable", True):
                    continue
                if position > 0 and (node.get("visibility") or "") == "private":
                    continue
                if node.get("name"):
                    visible.append(node["name"])
        access[contract.get("name") or ""] = visible
    return access


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key != "__ctx":
                yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _root_name(expr: Dict[str, Any]) -> str:
    while isinstance(expr, dict):
        kind = expr.get("nodeType")
        if kind == "Identifier":
            return expr.get("name") or ""
        if kind == "IndexAccess":
            expr = expr.get("baseExpression")
        elif kind == "MemberAccess":
            expr = expr.get("expression")
        else:
            return ""
    return ""


def _modifier_effects(chain: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    State written, functions called and external calls made by each modifier.

    A modifier runs as part of every function it decorates, so a function can
    only be said to leave a variable unchanged once its modifiers are known
    not to write it either.
    """
    state = {
        node.get("name")
        for contract in chain
        for node in contract.get("nodes") or []
        if node.get("nodeType") == "VariableDeclaration" and node.get("name")
    }
    effects: Dict[str, Dict[str, Any]] = {}
    for contract in chain:
        for modifier in contract.get("nodes") or []:
            if modifier.get("nodeType") != "ModifierDefinition":
                continue
            writes, calls, external = set(), set(), False
            for node in _walk(modifier.get("body")):
                kind = node.get("nodeType")
                target = None
                if kind == "Assignment":
                    target = node.get("leftHandSide")
                elif kind == "UnaryOperation" and node.get("operator") in {"++", "--", "delete"}:
                    target = node.get("subExpression")
                elif kind == "FunctionCall":
                    callee = node.get("expression") or {}
                    if callee.get("nodeType") == "Identifier":
                        calls.add(callee.get("name") or "")
                    elif callee.get("nodeType") == "MemberAccess":
                        member = callee.get("memberName") or ""
                        base_type = ((callee.get("expression") or {}).get("typeDescriptions") or {}).get("typeString") or ""
                        if member in {"push", "pop"}:
                            target = callee.get("expression")
                        elif base_type.startswith(("contract ", "address")) and member not in {"balance", "code", "codehash"}:
                            external = True
                if target is not None:
                    root = _root_name(target)
                    if root in state:
                        writes.add(root)
            name = modifier.get("name") or ""
            previous = effects.get(name, {"writes": [], "calls": [], "external": False})
            effects[name] = {
                "writes": sorted(set(previous["writes"]) | writes),
                "calls": sorted(set(previous["calls"]) | calls),
                "external": previous["external"] or external,
            }
    return effects


def _drop_overridden(funcs: List[Dict[str, Any]], order: List[str]) -> List[Dict[str, Any]]:
    """
    Mark every definition overridden by a more derived one.

    An overriding function and the one it overrides share a name and parameter
    types. Only the most derived one can be called on the deployed contract,
    but the overridden one still runs when reached through super, so it stays
    in the IR, marked, for the analysis of what each function may write.
    """
    rank = {name: index for index, name in enumerate(order)}
    chosen: Dict[tuple, Dict[str, Any]] = {}
    for fn in funcs:
        key = (
            fn.get("name") or "",
            tuple(p.get("type") or "" for p in fn.get("params") or []),
        )
        current = chosen.get(key)
        if current is None or rank.get(fn.get("contract") or "", 1 << 30) < rank.get(
            current.get("contract") or "", 1 << 30
        ):
            chosen[key] = fn
    kept = set(id(fn) for fn in chosen.values())
    for fn in funcs:
        fn["overridden"] = id(fn) not in kept
    return funcs


def run_pipeline(
    path: str,
    out: str,
    *,
    solc_path: Optional[str] = None,
    validate: bool = True,
    strict: bool = False,
    dump_ast: Optional[str] = None,  # save normalized AST JSON if provided
    main_contract: Optional[str] = None,
) -> Dict[str, Any]:
    """parse -> normalize -> extract -> build -> (validate) -> export"""

    # 1) Parse
    with log.timed("parse"):
        ast_bundle = _get_ast(path, solc_path)

    # 2) Normalize
    with log.timed("normalize"):
        norm = normalizer.normalize_ast(ast_bundle)

    # Optional: dump normalized analyzer JSON
    if dump_ast:
        json_exporter.write_json(norm, dump_ast)
        log.info(f"Wrote normalized AST (analyzer JSON) to {dump_ast}")

    order: List[str] = []
    if main_contract:
        order = _restrict_to_main(norm, main_contract)

    contracts = norm.get("contracts") or []
    if not contracts:
        raise ValidationError(
            f"No contract was found in {path}. solc returned an AST with no "
            "ContractDefinition node, so every later stage would produce nothing. "
            "Check `solc --version` against the pragma in the file."
        )

    # Build a state index for downstream passes
    state_index = extractor_effects.build_state_index_from_norm(norm)

    # 3) Extract
    with log.timed("extract: functions"):
        funcs = extractor_functions.extract_functions(norm)
    if not funcs:
        log.warning(
            f"{len(contracts)} contract(s) parsed but no function was extracted from "
            f"{path}. Downstream postcondition inference will be empty."
        )

    with log.timed("extract: loops"):
        loops = extractor_loops.extract_loops(norm, state_index=state_index)  # pass index

    with log.timed("extract: requires"):
        reqs = extractor_require.extract_requires(norm)

    if main_contract:
        funcs = _drop_overridden(funcs, order)
        owners = {(f.get("contract") or "", f.get("name") or "") for f in funcs}
        loops = [lp for lp in loops if (lp.get("contract") or "", lp.get("function") or "") in owners]
        reqs = [r for r in reqs if (r.get("contract") or "", r.get("function") or "") in owners]

    with log.timed("extract: modifier requires"):
        # NOTE: this dict must support both plain and contract-qualified keys:
        #   { "onlyOwner": [...], "AssetTransfer.onlyOwner": [...] }
        modifier_requires = extractor_require.extract_modifier_requires(norm)
        modifier_guards = extractor_require.extract_modifier_guards(norm)

    # Attach modifier-level requires to functions (so they show up in function.requires)
    # We look up both qualified and plain keys.
    reqs_aug = list(reqs)
    for f in funcs:
        c = f.get("contract") or ""
        fname = f.get("name") or ""
        for mod in f.get("modifiers") or []:
            qkey = f"{c}.{mod}" if c else mod
            conds = modifier_requires.get(qkey) or modifier_requires.get(mod) or []
            for cond in conds:
                reqs_aug.append(
                    {"contract": c, "function": fname, "condition": cond, "node_id": None}
                )

    # De-dup requires per function
    dedup: Dict[tuple, set] = {}
    for r in reqs_aug:
        key = (r["contract"], r["function"])
        dedup.setdefault(key, set()).add(r["condition"])
    reqs_aug = [
        {"contract": c, "function": f, "condition": cond, "node_id": None}
        for (c, f), conds in dedup.items()
        for cond in sorted(conds)
    ]

    with log.timed("extract: state"):
        state = extractor_state.extract_state(norm)

    with log.timed("extract: access control"):
        acl = access_control.resolve_access_control(norm)

    with log.timed("extract: function effects"):
        fn_effects = extractor_effects.extract_function_effects(norm, state_index=state_index)

    # 4) Build IR
    with log.timed("build IR"):
        try:
            # Works whether solc_path is None or a path; wrapper uses "solc" on PATH if None
            solidity_version = solc_wrapper.get_solc_version(solc_path)
        except Exception:
            solidity_version = None


        ir = build_ir.build(
            functions=funcs,
            loops=loops,
            requires=reqs_aug,
            state=state,
            acl=acl,
            solidity_version=solidity_version,
            version=IR_VERSION,
            function_effects=fn_effects,        # effects map keyed by (contract, function)
            modifier_requires=modifier_requires, # pass through for access_dependencies merge
            contract_name=main_contract,
        )

    if main_contract and norm.get("state_access"):
        ir.setdefault("contract", {})["state_access"] = norm["state_access"]
        ir["contract"]["modifier_effects"] = norm.get("modifier_effects") or {}
        ir["contract"]["modifier_requires"] = {
            name: conds for name, conds in (modifier_requires or {}).items() if "." not in name
        }
        ir["contract"]["modifier_guards"] = modifier_guards
        ir["contract"]["fixed_by_code"] = extractor_state.fixed_by_code(norm)
        ir["contract"]["branch_conditions"] = extractor_require.extract_branch_conditions(norm)
        ir["contract"]["fixed_state"] = norm.get("fixed_state") or []
        hidden = {
            (f.get("contract") or "", f.get("name") or "", tuple(p.get("type") or "" for p in f.get("params") or []))
            for f in funcs
            if f.get("overridden")
        }
        for f in ir["contract"].get("functions") or []:
            key = (f.get("contract") or "", f.get("name") or "", tuple(p.get("type") or "" for p in f.get("params") or []))
            if key in hidden:
                f["overridden"] = True

    # 5) Validate
    if validate:
        with log.timed("validate: schema"):
            schema_errors = schema_validator.validate(ir)
        if schema_errors:
            msg = "IR schema validation issues:\n- " + "\n- ".join(schema_errors)
            if strict:
                raise ValidationError(msg)
            else:
                log.warning(msg)

        with log.timed("validate: consistency"):
            problems = consistency_checks.check(ir, strict=False)
        if problems:
            msg = "IR consistency issues:\n- " + "\n- ".join(problems)
            if strict:
                raise ValidationError(msg)
            else:
                log.warning(msg)

    # 6) Export
    with log.timed("export JSON"):
        json_exporter.write_json(ir, out)
        log.info(f"Wrote IR to {out}")

    return ir


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Parse one Solidity file and write the InvSol IR."
    )
    ap.add_argument("path")
    ap.add_argument("-o", "--out", default="ir.json")
    ap.add_argument("--solc-path", default=None)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--no-validate", action="store_true")
    parsed = ap.parse_args()

    run_pipeline(
        path=parsed.path,
        out=parsed.out,
        solc_path=parsed.solc_path,
        validate=not parsed.no_validate,
        strict=parsed.strict,
    )
