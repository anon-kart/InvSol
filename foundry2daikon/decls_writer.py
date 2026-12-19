"""
decls_writer.py

Generates Daikon .decls content from parsed TraceRuns.
"""

from collections import defaultdict
from model import TraceRun
import logging
import re

# === SETUP LOGGER ===
log = logging.getLogger(__name__)


def most_permissive_type(types: set) -> str:
    if "string" in types:
        return "string"
    if "hashcode" in types:
        return "hashcode"
    return "int"


def generate_decls(trace_runs: list[TraceRun]) -> tuple[str, dict]:
    """
    Returns:
      - The .decls file content as a single string
      - A dict mapping ppt_name -> {var_name -> type}, for use in dtrace writing
    """

    log.debug("=================== START generate_decls ===================")

    # 1. Track variables and their types *per PPT*
    ppt_var_types = defaultdict(lambda: defaultdict(set))  # ppt_name -> var_name -> set of types

    log.debug("[STEP 1] Collecting variables and types PER PPT")
    for run in trace_runs:
        log.debug(f"  RUN nonce={run.invocation_nonce}")
        for ppt in run.program_points:
            log.debug(f"    PPT: {ppt.name}")
            # A point with no logged state still appears in the trace, so it
            # must be declared even when it has no variables of its own.
            ppt_var_types[ppt.name]
            for var in ppt.variables.values():
                # Distinguish user vs user.toString properly
                if var.name.lower() == "user":
                    var_type = "hashcode"  # treat as unquoted 0x address
                elif var.name.lower().endswith(".tostring"):
                    var_type = "string"    # treat as quoted string
                else:
                    var_type = var.type
                ppt_var_types[ppt.name][var.name].add(var_type)
                log.debug(f"      VAR: {var.name}   TYPE SEEN: {var_type}")

    log.debug("\n[INFO] Collected raw types PER PPT:")
    for ppt_name, var_map in sorted(ppt_var_types.items()):
        log.debug(f"  - {ppt_name}")
        for var_name, types in sorted(var_map.items()):
            log.debug(f"      * {var_name}: {sorted(types)}")

    # 2. Resolve most-permissive type for each variable IN ITS PPT
    ppt_declared_vars = {}
    log.debug("\n[STEP 2] Resolving most-permissive types PER PPT")
    for ppt_name, var_map in ppt_var_types.items():
        ppt_declared_vars[ppt_name] = {}
        log.debug(f"  PPT: {ppt_name}")
        for var_name, types in var_map.items():
            chosen = most_permissive_type(types)
            ppt_declared_vars[ppt_name][var_name] = chosen
            log.debug(f"    - {var_name}: chosen_type={chosen}")

    # Daikon pairs each variable of an entry point with the same variable at
    # every exit of that function, so an entry may only declare variables that
    # every exit declares too. A variable the probe recorded on entry but not
    # on some exit, such as an element the call removed, is left out on entry.
    for ppt_name, declared in ppt_declared_vars.items():
        if not ppt_name.endswith(":::ENTER"):
            continue
        prefix = ppt_name[: -len("ENTER")]
        exits = [
            names for other, names in ppt_declared_vars.items()
            if other.startswith(prefix) and re.search(r":::EXIT\d*$", other)
        ]
        for var_name in list(declared):
            if any(var_name not in names for names in exits):
                del declared[var_name]

    # 3. Emit .decls content
    log.debug("\n[STEP 3] Writing .decls text")
    lines = []
    lines.append("decl-version 2.0")
    lines.append("var-comparability none")
    lines.append("")  # Blank line after header

    for ppt_name in sorted(ppt_declared_vars.keys()):
        lines.append(f"ppt {ppt_name}")
        # Daikon numbers exit points so several returns can be told apart, so
        # the suffix is EXIT followed by an optional number.
        if ppt_name.endswith(":::ENTER"):
            lines.append("ppt-type enter")
        elif re.search(r":::EXIT\d*$", ppt_name):
            lines.append("ppt-type exit")
        else:
            raise ValueError(f"unrecognised program point suffix: {ppt_name}")

        # Always include synthetic variables
        # The declared type of `this` is the contract under analysis, which the
        # program point name already carries as its first component.
        enclosing_contract = ppt_name.split(".", 1)[0] or "Contract"
        lines.append("variable this")
        lines.append("  var-kind variable")
        lines.append(f"  dec-type {enclosing_contract}")
        lines.append("  rep-type hashcode")
        lines.append("  flags is_param non_null")
        lines.append("  comparability 0")

        lines.append("variable this_invocation_nonce")
        lines.append("  var-kind variable")
        lines.append("  dec-type long")
        lines.append("  rep-type int")
        lines.append("  comparability 0")

        # Actual variables for this ppt only
        for var_name, var_type in sorted(ppt_declared_vars[ppt_name].items()):
            if ".toString" in var_name:
                enclosing = var_name.split(".")[0]
                lines.append(f"variable {var_name}")
                lines.append("  var-kind function toString()")
                lines.append(f"  enclosing-var {enclosing}")
                lines.append("  dec-type java.lang.String")
                lines.append("  rep-type java.lang.String")
                lines.append(f"  function-args {enclosing}")
                lines.append("  flags synthetic to_string")
                lines.append("  comparability 0")
            else:
                lines.append(f"variable {var_name}")
                lines.append("  var-kind variable")
                if var_type == "int":
                    # Daikon's int is a 64-bit long, which cannot hold token
                    # amounts. A double keeps the order of large values; any
                    # equality it suggests on them is checked again later
                    # against the exact recorded values or by the solver.
                    lines.append("  dec-type uint256")
                    lines.append("  rep-type double")
                elif var_type == "hashcode":
                    # A rep-type of hashcode is a reference, so the declared
                    # type has to be a class name rather than a string.
                    lines.append("  dec-type address")
                    lines.append("  rep-type hashcode")
                else:
                    lines.append("  dec-type java.lang.String")
                    lines.append("  rep-type java.lang.String")
                lines.append("  comparability 0")

        lines.append("")  # Blank line between ppts

    log.debug("\n=================== END generate_decls ===================")
    return "\n".join(lines), ppt_declared_vars
