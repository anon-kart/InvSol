import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from .errors import SolcNotFound, SolcRunError


def evm_version_args() -> list[str]:
    """The EVM version the contract was deployed for, when the run names one."""
    version = os.environ.get("INVSOL_EVM_VERSION")
    return ["--evm-version", version] if version else []


def find_solc(explicit_path: Optional[str] = None) -> str:
    """
    Returns a path to `solc` or raises SolcNotFound.
    """
    if explicit_path:
        p = Path(explicit_path)
        if p.exists():
            return str(p)
    solc = shutil.which("solc")
    if not solc:
        raise SolcNotFound(
            "`solc` not found on PATH. Install solc or provide an explicit path."
        )
    return solc


def run_solc(args: list[str], *, input_data: Optional[str] = None, solc_path: Optional[str] = None) -> str:
    """
    Runs solc with args and optional stdin input; returns stdout as text.
    Raises SolcRunError on failure.
    """
    solc = find_solc(solc_path)
    proc = subprocess.run(
        [solc] + args,
        input=(input_data.encode() if input_data is not None else None),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise SolcRunError((proc.stderr + proc.stdout).decode(errors="replace"))
    # Warnings go to stderr and quote source lines, braces included, so only
    # stdout is returned for parsing. solc --version prints to stdout.
    return proc.stdout.decode(errors="replace")


def get_solc_version(solc_path: Optional[str] = None) -> str:
    """
    Returns the semantic version like '0.8.26' from `solc --version`.
    """
    import re
    try:
        out = run_solc(["--version"], solc_path=solc_path)
        # Typical output:
        # solc, the solidity compiler commandline interface
        # Version: 0.8.26+commit.XXXXX.Linux.g++
        m = re.search(r"Version:\s*([0-9]+\.[0-9]+\.[0-9]+)", out)
        return m.group(1) if m else out.splitlines()[0].strip()
    except SolcRunError:
        return "unknown"


def ast_compact_json(file_path: str, solc_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Returns the JSON produced by `solc --ast-compact-json file.sol`.
    Some solc versions wrap the AST under 'sources'.
    """
    out = run_solc(["--ast-compact-json", str(file_path)] + evm_version_args(), solc_path=solc_path)
    data = json.loads(out)
    if isinstance(data, dict) and "sources" in data:
        for _, v in data["sources"].items():
            return v.get("ast", v)  # best-effort
    return data


def standard_json_ast(file_path: str, solc_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Uses `--standard-json` to request AST. More consistent across versions.
    """
    std_input = {
        "language": "Solidity",
        "sources": {Path(file_path).name: {"content": Path(file_path).read_text(encoding="utf-8")}},
        "settings": {"outputSelection": {"*": {"": ["ast"]}}},
    }
    if os.environ.get("INVSOL_EVM_VERSION"):
        std_input["settings"]["evmVersion"] = os.environ["INVSOL_EVM_VERSION"]
    out = run_solc(["--standard-json"], input_data=json.dumps(std_input), solc_path=solc_path)
    data = json.loads(out)
    sources = data.get("sources") or {}
    for _, src in sources.items():
        if "ast" in src:
            return src["ast"]
    # Fallback
    return {"nodes": [], "note": "no ast found from --standard-json"}


def get_ast_best_effort(file_path: str, solc_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Tries compact JSON first, then standard-json; returns an AST-like dict.
    """
    try:
        return standard_json_ast(file_path, solc_path=solc_path)
    except (SolcRunError, json.JSONDecodeError):
        pass
    try:
        return ast_compact_json(file_path, solc_path=solc_path)
    except (SolcRunError, json.JSONDecodeError):
        return {"nodes": [], "note": "failed to obtain AST"}
