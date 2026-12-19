from __future__ import annotations

import itertools
import re
from typing import List, Optional, Tuple

LEGACY_CONSOLE_FILE = "InvSolConsole.sol"
LEGACY_IMPORT_LINE = f'import {{console}} from "./{LEGACY_CONSOLE_FILE}";'
FORGE_CONSOLE_MINIMUM = (0, 8, 13)

PRAGMA_RE = re.compile(r"pragma\s+solidity\s+([^;]+);")
COMPARATOR_RE = re.compile(r"(\^|~|>=|<=|>|<|=)?\s*v?(\d+)\.(\d+)(?:\.(\d+))?")

Version = Tuple[int, int, int]

VALUE_TYPES = ("uint256", "string", "bool", "address")


def _bounds(chunk: str) -> List[Tuple[str, Version]]:
    out: List[Tuple[str, Version]] = []
    for match in COMPARATOR_RE.finditer(chunk):
        op = match.group(1) or "="
        version = (int(match.group(2)), int(match.group(3)), int(match.group(4) or 0))
        if op == "^":
            upper = (0, version[1] + 1, 0) if version[0] == 0 else (version[0] + 1, 0, 0)
            out += [(">=", version), ("<", upper)]
        elif op == "~":
            out += [(">=", version), ("<", (version[0], version[1] + 1, 0))]
        else:
            out.append((op, version))
    return out


def _satisfies(version: Version, bounds: List[Tuple[str, Version]]) -> bool:
    checks = {
        "=": lambda a, b: a == b,
        ">=": lambda a, b: a >= b,
        ">": lambda a, b: a > b,
        "<=": lambda a, b: a <= b,
        "<": lambda a, b: a < b,
    }
    return all(checks[op](version, target) for op, target in bounds)


def pragma_of(source: str) -> Optional[str]:
    match = PRAGMA_RE.search(source or "")
    return match.group(1).strip() if match else None


def needs_legacy_console(source: str) -> bool:
    """
    Whether forge-std's console cannot be imported into this source.

    forge-std's console.sol requires Solidity 0.8.13 or later. A contract
    whose pragma admits no such version gets a local copy of the console
    library written in syntax that 0.4.22 to 0.8.12 all accept.
    """
    if not pragma_of(source):
        return False
    candidates = [(0, 8, patch) for patch in range(FORGE_CONSOLE_MINIMUM[2], 40)] + [(0, 9, 0)]
    return not _admits(source, candidates)


def _admits(source: str, candidates: List[Version]) -> bool:
    pragma = pragma_of(source)
    if not pragma:
        return True
    for chunk in pragma.split("||"):
        bounds = _bounds(chunk)
        if not bounds or any(_satisfies(v, bounds) for v in candidates):
            return True
    return False


def function_scoped_locals(source: str) -> bool:
    """
    Whether every local variable is visible in its whole function.

    Before Solidity 0.5 a local declared anywhere in a function is in scope
    for all of it, so it occupies a stack slot for the whole function and may
    be declared only once.
    """
    later = [(0, minor, 0) for minor in range(5, 9)] + [(0, 8, patch) for patch in range(1, 40)]
    return not _admits(source, later)


def _parameter(sol_type: str, index: int) -> str:
    location = " memory" if sol_type == "string" else ""
    return f"{sol_type}{location} p{index}"


def _overloads() -> List[Tuple[str, ...]]:
    found: List[Tuple[str, ...]] = [("uint256",), ("int256",), ("string",), ("bool",), ("address",)]
    found += list(itertools.product(VALUE_TYPES, repeat=2))
    found.append(("string", "int256"))
    found += list(itertools.product(VALUE_TYPES, repeat=3))
    return found


def legacy_console_source() -> str:
    """
    A console library for contracts compiled before Solidity 0.8.13.

    Each overload sends the same payload to the same address as forge-std's
    console.log, so forge decodes and prints the probes exactly as it does
    for 0.8 contracts. The call is a staticcall made in inline assembly,
    because the high-level call syntax differs between 0.4 and 0.5, and it is
    cast to pure as forge-std does, so probes also compile in pure functions.
    """
    lines = [
        "// SPDX-License-Identifier: MIT",
        "pragma solidity >=0.4.22 <0.8.13;",
        "",
        "library console {",
        "    address constant CONSOLE_ADDRESS = 0x000000000000000000636F6e736F6c652e6c6f67;",
        "",
        "    function _sendLogPayloadImplementation(bytes memory payload) private view {",
        "        address consoleAddress = CONSOLE_ADDRESS;",
        "        assembly {",
        "            pop(staticcall(gas(), consoleAddress, add(payload, 32), mload(payload), 0, 0))",
        "        }",
        "    }",
        "",
        "    function _castToPure(function(bytes memory) internal view fnIn)",
        "        private",
        "        pure",
        "        returns (function(bytes memory) internal pure fnOut)",
        "    {",
        "        assembly {",
        "            fnOut := fnIn",
        "        }",
        "    }",
        "",
        "    function _sendLogPayload(bytes memory payload) private pure {",
        "        _castToPure(_sendLogPayloadImplementation)(payload);",
        "    }",
    ]
    for types in _overloads():
        params = ", ".join(_parameter(t, i) for i, t in enumerate(types))
        names = ", ".join(f"p{i}" for i in range(len(types)))
        lines += [
            "",
            f"    function log({params}) internal pure {{",
            f'        _sendLogPayload(abi.encodeWithSignature("log({",".join(types)})", {names}));',
            "    }",
        ]
    lines += ["}", ""]
    return "\n".join(lines)
