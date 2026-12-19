import argparse
import os
import re
import sys
import shutil
import subprocess
import json
import glob
import hashlib
import time
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Set

# ----------------------------
#  AST analysis front-end
# ----------------------------
from invsol_ast.pipeline import run_pipeline as run_ast_pipeline
from invsol_ast.utils.solc_select import read_pragma

# ----------------------------
#  TestCrafter integration
# ----------------------------
from testcrafter.config import load_config
from testcrafter.ast_bridge.adapter import load_contract_model
from testcrafter.synthesis.harness_generator import generate_harness
from testcrafter.synthesis.fuzz_plan import plan_for_model
from testcrafter.synthesis.loop_harness import generate_loop_harness
from testcrafter.instrument.loop_probe import instrument as instrument_loops
from testcrafter.instrument.combined import instrument as instrument_all
from testcrafter.instrument.legacy_solidity import LEGACY_CONSOLE_FILE, legacy_console_source, needs_legacy_console
from testcrafter.instrument.loop_trace import parse_lines, summarise
from testcrafter.instrument.state_trace import parse_lines as parse_state_lines
from testcrafter.instrument.state_trace import call_outcomes
from testcrafter.instrument.state_trace import summarise as summarise_state
from testcrafter.run.forge_runner import ForgeResult, run_forge_test, write_trace, describe, forge_build
from testcrafter.synthesis.sequence_harness import generate_sequence_harness, helpers_at_lines
from testcrafter.synthesis.bridge import LegacyTarget, call_statement, helpers_from_ast

# ----------------------------
#  Postcondition inference
# ----------------------------
from invsol_postcond.io_utils import read_json, read_text, write_text
from invsol_postcond.ast_ir import parse_ast_ir
from invsol_postcond.inference import infer_all
from invsol_postcond.models import InferenceResult

# ✅ LoopSynth theory exporters (T*.sol + T*.info)
from invsol_postcond.theory_exporter import render_theory_sol, render_theory_info
from invsol_postcond.relational import observations_from_summary, derive_for_contract
from invsol_postcond.relational import element_values
from invsol_postcond.templates import explore as explore_dynamic, tally as tally_templates
from invsol_postcond.call_outcomes import call_success_postconditions

# ----------------------------
#  Static Code Auditor and refinement
# ----------------------------
from invsol_audit.auditor import audit_contract, summarise as summarise_verdicts
from invsol_audit.auditor import VERDICT_REFUTED, z3_available
from invsol_audit.auditor import audit_contract_invariants, audit_function_postconditions, checked_arithmetic
from invsol_audit.daikon_import import read_daikon
try:
    from invsol_audit.verify import set_deadline as set_solver_deadline
    from invsol_audit.symexec import set_memory_limit
except ImportError:
    def set_solver_deadline(at: Optional[float]) -> None:
        return None

    def set_memory_limit(limit_mb: Optional[int]) -> None:
        return None
from invsol_audit.report import final_report, read_loopsynth, violations as violated_candidates
from invsol_audit.candidates import checkable as checkable_form
from invsol_audit.falsify import drop_contradicted
from invsol_audit.repair import ORIGIN as REPAIR_ORIGIN, Repairs, repairs_from_verdicts
from invsol_audit.refine import (
    RoundSummary,
    has_converged,
    inject_seed_tests,
    fuzz_targets,
    priority_functions,
    render_seed_tests,
    typed_call,
    seeds_from_verdicts,
)


# ============================================================
#  Utilities: transform InferenceResult into JSON
# ============================================================
def _result_to_dict(r: InferenceResult) -> Dict:
    """Turn a single InferenceResult into a plain dict."""
    return {
        "function": r.function,
        "candidates": [
            {
                **({"expr": getattr(c, "expr", None)} if getattr(c, "expr", None) else {}),
                **(
                    {"description": getattr(c, "description", None)}
                    if getattr(c, "description", None)
                    else {}
                ),
                "holds": getattr(c, "holds", True),
                "falsifying_runs": list(getattr(c, "falsifying_runs", [])),
                "origin": getattr(c, "origin", "ast"),
                "support": getattr(c, "support", 0),
                "scope": getattr(c, "scope", "function"),
                "loop_idx": getattr(c, "loop_idx", None),
            }
            for c in r.candidates
        ],
    }


def _results_as_json(results: List[InferenceResult], pretty: bool = True) -> str:
    """Serialize a collection of inference results to JSON."""
    payload = [_result_to_dict(r) for r in results]
    return json.dumps(payload, indent=2 if pretty else None)


# ============================================================
#  Locate the dynamate-sol root folder
# ============================================================
def _resolve_dynamate_root() -> Path:
    """
    Try to identify the base directory of the dynamate-sol checkout.

    Priority:
      1) Environment variable DYNAMATE_SOL_ROOT
      2) ./dynamate-sol/dynamate-sol
      3) ./dynamate-sol
      4) ~/Desktop/InvSol/dynamate-sol/dynamate-sol
      5) ~/dynamate-sol
    """
    env = os.environ.get("DYNAMATE_SOL_ROOT")
    if env:
        candidate = Path(env).expanduser().resolve()
        if candidate.exists():
            return candidate

    cwd = Path.cwd()
    guesses = [
        cwd / "dynamate-sol" / "dynamate-sol",
        cwd / "dynamate-sol",
        Path.home() / "Desktop" / "InvSol" / "dynamate-sol" / "dynamate-sol",
        Path.home() / "dynamate-sol",
    ]

    for g in guesses:
        if g.exists():
            return g

    # last resort: first guess, even if it might not exist
    return guesses[0]


DAIKON_TIMEOUT = 300
DAIKON_RESULTS: Dict[str, str] = {}
BUDGET: Dict[str, Optional[float]] = {"end": None}


def watch_memory(limit_mb: int, interval: float = 5.0) -> None:
    """
    Report the memory the process holds while it runs.

    The size is printed every half minute, and when it first passes half the
    limit and the limit itself, with the place the main thread has reached,
    so the log shows which step uses the memory.
    """
    import threading
    import traceback

    main_id = threading.main_thread().ident
    began = time.time()

    def resident() -> float:
        try:
            with open("/proc/self/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
        except (OSError, ValueError, IndexError):
            return 0.0

    def run() -> None:
        marks = [0.5 * limit_mb, limit_mb]
        last = 0.0
        while True:
            time.sleep(interval)
            now = resident()
            elapsed = time.time() - began
            crossed = marks and now > marks[0]
            if crossed or elapsed - last >= 30:
                last = elapsed
                print(f"[MEM] {now:.0f} MB at {elapsed:.0f}s", flush=True)
            if crossed:
                marks.pop(0)
                frame = sys._current_frames().get(main_id)
                if frame is not None:
                    where = traceback.format_stack(frame)[-12:]
                    print("[MEM] main thread at:\n" + "".join(where).rstrip(), flush=True)

    threading.Thread(target=run, daemon=True).start()


def within_budget(limit: float, share: float, floor: float = 30) -> int:
    """A stage's time limit: its own limit, or a share of the time budget left if that is smaller."""
    end = BUDGET["end"]
    if end is None:
        return int(limit)
    return int(max(floor, min(limit, share * (end - time.time()))))


def _daikon_jar() -> Optional[str]:
    """Where Daikon lives, if it is installed at all."""
    candidate = os.environ.get("DAIKON_JAR") or os.environ.get("DAIKONDIR")
    if candidate:
        path = candidate
        if os.path.isdir(path):
            path = os.path.join(path, "daikon.jar")
        if os.path.exists(path):
            return path
    for guess in ("/usr/share/java/daikon.jar", os.path.expanduser("~/daikon/daikon.jar")):
        if os.path.exists(guess):
            return guess
    return None


def _run_daikon(state_calls, contract_base: str, project_root: str) -> str:
    """
    Translate the observed states into Daikon's format and, if Daikon is
    installed, run it over them.

    The translation is always performed, because the .decls and .dtrace pair is
    the Solidity-to-Daikon layer described in Section 3.4.1 and is useful on its
    own. Running the engine needs a jar this project does not ship, so its
    absence is reported rather than treated as a failure. Daikon gives the
    same output for the same input, so when a refinement round records
    exactly the states of an earlier round its result is reused.
    """
    bridge_dir = os.path.join(project_root, "foundry2daikon")
    if bridge_dir not in sys.path:
        sys.path.insert(0, bridge_dir)

    out_dir = os.path.join(project_root, "outputs", "daikon")
    try:
        from state_bridge import write_daikon_files

        written = write_daikon_files(state_calls, contract_base, out_dir)
    except Exception as exc:
        print(f"[DK] Could not write the Daikon files: {exc}")
        return ""

    if not written:
        print("[DK] No call snapshots, nothing to translate")
        return ""

    decls_path, dtrace_path = written
    print(f"[DK] Wrote {decls_path.name} and {dtrace_path.name} -> {out_dir}")

    jar = _daikon_jar()
    if not jar:
        print(
            "[DK] Daikon is not installed, so only the translation ran. "
            "Set DAIKON_JAR to enable inference."
        )
        return ""

    inv_path = os.path.join(out_dir, f"{contract_base}.inv.gz")
    out_txt = os.path.join(out_dir, f"{contract_base}.daikon.txt")
    digest = hashlib.sha256(decls_path.read_bytes() + b"\0" + dtrace_path.read_bytes()).hexdigest()
    if digest in DAIKON_RESULTS:
        write_text(out_txt, DAIKON_RESULTS[digest])
        print("[DK] Same states as an earlier round, so Daikon's earlier result is reused")
        return DAIKON_RESULTS[digest]
    started = time.time()
    command = [
        "java", "-cp", jar, "daikon.Daikon",
        "--no_text_output", "-o", inv_path,
        str(decls_path), str(dtrace_path),
    ]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=within_budget(DAIKON_TIMEOUT, 0.25)
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[DK] Daikon did not run: {exc}")
        return ""

    if proc.returncode != 0:
        print(f"[DK] Daikon exited {proc.returncode}")
        print((proc.stderr or proc.stdout or "").strip()[:400])
        return ""

    printed = subprocess.run(
        ["java", "-cp", jar, "daikon.PrintInvariants", inv_path],
        capture_output=True, text=True, timeout=within_budget(DAIKON_TIMEOUT, 0.25),
    )
    text = printed.stdout or ""
    write_text(out_txt, text)
    DAIKON_RESULTS[digest] = text
    kept = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.startswith("=") and ":::" not in line
    ]
    print(f"[DK] Daikon reported {len(kept)} invariants in {time.time() - started:.1f}s -> {out_txt}")
    return text


def _seed_key(seed) -> tuple:
    """Identity of a seed, so the same failure is not replayed twice."""
    return (
        seed.function,
        seed.loop_id,
        seed.invariant,
        tuple(sorted(seed.arguments.items())),
        tuple(sorted((r.var, r.target, r.nested) for r in seed.shape)),
    )


def _snapshot_round(paths: List[str], rounds_dir: str, round_index: int) -> None:
    """Keep each round's artifacts so a later round cannot destroy an earlier one."""
    target = os.path.join(rounds_dir, f"round_{round_index}")
    os.makedirs(target, exist_ok=True)
    for path in paths:
        if os.path.exists(path):
            shutil.copyfile(path, os.path.join(target, os.path.basename(path)))


def _restore_round(paths: List[str], rounds_dir: str, round_index: int) -> None:
    source = os.path.join(rounds_dir, f"round_{round_index}")
    for path in paths:
        saved = os.path.join(source, os.path.basename(path))
        if os.path.exists(saved):
            shutil.copyfile(saved, path)


def _collect_strategy_table(loopsynth_out_dir: Path, out_json: Path) -> None:
    """
    Gather the per-strategy candidate counts LoopSynth wrote for each method.

    This is the candidate side of Table IX. The verified side comes from the
    Static Code Auditor, which currently checks relations rather than
    LoopSynth output, so the two are reported separately.
    """
    files = sorted(glob.glob(str(loopsynth_out_dir / "*.strategies.json")))
    per_method: Dict[str, Dict] = {}
    totals: Dict[str, int] = {}

    for fname in files:
        try:
            with open(fname, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError) as exc:
            print(f"[LS] Could not read {fname}: {exc}")
            continue

        method = record.get("method") or Path(fname).stem
        strategies = record.get("strategies") or {}
        per_method[method] = {
            name: {"raw": body.get("raw", 0), "candidates": body.get("candidates", 0)}
            for name, body in strategies.items()
        }
        for name, body in strategies.items():
            totals[name] = totals.get(name, 0) + int(body.get("candidates", 0))

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps({"totals": totals, "per_method": per_method}, indent=2),
        encoding="utf-8",
    )

    if totals:
        print("[LS] Candidates by mutation strategy:")
        for name in sorted(totals):
            print(f"[LS]   {name:28s} {totals[name]}")
        empty = [name for name, count in totals.items() if count == 0]
        if empty:
            print(
                "[LS] No candidates from: "
                + ", ".join(sorted(empty))
                + ". Conditional splitting needs a guarded relation and quantifier "
                "instantiation needs a quantified fact over a loop counter."
            )
    else:
        print(f"[LS] No strategy tallies found under {loopsynth_out_dir}")


# ============================================================
#  Collect invariants from LoopSynth text outputs
# ============================================================
def _collect_loopsynth_invariants(loopsynth_out_dir: Path, out_txt: Path) -> None:
    """
    Parse all LoopSynth iteration files and extract candidate invariants.

    We first look for lines tagged with:
        [MUTATION] ...
        [RAW MUTATION] ...

    If none are found, we do a simple fallback heuristic over plain lines.
    """
    loopsynth_out_dir = loopsynth_out_dir.resolve()
    out_txt = out_txt.resolve()

    pattern = str(loopsynth_out_dir / "*.iteration_*.v*.txt")
    files = sorted(glob.glob(pattern))

    print(
        f"[LS] Collecting invariants from {len(files)} LoopSynth files matching *.iteration_*.v*.txt"
    )

    all_candidates: Set[str] = set()
    mutation_lines = 0

    MUT_TOK = "[MUTATION]"
    RAW_TOK = "[RAW MUTATION]"

    # main pass: look for explicit mutation markers
    for fname in files:
        with open(fname, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue

                # Only accepted mutations count. A [RAW MUTATION] line is the
                # candidate before filtering, so reading those as well would
                # put every rejected form back into the result.
                if MUT_TOK not in s:
                    continue
                tag = MUT_TOK

                mutation_lines += 1
                expr = _clean_candidate(s.split(tag, 1)[1].strip())
                if expr and not _is_trivial_candidate(expr):
                    all_candidates.add(expr)

    print(
        f"[LS] Primary pass: {mutation_lines} lines with mutation markers, {len(all_candidates)} candidates."
    )

    if mutation_lines == 0:
        raw_lines = 0
        for fname in files:
            with open(fname, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if RAW_TOK not in s:
                        continue
                    raw_lines += 1
                    expr = _clean_candidate(s.split(RAW_TOK, 1)[1].strip())
                    if expr and not _is_trivial_candidate(expr):
                        all_candidates.add(expr)
        if raw_lines:
            print(
                f"[LS] No accepted mutations; fell back to {raw_lines} raw lines. "
                "Every candidate was rejected by the filter in gp.py."
            )

    # fallback heuristic if absolutely nothing was seen
    if mutation_lines == 0 and not all_candidates:
        print("[LS] No [MUTATION] markers found — falling back to heuristic line filter.")
        allowed_chars = set(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_()[]<>!=&|+\\-*/:;,. '"
        )
        for fname in files:
            with open(fname, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    if s.startswith("["):
                        continue
                    if not all(ch in allowed_chars for ch in s):
                        continue
                    if not any(op in s for op in ("<", ">", "<=", ">=", "==", "!=", "&&", "||")):
                        continue
                    all_candidates.add(s)

    out_txt.parent.mkdir(parents=True, exist_ok=True)
    with open(out_txt, "w", encoding="utf-8") as f:
        for inv in sorted(all_candidates):
            f.write(inv + "\n")

    print(f"[LS] Wrote {len(all_candidates)} invariants → {out_txt}")


# ============================================================
#  LoopSynth driver (gp.py integration)
# ============================================================
def deployment_settings(path: Optional[str]) -> Dict:
    """
    Read the per-contract deployment settings written by the experiment runner.

    The file names the exact compiler, EVM version, optimizer settings and the
    constructor arguments of the real deployment. The fork URL is never stored
    in it; it is read from ETH_RPC_URL when the settings ask for a fork.
    """
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def solc_binary(version: str) -> Optional[str]:
    try:
        from solcx.install import get_executable
        return str(get_executable(version))
    except Exception:
        return None


def forge_arguments(settings: Dict) -> List[str]:
    out: List[str] = []
    if settings.get("solc"):
        binary = solc_binary(settings["solc"])
        out += ["--use", binary or settings["solc"]]
    if settings.get("evm_version"):
        out += ["--evm-version", settings["evm_version"]]
    if settings.get("optimizer_runs") is not None:
        out += ["--optimize", "--optimizer-runs", str(settings["optimizer_runs"])]
    if settings.get("via_ir"):
        out += ["--via-ir"]
    if settings.get("fork"):
        url = os.environ.get("ETH_RPC_URL", "").strip()
        if not url:
            raise SystemExit("The deployment settings ask for a fork, but ETH_RPC_URL is not set.")
        out += ["--fork-url", url, "--fork-block-number", str(settings["fork_block"])]
    return out


def _without_compiler_pin(arguments: List[str]) -> List[str]:
    """
    Drop --use, which forces one compiler on every file.

    A legacy contract and its 0.8 harness need different compilers, which
    forge picks per file from their pragmas when no compiler is forced.
    """
    out: List[str] = []
    skip = False
    for item in arguments:
        if skip:
            skip = False
            continue
        if item == "--use":
            skip = True
            continue
        out.append(item)
    return out


ERROR_LINE = re.compile(r"-->\s*(?:\S*/)?test/([\w.]+\.t\.sol):(\d+):\d+")
SOURCE_ERROR = re.compile(r"Error[^\n]*\n\s*-->\s*(?:\S*/)?src/[\w.]+\.sol:\d+:\d+")


def with_abi_v2(source: str, checked: bool) -> str:
    """
    Before Solidity 0.8 a test inheriting forge-std's Test must enable the v2
    ABI coder itself, because Test exposes functions returning dynamic structs.
    """
    if checked or "ABIEncoderV2" in source or "abicoder v2" in source:
        return source
    return re.sub(r"(pragma solidity[^;]*;)", r"\1\npragma experimental ABIEncoderV2;", source, count=1)


def prune_until_compiles(
    foundry_project_dir: str,
    extra_args: List[str],
    sequence_path: str,
    regenerate,
    loop_harness_path: str,
    attempts: int = 8,
    reduce_probes=None,
    via_ir: bool = True,
) -> Dict[str, object]:
    """
    Compile the generated tests, removing the parts that do not compile.

    Real contracts use parameter types and overloads the generator cannot
    always handle. A compile error in one generated call would stop the whole
    contract, so the call helpers named in the errors are dropped and the
    build retried. If the loop harness itself does not compile it is removed,
    and the sequence harness carries the run alone. When the instrumented
    contract itself does not compile, or probes push a function over the
    stack limit and the IR pipeline cannot help (via_ir is False for
    compilers that predate it), reduce_probes rewrites the contract with
    fewer probes.
    """
    skipped: set = set()
    dropped_loop_harness = False
    output = ""
    for _ in range(attempts):
        build = forge_build(foundry_project_dir, extra_args)
        output = build.output
        if build.returncode == 0:
            return {
                "ok": True,
                "skipped": sorted(skipped),
                "dropped_loop_harness": dropped_loop_harness,
                "via_ir": "--via-ir" in extra_args,
            }
        too_deep = "stack too deep" in output.lower()
        if too_deep and via_ir and "--via-ir" not in extra_args:
            # Probes add live values to functions that were already close to
            # the stack limit. The IR pipeline compiles them; it changes code
            # generation only, not what the contract does.
            extra_args.append("--via-ir")
            continue
        if (too_deep or SOURCE_ERROR.search(output)) and reduce_probes is not None and reduce_probes():
            continue
        lines_by_file: Dict[str, List[int]] = {}
        for name, line in ERROR_LINE.findall(output):
            lines_by_file.setdefault(name, []).append(int(line))
        progress = False
        loop_name = os.path.basename(loop_harness_path)
        only_outside = not lines_by_file and "Compiler run failed" in output
        if (loop_name in lines_by_file or only_outside) and os.path.exists(loop_harness_path):
            os.remove(loop_harness_path)
            dropped_loop_harness = True
            progress = True
        seq_name = os.path.basename(sequence_path)
        if seq_name in lines_by_file and os.path.exists(sequence_path):
            with open(sequence_path, encoding="utf-8") as handle:
                current = handle.read()
            bad = helpers_at_lines(current, lines_by_file[seq_name]) - skipped
            if bad:
                skipped |= bad
                write_text(sequence_path, regenerate(skipped))
                progress = True
        if not progress:
            break
    return {"ok": False, "skipped": sorted(skipped), "dropped_loop_harness": dropped_loop_harness, "output": output[-4000:]}


def run_loopsynth(
    contract_base: str,
    theory_sol_path: Path,
    contract_sol_path: Path,
    ir_path: Optional[str] = None,
    timeout: Optional[int] = None,
) -> Path:
    """
    Invoke gp.py (LoopSynth) on the given contract and theory file (T*.sol),
    and summarize the resulting invariants under outputs/loopsynth_invariants.txt.
    """
    theory_sol_path = Path(theory_sol_path).resolve()
    contract_sol_path = Path(contract_sol_path).resolve()
    project_root = Path.cwd().resolve()

    dyn_root = _resolve_dynamate_root()
    gp_py = dyn_root / "ginpink-sol" / "gp.py"

    # gp.py reads theories from a fixed directory. Keep it configurable so the
    # pipeline does not depend on one developer's home directory.
    # Default inside the project so a fresh checkout is self-contained. The
    # override stays for anyone with an existing dynamate-sol tree elsewhere.
    theories_dir = Path(
        os.environ.get(
            "INVSOL_THEORIES_DIR",
            str(Path(project_root) / "outputs" / "theories"),
        )
    )
    theories_dir.mkdir(parents=True, exist_ok=True)

    if not gp_py.exists():
        print("[LS-ERROR] LoopSynth gp.py not found at", gp_py)
        return project_root / "outputs" / "loopsynth"

    print(f"[LS] Using LoopSynth gp.py at {gp_py}")
    print(f"[LS] Using LoopSynth theories at {theories_dir}")

    # Copy the Solidity contract to where gp.py looks for it
    sol_dest = theories_dir / f"{contract_base}.sol"
    print(f"[LS] Copying Solidity contract → {sol_dest}")
    try:
        shutil.copyfile(contract_sol_path, sol_dest)
    except Exception as e:
        print(f"[LS-ERROR] Failed copying .sol file: {e}")

    # Copy the generated theory Solidity file as T<Contract>.sol
    theory_dest = theories_dir / f"T{contract_base}.sol"
    print(f"[LS] Copying theory → {theory_sol_path} → {theory_dest}")
    try:
        shutil.copyfile(theory_sol_path, theory_dest)
    except Exception as e:
        print(f"[LS-ERROR] Failed copying theory file: {e}")

    # ✅ ALSO copy companion .info file because gp.py expects it for T*.sol
    theory_info_src = (Path.cwd() / "outputs" / f"T{contract_base}.info").resolve()
    theory_info_dest = theories_dir / f"T{contract_base}.info"
    print(f"[LS] Copying theory info → {theory_info_src} → {theory_info_dest}")
    try:
        shutil.copyfile(theory_info_src, theory_info_dest)
    except Exception as e:
        print(f"[LS-ERROR] Failed copying theory info file: {e}")

    # Prepare the directory where gp.py will write iteration files
    loopsynth_out_dir = project_root / "outputs" / "loopsynth"
    loopsynth_out_dir.mkdir(parents=True, exist_ok=True)

    # Clean everything the previous contract left here. The strategy tallies
    # and tracker pickles are named after the method, not the contract, so a
    # leftover file from an earlier run is counted again and inflates Table IX.
    stale = 0
    for pattern in ("*.iteration_*.v*.txt", "*.strategies.json", "*.pkl"):
        for f in loopsynth_out_dir.glob(pattern):
            try:
                f.unlink()
                stale += 1
            except OSError:
                pass
    if stale:
        print(f"[LS] Removed {stale} files from a previous run")

    # Command line for gp.py
    cmd = [
        sys.executable,
        str(gp_py),
        "-T",
        str(theories_dir),
        contract_base,
    ]

    # Hand LoopSynth the loop-bearing methods the analyzer already found, so it
    # does not have to re-parse the contract with a parser that fails on some
    # modern syntax.
    if not ir_path:
        print("[LS] No IR path given, LoopSynth will parse the contract itself")
    try:
        model = read_json(ir_path) if ir_path else {}
        ir_contract = model.get("contract") or model
        with_loops = [
            fn.get("name")
            for fn in ir_contract.get("functions") or []
            if fn.get("loops") and fn.get("name") and not fn.get("synthetic")
        ]
        sidecar = Path(theories_dir) / f"{contract_base}.methods.json"
        sidecar.write_text(
            json.dumps({contract_base: with_loops}, indent=2), encoding="utf-8"
        )
        print(f"[LS] Wrote {len(with_loops)} loop methods -> {sidecar}")
    except (OSError, ValueError, KeyError) as exc:
        print(f"[LS] Could not write the method sidecar: {exc}")

    print("[LS] Running LoopSynth...")
    env = dict(os.environ, INVSOL_THEORIES_DIR=str(theories_dir))
    try:
        proc = subprocess.run(cmd, cwd=loopsynth_out_dir, env=env, timeout=timeout)
        print(f"[LS] LoopSynth exit code: {proc.returncode}")
    except subprocess.TimeoutExpired:
        print(f"[LS] LoopSynth stopped after {timeout}s; keeping what it wrote")

    invariants_txt = project_root / "outputs" / "loopsynth_invariants.txt"
    _collect_loopsynth_invariants(loopsynth_out_dir, invariants_txt)
    _collect_strategy_table(
        loopsynth_out_dir, project_root / "outputs" / "strategy_table.json"
    )

    return loopsynth_out_dir


# ============================================================
#  Orchestrate the full InvSol pipeline
# ============================================================


NODE_WRAPPER_RE = re.compile(r"^[A-Za-z_]\w*\((.*)\)$", re.S)
TRIVIAL_RE = re.compile(r"^\s*-?\d+\s*(==|<=|>=|<|>|!=)\s*-?\d+\s*$")


def _clean_candidate(expr: str) -> str:
    """
    Strip an AST node wrapper left on a mutation.

    A candidate printed as BinaryExpression(i <= n) is the node's repr, not
    Solidity, and cannot be handed to a solver or written into a contract.
    """
    text = (expr or "").strip()
    for _ in range(3):
        match = NODE_WRAPPER_RE.match(text)
        if not match:
            break
        inner = match.group(1).strip()
        if not inner or inner == text:
            break
        text = inner
    return text


def _is_trivial_candidate(expr: str) -> bool:
    """
    Drop candidates that compare two constants.

    A relation such as 0 == 1 or -1 <= 2 carries no information about the
    contract and only inflates the candidate count.
    """
    text = (expr or "").strip()
    if not text:
        return True
    if TRIVIAL_RE.match(text):
        return True
    return not re.search(r"[A-Za-z_]", text)


def _open_source_audit(
    contract_path: str,
    contract: str,
    checked: bool,
    settings: Dict,
    timeout_ms: int,
    arithmetic: str = "bv",
    slicing: bool = True,
):
    try:
        from invsol_audit.source_audit import SourceAudit
    except ImportError as exc:
        print(f"[SA] Source-level auditor unavailable ({exc}); falling back to the summary encoder")
        return None
    solc = solc_binary(settings["solc"]) if settings.get("solc") else None
    return SourceAudit.open(
        contract_path,
        contract,
        checked=checked,
        solc=solc,
        timeout_ms=timeout_ms,
        arithmetic=arithmetic,
        slicing=slicing,
    )


def _loopsynth_candidates(
    relations: Dict[str, List[Dict]],
    loopsynth_dir: Path,
    allowed: Optional[Set[str]] = None,
) -> Dict[str, List[Dict]]:
    combined: Dict[str, List[Dict]] = {
        fn: [dict(r, origin="inference" + (f":{r['origin']}" if r.get("origin") else "")) for r in items]
        for fn, items in relations.items()
    }
    for method, by_strategy in read_loopsynth(loopsynth_dir).items():
        for strategy, exprs in _kept_strategies(by_strategy, allowed or set()).items():
            for expr in dict.fromkeys(exprs):
                combined.setdefault(method, []).append(
                    {"expr": expr, "scope": "loop", "loop_id": "", "origin": f"loopsynth:{strategy}"}
                )
    return combined


def _strategy_tally(candidates: Dict[str, List[Dict]], verdicts: List, falsified: List[Dict] = ()) -> Dict[str, Dict[str, int]]:
    verified = {
        ((v.loop_id or "").split(".")[-1].split("#")[0], v.invariant)
        for v in verdicts
        if v.status == "verified"
    }
    dropped = {(item.get("origin"), item.get("expr")) for item in falsified}
    tally: Dict[str, Dict[str, int]] = {}
    for method, items in candidates.items():
        for item in items:
            origin = item.get("origin") or ""
            if not origin.startswith("loopsynth:"):
                continue
            entry = tally.setdefault(origin.split(":", 1)[1], {"candidates": 0, "falsified": 0, "verified": 0})
            entry["candidates"] += 1
            entry["verified"] += (method, item["expr"]) in verified
            entry["falsified"] += (origin, item["expr"]) in dropped and (method, item["expr"]) not in verified
    return tally


def _loops_of(ir: Dict) -> Dict[str, List[str]]:
    contract = ir.get("contract") or ir
    return {
        fn.get("name") or "": [loop.get("loop_id") for loop in fn.get("loops") or [] if loop.get("loop_id")]
        for fn in contract.get("functions") or []
        if fn.get("loops")
    }


def _write_contract_facts(project_root: str, facts: List[str]) -> None:
    theories = Path(os.environ.get("INVSOL_THEORIES_DIR", str(Path(project_root) / "outputs" / "theories")))
    theories.mkdir(parents=True, exist_ok=True)
    (theories / "invsol_facts.json").write_text(json.dumps({"contract": list(facts)}, indent=2), encoding="utf-8")


def _foundry_project_problem(project_dir: str) -> Optional[str]:
    if not os.path.isfile(os.path.join(project_dir, "foundry.toml")):
        return (
            f"No foundry.toml in {project_dir}. "
            f"Create the project with: forge init --no-git {project_dir}"
        )
    if not os.path.isfile(os.path.join(project_dir, "lib", "forge-std", "src", "Test.sol")):
        return (
            f"forge-std is missing under {project_dir}/lib. Install it with: "
            f"git clone --depth 1 https://github.com/foundry-rs/forge-std {project_dir}/lib/forge-std"
        )
    return None


MAX_RUN_FACTOR = 8
COVERAGE_PROFILE = "invsol"
CORPUS_DIR = "cache/invsol-corpus"


def _coverage_guided(foundry_project_dir: str) -> Dict[str, str]:
    """
    Turn on Foundry's coverage-guided fuzzing for this run.

    Setting a corpus directory makes forge keep inputs that reach new code and
    mutate them, rather than drawing every input afresh. The setting lives in
    a profile of its own so the project's default profile is left untouched,
    and the corpus is cleared so one contract's inputs never seed another's.
    """
    config = Path(foundry_project_dir) / "foundry.toml"
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    if f"[profile.{COVERAGE_PROFILE}.fuzz]" not in text:
        text = text.rstrip() + (
            f"\n\n[profile.{COVERAGE_PROFILE}.fuzz]\n"
            f'corpus_dir = "{CORPUS_DIR}"\n'
        )
        config.write_text(text, encoding="utf-8")
    shutil.rmtree(Path(foundry_project_dir) / CORPUS_DIR, ignore_errors=True)
    return {"FOUNDRY_PROFILE": COVERAGE_PROFILE}


def _clear_stale_artifacts(foundry_project_dir: str, contract_base: str, contract_path: str) -> None:
    """
    Remove generated files left by a previous contract.

    Foundry compiles everything under test/ and src/, so a harness from an
    earlier run still refers to a contract that is no longer there, and the
    whole project fails to build before any test executes.
    """
    keep_sol = os.path.basename(contract_path)
    keep = {keep_sol}
    if needs_legacy_console(read_text(contract_path)):
        keep.add(LEGACY_CONSOLE_FILE)
    test_dir = os.path.join(foundry_project_dir, "test")
    src_dir = os.path.join(foundry_project_dir, "src")
    for scaffold in (
        os.path.join(test_dir, "Counter.t.sol"),
        os.path.join(foundry_project_dir, "script", "Counter.s.sol"),
    ):
        if os.path.exists(scaffold):
            os.remove(scaffold)

    for path in (
        glob.glob(os.path.join(test_dir, "*_Harness.t.sol"))
        + glob.glob(os.path.join(test_dir, "*_LoopHarness.t.sol"))
        + glob.glob(os.path.join(test_dir, "*_Sequence.t.sol"))
    ):
        stem = os.path.basename(path).split("_Harness")[0].split("_LoopHarness")[0].split("_Sequence")[0]
        if stem != contract_base:
            os.remove(path)

    for path in glob.glob(os.path.join(src_dir, "*.sol")):
        name = os.path.basename(path)
        if name in keep:
            continue
        if os.path.exists(os.path.join(test_dir, f"{name[:-4]}_Harness.t.sol")):
            continue
        os.remove(path)


def _legacy_target(contract_path: str, contract_base: str, ir: Dict, solc: Optional[str]) -> LegacyTarget:
    """
    How a harness reaches a contract whose compiler is older than forge-std's.

    The contract is deployed from its artifact, together with the contracts
    of the same file it refers to, such as a logging contract it calls.
    """
    file_name = os.path.basename(contract_path)
    helpers = []
    try:
        from invsol_audit.solast import compile_units

        helpers = helpers_from_ast(compile_units(contract_path, solc), contract_base, file_name)
    except Exception as exc:
        print(f"[TC] Contracts used by {contract_base} could not be read ({exc}); deploying it alone")
    contract = ir.get("contract") or ir
    constructor = next((f for f in contract.get("functions") or [] if f.get("name") == "constructor"), {})
    return LegacyTarget(artifact=f"{file_name}:{contract_base}", constructor=constructor, helpers=helpers)


def _default_value(type_string: str, position: int, alias: str = "") -> Optional[str]:
    """
    A literal of the given type, or None when no literal can be written.
    """
    words = (type_string or "uint256").replace(" payable", "").strip().split(" ")
    kind = words[0] if words[0] in ("contract", "enum", "struct") and len(words) > 1 else ""
    name = words[1] if kind else words[0]
    if name.endswith("]"):
        if not name.endswith("[]") or kind or "[" in name[:-2]:
            return None
        element = _default_value(name[:-2], position, alias)
        return None if element is None else f"new {name[:-2]}[](0)"
    if kind == "contract":
        return f"{alias + '.' if alias else ''}{name}(address(this))"
    if kind == "enum":
        return f"{alias + '.' if alias else ''}{name}(0)"
    if kind == "struct":
        return None
    if name.startswith("uint") or name.startswith("int"):
        return str(10 * (position + 1))
    if name == "address":
        return "address(this)"
    if name == "bool":
        return "true"
    if name == "string":
        return '"invsol"'
    if name == "bytes":
        return 'hex""'
    if re.match(r"^bytes\d+$", name):
        return f"{name}(0)"
    return None


def _plain_constructor_args(ir: Dict, alias: str = "") -> Optional[str]:
    """
    Literal constructor arguments for a contract with no recorded deployment.

    None when some parameter, such as a struct, has no literal; the harness
    then deploys from creation code, which compiles even though the
    deployment fails, so the static checks still run.
    """
    contract = ir.get("contract") or ir
    for fn in contract.get("functions") or []:
        if fn.get("name") == "constructor":
            values = []
            for i, param in enumerate(fn.get("params") or []):
                value = _default_value(param.get("type") or "uint256", i, alias)
                if value is None:
                    print(f"[TC] No literal for constructor parameter of type {param.get('type')}; "
                          "give the real arguments with --deploy-config")
                    return None
                values.append(value)
            return ", ".join(values)
    return ""


ABLATIONS = ("loopsynth", "postconditions", "testcrafter", "mining", "refinement", "repair")


def _without_solidity_mining(calls: List) -> List:
    """
    Snapshots reduced to what plain Daikon-style mining would see.

    The Solidity-specific layer adds mapping entries rebuilt from observed keys
    and array contents. Dropping them leaves only scalar storage values and
    arguments, which is the generic baseline the ablation compares against.
    """
    return [
        replace(
            call,
            pre=replace(call.pre, mappings={}, elements={}),
            post=replace(call.post, mappings={}, elements={}),
        )
        for call in calls
    ]


def _kept_strategies(by_strategy: Dict[str, List[str]], allowed: Set[str]) -> Dict[str, List[str]]:
    if not allowed:
        return by_strategy
    return {
        name: exprs
        for name, exprs in by_strategy.items()
        if all(part.strip() in allowed for part in name.split(";"))
    }


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Run the InvSol pipeline on one contract.")
    ap.add_argument("contract")
    ap.add_argument("--timeout", type=int, default=600, help="seconds allowed for forge test")
    ap.add_argument("--fuzz-runs", type=int, default=64)
    ap.add_argument(
        "--fuzz-seed",
        default=None,
        help="seed for forge's fuzzer, so that a run can be repeated exactly",
    )
    ap.add_argument("--no-instrument", action="store_true", help="skip loop probes")
    ap.add_argument(
        "--no-state-probes",
        action="store_true",
        help="skip function-boundary state probes",
    )
    ap.add_argument("--skip-loopsynth", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="do not echo forge output")
    ap.add_argument(
        "--refine",
        type=int,
        default=10,
        help="safety bound on extra rounds of counterexample-guided fuzzing; refinement ends "
        "earlier, as soon as all candidates pass or no new counterexample appears",
    )
    ap.add_argument(
        "--deploy-config",
        default=None,
        help="JSON file with the compiler, EVM version, optimizer settings and constructor arguments",
    )
    ap.add_argument(
        "--foundry-dir",
        default=None,
        help="Foundry project to run in (default: artifacts/foundry_project)",
    )
    ap.add_argument("--rounds", type=int, default=25, help="rounds of the call-sequence test")
    ap.add_argument("--loopsynth-timeout", type=int, default=900)
    ap.add_argument(
        "--memory-limit-mb",
        type=int,
        default=0,
        help="stop symbolic execution and solving once the process holds this much memory (0: no limit)",
    )
    ap.add_argument(
        "--time-budget",
        type=int,
        default=0,
        help="seconds for the whole run; later rounds and LoopSynth are cut short to finish within it (0: no limit)",
    )
    ap.add_argument(
        "--legacy-auditor",
        action="store_true",
        help="verify with the loop-summary encoder instead of the path-aware source auditor",
    )
    ap.add_argument(
        "--solver-timeout",
        type=int,
        default=3000,
        help="milliseconds the solver may spend on one verification condition",
    )
    ap.add_argument(
        "--legacy-harness",
        action="store_true",
        help="also emit the template-based harness (assumes ERC20-like shapes)",
    )
    ap.add_argument(
        "--arithmetic",
        choices=("bv", "int"),
        default="bv",
        help="bv computes wraparound, signed overflow and bitwise operations on bit-vectors; "
        "int encodes them with integer ranges and modulo",
    )
    ap.add_argument(
        "--no-slicing",
        action="store_true",
        help="send every premise to the solver instead of the slice that matters to the goal",
    )
    ap.add_argument(
        "--ablate",
        action="append",
        default=[],
        choices=ABLATIONS,
        help="turn one module off for the ablation study; may be given more than once",
    )
    ap.add_argument(
        "--loopsynth-strategies",
        default="",
        help="comma-separated LoopSynth strategies to keep, for example "
        "variable_substitution,constraint_relaxation; all are kept by default",
    )
    args = ap.parse_args()
    if "loopsynth" in args.ablate:
        args.skip_loopsynth = True
    if "refinement" in args.ablate:
        args.refine = 0
    return args


class ModuleClock:
    """
    Wall-clock time spent in each module, for the per-module cost in Fig. 6.

    Time is charged to whichever module was started last, so the pipeline only
    marks where control passes from one module to the next.
    """

    MODULES = ("ast_analyzer", "testcrafter", "inference", "loopsynth", "auditor")

    def __init__(self) -> None:
        self.seconds: Dict[str, float] = {name: 0.0 for name in self.MODULES}
        self.current: Optional[str] = None
        self.since = time.perf_counter()
        self.began = self.since

    def start(self, module: Optional[str]) -> None:
        now = time.perf_counter()
        if self.current is not None:
            self.seconds[self.current] = self.seconds.get(self.current, 0.0) + now - self.since
        if module is not None and module != self.current:
            print(f"[T] {module} from {now - self.began:.0f}s", flush=True)
        self.current, self.since = module, now

    def stop(self) -> Dict[str, float]:
        self.start(None)
        return {name: round(value, 2) for name, value in self.seconds.items()}


def main() -> None:
    args = _parse_args()
    clock = ModuleClock()
    started_at = time.time()
    set_memory_limit(args.memory_limit_mb)
    if args.memory_limit_mb:
        watch_memory(args.memory_limit_mb)
    if args.time_budget:
        BUDGET["end"] = started_at + args.time_budget
        set_solver_deadline(started_at + args.time_budget - max(30, 0.1 * args.time_budget))
    strategies_kept = {s.strip() for s in args.loopsynth_strategies.split(",") if s.strip()}
    if args.ablate:
        print("[AB] Ablated: " + ", ".join(sorted(set(args.ablate))))
    contract_path = os.path.abspath(args.contract)

    project_root = os.path.abspath(".")
    ir_out_path = os.path.join(project_root, "outputs", "ir.json")
    config_path = os.path.join(project_root, "data", "config.json")
    settings = deployment_settings(args.deploy_config)
    extra_forge_args = forge_arguments(settings)
    foundry_project_dir = os.path.abspath(args.foundry_dir) if args.foundry_dir else os.path.join(
        project_root, "artifacts", "foundry_project"
    )
    problem = _foundry_project_problem(foundry_project_dir)
    if problem:
        print(f"[ERROR] {problem}")
        sys.exit(2)
    contract_import_path = f"src/{os.path.basename(contract_path)}"
    traces_out_path = os.path.join(project_root, "outputs", "foundry_traces.txt")

    postconds_json_path = os.path.join(project_root, "outputs", "postconditions.json")

    contract_base = os.path.splitext(os.path.basename(contract_path))[0]
    theory_sol_out_path = os.path.join(project_root, "outputs", f"T{contract_base}.sol")
    theory_info_out_path = os.path.join(project_root, "outputs", f"T{contract_base}.info")

    loopsynth_invariants_path = os.path.join(project_root, "outputs", "loopsynth_invariants.txt")

    os.makedirs(os.path.dirname(ir_out_path), exist_ok=True)
    os.makedirs(os.path.dirname(traces_out_path), exist_ok=True)

    if settings.get("evm_version"):
        os.environ["INVSOL_EVM_VERSION"] = str(settings["evm_version"])

    # 1) AST → intermediate representation
    clock.start("ast_analyzer")
    print(f"[AST] Analyzing {contract_path}")
    contract_base_name = os.path.splitext(os.path.basename(contract_path))[0]
    run_ast_pipeline(
        path=contract_path,
        out=ir_out_path,
        solc_path=solc_binary(settings["solc"]) if settings.get("solc") else None,
        validate=True,
        strict=False,
        dump_ast=None,
        main_contract=contract_base_name,
    )

    # 2) TestCrafter: build harness from IR
    clock.start("testcrafter")
    print("[TC] Loading IR model")
    cfg = load_config(config_path)
    cfg["foundry_project_dir"] = foundry_project_dir
    cfg["contract_import_path"] = contract_import_path

    model = load_contract_model(ir_out_path)
    model["name"] = contract_base
    model["pragma"] = read_pragma(contract_path)
    checked = checked_arithmetic(settings.get("solc") or model["pragma"])
    if not checked:
        print("[AU] Compiler before 0.8: arithmetic is modelled as wrapping")
    legacy_target = None
    pinned = str(settings.get("solc") or "")
    pinned_old = bool(re.match(r"^0\.(\d+)\.(\d+)", pinned)) and tuple(
        int(x) for x in re.match(r"^0\.(\d+)\.(\d+)", pinned).groups()
    ) < (8, 13)
    if needs_legacy_console(read_text(contract_path)) or pinned_old:
        legacy_target = _legacy_target(
            contract_path,
            contract_base,
            read_json(ir_out_path),
            solc_binary(settings["solc"]) if settings.get("solc") else None,
        )
        extra_forge_args = _without_compiler_pin(extra_forge_args)
        helpers = ", ".join(h.name for h in legacy_target.helpers) or "none"
        print(f"[TC] {model['pragma']} predates forge-std: the harness deploys the artifact (helpers: {helpers})")
    source_audit = None
    if not args.legacy_auditor:
        source_audit = _open_source_audit(
            contract_path, contract_base, checked, settings, args.solver_timeout, args.arithmetic, not args.no_slicing
        )
        if source_audit is not None:
            print("[SA] Path-aware source auditor ready")

    if args.legacy_harness:
        print("[TC] Generating template harness...")
        harness_path = generate_harness(model, cfg)
        print(f"[TC] Harness at: {harness_path}")

    # 3) Record the fuzzing plan derived from requires, loop guards and modifiers
    plans = plan_for_model(read_json(ir_out_path))
    write_text(
        os.path.join(project_root, "outputs", "fuzz_plans.json"),
        json.dumps([p.to_dict() for p in plans], indent=2),
    )
    gated = sum(1 for p in plans if p.caller_role)
    bounded = sum(1 for p in plans if p.bounds)
    print(f"[TC] Fuzz plans: {len(plans)} functions, {gated} access gated, {bounded} with bounds")

    loop_harness_src = generate_loop_harness(
        {**read_json(ir_out_path), "pragma": model["pragma"]},
        contract_name=contract_base,
        import_path=contract_import_path,
        deploy_args=settings.get("constructor_args") if args.deploy_config else None,
        legacy=legacy_target,
    )
    loop_harness_path = os.path.join(
        foundry_project_dir, "test", f"{contract_base}_LoopHarness.t.sol"
    )
    os.makedirs(os.path.dirname(loop_harness_path), exist_ok=True)
    _clear_stale_artifacts(foundry_project_dir, contract_base, contract_path)
    loop_harness_src = with_abi_v2(loop_harness_src, checked or legacy_target is not None)
    write_text(loop_harness_path, loop_harness_src)
    tests_emitted = loop_harness_src.count("function testFuzz_")
    print(f"[TC] Loop harness: {tests_emitted} tests -> {loop_harness_path}")

    sequence_path = os.path.join(foundry_project_dir, "test", f"{contract_base}_Sequence.t.sol")
    harness_pragma = settings.get("solc") or model["pragma"] or ">=0.7.0 <0.9.0"

    def build_sequence(skip=None):
        source, _ = generate_sequence_harness(
            read_json(ir_out_path),
            contract_name=contract_base,
            import_path=contract_import_path,
            pragma=harness_pragma,
            deploy_args=settings.get("constructor_args") if args.deploy_config else None,
            constructor_args=_plain_constructor_args(read_json(ir_out_path), alias="M"),
            rounds=args.rounds,
            skip=set(skip or ()),
            checked=checked,
            legacy=legacy_target,
        )
        return source

    sequence_src = build_sequence()
    write_text(sequence_path, sequence_src)
    print(f"[TC] Sequence harness: {sequence_src.count('function _call')} call helpers x {args.rounds} rounds -> {sequence_path}")

    # 4) Place the contract in the Foundry project, adding loop probes first
    foundry_src_dir = os.path.join(foundry_project_dir, "src")
    os.makedirs(foundry_src_dir, exist_ok=True)
    target_sol = os.path.join(foundry_src_dir, os.path.basename(contract_path))

    probe_levels = ["loops"] if not args.no_state_probes else []
    probe_levels += ["calls", "none"]

    def reduce_probes() -> bool:
        if not probe_levels:
            return False
        level = probe_levels.pop(0)
        if level == "none":
            shutil.copyfile(contract_path, target_sol)
        else:
            fewer, _ = instrument_all(
                read_text(contract_path), read_json(ir_out_path), state=False, loops=level == "loops"
            )
            write_text(target_sol, fewer)
        kept = {"loops": "loop and call probes only", "calls": "call probes only"}.get(level, "no probes")
        print(f"[IN] Stack too deep with probes; recompiling with {kept}")
        return True

    if args.no_instrument:
        shutil.copyfile(contract_path, target_sol)
        print("[IN] Loop instrumentation disabled")
    else:
        source = read_text(contract_path)
        probed, manifest = instrument_all(
            source,
            read_json(ir_out_path),
            state=not args.no_state_probes,
        )
        write_text(target_sol, probed)
        if needs_legacy_console(probed):
            write_text(os.path.join(foundry_src_dir, LEGACY_CONSOLE_FILE), legacy_console_source())
        write_text(
            os.path.join(project_root, "outputs", "loop_probes.json"),
            json.dumps(manifest["loops"], indent=2),
        )
        write_text(
            os.path.join(project_root, "outputs", "state_probes.json"),
            json.dumps(manifest["state"], indent=2),
        )
        print(
            f"[IN] Instrumented {len(manifest['loops'])} loops and "
            f"{len(manifest['state'])} function boundaries -> {target_sol}"
        )
        if manifest["dropped_state_edits"]:
            print(
                f"[IN] {manifest['dropped_state_edits']} state probes dropped "
                "where a loop rewrite covered the same span"
            )
        skipped = sum(p.get("skipped_returns", 0) for p in manifest["state"])
        if skipped:
            print(
                f"[IN] {skipped} returns left uninstrumented because they are "
                "the whole body of a brace-less branch"
            )

    # 5) Rounds of fuzzing, inference and verification
    audit_path = os.path.join(project_root, "outputs", "audit.json")
    seeds_path = os.path.join(project_root, "outputs", "seeds.json")
    rounds_path = os.path.join(project_root, "outputs", "refine_rounds.json")

    history: List[RoundSummary] = []
    violated: Dict[tuple, Dict] = {}
    seed_lines: List[str] = []
    seen_seeds: Set[tuple] = set()
    repairs = Repairs()
    relations = {}
    rounds_dir = os.path.join(project_root, "outputs", "rounds")
    best_round = None
    best_score = None

    round_artifacts = [
        os.path.join(project_root, "outputs", name)
        for name in (
            "relations.json",
            "postconditions.json",
            "loop_traces.json",
            "audit.json",
            "seeds.json",
            "foundry_traces.txt",
            "loopsynth_invariants.txt",
            "strategy_table.json",
            f"T{contract_base}.sol",
            f"T{contract_base}.info",
        )
    ]

    if args.refine and not z3_available():
        print("[RF] z3 is not installed, so no candidate can be refuted and no "
              "seed can be produced. Install it with: pip install z3-solver")

    if "testcrafter" in args.ablate:
        pruning = {"ok": True, "skipped": [], "ablated": True}
    else:
        pruning = prune_until_compiles(
            foundry_project_dir,
            extra_forge_args,
            sequence_path,
            build_sequence,
            loop_harness_path,
            reduce_probes=None if args.no_instrument else reduce_probes,
            via_ir=legacy_target is None,
        )
    write_text(os.path.join(project_root, "outputs", "harness_build.json"), json.dumps(pruning, indent=2))
    if pruning.get("skipped"):
        print(f"[TC] Dropped {len(pruning['skipped'])} call helpers that did not compile")
    if pruning.get("dropped_loop_harness"):
        print("[TC] Loop harness did not compile and was removed; the sequence harness runs alone")
    if not pruning.get("ok"):
        print("[TC] The generated tests do not compile; see outputs/harness_build.json")
        sys.exit(3)

    forge_env = _coverage_guided(foundry_project_dir)
    targets: Dict = {"functions": {}, "fields": [], "branches": []}
    refuted_before: Set = set()
    def remaining() -> Optional[float]:
        return None if not args.time_budget else args.time_budget - (time.time() - started_at)

    for round_index in range(args.refine + 1):
        left = remaining()
        if round_index > 0 and left is not None and left < 0.4 * args.time_budget:
            print(f"[RD] {left:.0f}s of the time budget left; stopping before round {round_index}")
            break
        print(f"[RD] Round {round_index}")

        if (seed_lines or targets["functions"]) and not pruning.get("dropped_loop_harness"):
            boosted = {
                name: args.fuzz_runs * min(1 + score, MAX_RUN_FACTOR)
                for name, score in targets["functions"].items()
            }
            seeded = inject_seed_tests(
                generate_loop_harness(
                    {**read_json(ir_out_path), "pragma": model["pragma"]},
                    contract_name=contract_base,
                    import_path=contract_import_path,
                    deploy_args=settings.get("constructor_args") if args.deploy_config else None,
                    fuzz_runs=boosted,
                    legacy=legacy_target,
                ),
                seed_lines,
            )
            _clear_stale_artifacts(foundry_project_dir, contract_base, contract_path)
            write_text(loop_harness_path, with_abi_v2(seeded, checked or legacy_target is not None))
            print(f"[RD] Harness carries {len(seed_lines)} seed lines")
            if boosted:
                print(
                    "[RD] Directed fuzzing: "
                    + ", ".join(
                        f"{k} (score {targets['functions'][k]}, {v} runs)" for k, v in sorted(boosted.items())
                    )
                )
                if targets["fields"]:
                    print("[RD]   storage fields marked: " + ", ".join(targets["fields"]))
                if targets["branches"]:
                    print(f"[RD]   branches marked: {len(targets['branches'])}")

        # 5) Run forge, streaming output under a timeout
        clock.start("testcrafter")
        print("[FX] Running forge test...")
        try:
            result = ForgeResult(0, "", 0.0, False, []) if "testcrafter" in args.ablate else run_forge_test(
                foundry_project_dir,
                verbosity=5,
                fuzz_runs=args.fuzz_runs,
                timeout=within_budget(args.timeout, 0.5, 60),
                quiet=args.quiet,
                # Probes make a contract larger than it was on chain, which can
                # push it past the 24 KB deployment limit.
                extra_args=extra_forge_args
                + ["--code-size-limit", "1000000"]
                + (["--fuzz-seed", str(args.fuzz_seed)] if args.fuzz_seed is not None else []),
                env=forge_env,
            )
        except FileNotFoundError as e:
            print(f"[ERROR] {e}")
            sys.exit(1)

        write_trace(result, traces_out_path)
        print("[FX] " + describe(result).replace("\n", "\n[FX] "))

        if result.timed_out:
            print(
                "[FX] The run was cut short, so traces are partial. "
                "Raise --timeout or lower --fuzz-runs."
            )

        # 6) Rebuild per-iteration loop state from the trace
        clock.start("inference")
        runs = parse_lines(result.output.splitlines())
        loop_summary = summarise(runs)
        write_text(
            os.path.join(project_root, "outputs", "loop_traces.json"),
            json.dumps(loop_summary, indent=2),
        )
        observed = len(loop_summary["loops"])
        print(f"[IN] Recovered {len(runs)} loop runs across {observed} distinct loops")

        # Dynamic Invariant Explorer: mine the function-boundary snapshots
        state_calls = parse_state_lines(result.output.splitlines())
        outcomes = call_outcomes(result.output.splitlines())
        write_text(
            os.path.join(project_root, "outputs", "state_traces.json"),
            json.dumps(summarise_state(state_calls), indent=2),
        )
        dynamic = [] if "mining" in args.ablate else explore_dynamic(state_calls, read_json(ir_out_path))
        write_text(
            os.path.join(project_root, "outputs", "dynamic_invariants.json"),
            json.dumps(
                {
                    "tally": tally_templates(dynamic),
                    "invariants": [d.to_dict() for d in dynamic],
                },
                indent=2,
            ),
        )
        print(
            f"[DE] {len(state_calls)} call snapshots, {len(dynamic)} dynamic invariants"
        )
        daikon_text = _run_daikon(
            _without_solidity_mining(state_calls) if "mining" in args.ablate else state_calls,
            contract_base,
            project_root,
        )
        for template, count in sorted(tally_templates(dynamic).items()):
            print(f"[DE]   {template:28s} {count}")
        if observed == 0 and not args.no_instrument:
            print(
                "[IN] No loop iterations were observed. The generated tests may be "
                "reverting before the loops execute."
            )

        # 7) Postcondition inference + export theory file (+ required .info)
        print("[PC] Running postcondition inference...")
        ir_json = read_json(ir_out_path)
        contract_ir = parse_ast_ir(ir_json)
        logs_text = read_text(traces_out_path)
        results = infer_all(contract_ir, logs_text)
        if "postconditions" in args.ablate:
            results = [InferenceResult(function=r.function) for r in results]

        # Array contents from the state probes are the only evidence for a
        # claim about every element, so they are passed alongside the loop
        # traces rather than inferred from them.
        relations = {} if "postconditions" in args.ablate else derive_for_contract(
            read_json(ir_out_path),
            observations_from_summary(loop_summary),
            element_values(state_calls),
        )
        write_text(
            os.path.join(project_root, "outputs", "relations.json"),
            json.dumps({fn: [r.to_dict() for r in rs] for fn, rs in relations.items()}, indent=2),
        )
        relation_count = sum(len(v) for v in relations.values())
        loop_scoped = sum(1 for rs in relations.values() for r in rs if r.scope == "loop")
        print(
            f"[PC] Relations: {relation_count} across {len(relations)} functions "
            f"({loop_scoped} loop-scoped)"
        )

        write_text(postconds_json_path, _results_as_json(results, pretty=True))

        print("[PC] Exporting LoopSynth theory (T*.sol)...")
        theory_sol_src = render_theory_sol(
            contract_ir, results, contract_name=contract_base, relations=relations
        )
        write_text(theory_sol_out_path, theory_sol_src)
        print(f"[PC] Wrote theory file → {theory_sol_out_path}")

        # ✅ REQUIRED CHANGE: write T<Contract>.info using render_theory_info()
        theory_info_src = render_theory_info(
            contract_ir, results, contract_name=contract_base, relations=relations
        )
        write_text(theory_info_out_path, theory_info_src)
        print(f"[PC] Wrote theory info file → {theory_info_out_path}")


        # Verify the candidates and turn refutations into seeds for the next round
        ir_for_audit = read_json(ir_out_path)
        relations_json = {
            fn: [r.to_dict() for r in rs] for fn, rs in relations.items()
        }
        from_templates: Set[str] = set()
        post_candidates: Dict[str, List[str]] = {}
        origins: Dict[tuple, str] = {}
        for found in dynamic:
            form = checkable_form(found.expr)
            if not form:
                continue
            if found.scope == "contract":
                from_templates.add(form)
            elif found.scope == "function" and found.function:
                post_candidates.setdefault(found.function, []).append(form)
                origins.setdefault((found.function, form), f"template:{found.template}")
        daikon_found = read_daikon(daikon_text, ir_for_audit, [c.to_dict() for c in state_calls]) if daikon_text else {"post": {}, "contract": []}
        from_daikon = set(daikon_found["contract"])
        for fn_name, exprs in (daikon_found["post"] or {}).items():
            for expr in exprs:
                post_candidates.setdefault(fn_name, []).append(expr)
                origins.setdefault((fn_name, expr), "daikon")
        mined = source_audit.mined() if source_audit is not None and "postconditions" not in args.ablate else None
        from_facts: Dict[str, str] = dict(mined.contract) if mined else {}
        if mined:
            for fn_name, exprs in mined.post.items():
                for expr, origin in exprs.items():
                    post_candidates.setdefault(fn_name, []).append(expr)
                    origins.setdefault((fn_name, expr), origin)
        if "postconditions" not in args.ablate:
            for fn_name, exprs in call_success_postconditions(outcomes).items():
                for expr in exprs:
                    post_candidates.setdefault(fn_name, []).append(expr)
                    origins.setdefault((fn_name, expr), "inference:trace")
        post_candidates = {fn: list(dict.fromkeys(exprs)) for fn, exprs in post_candidates.items()}
        if len(repairs):
            repairs.merge_post(post_candidates, origins)
        contract_level = sorted(from_templates | from_daikon | set(from_facts))
        pres: List = []
        if source_audit is not None:
            for expr in contract_level:
                labels = [name for name, group in (("template", from_templates), ("daikon", from_daikon)) if expr in group]
                if expr in from_facts:
                    labels.append(from_facts[expr])
                origins[("contract", expr)] = "+".join(labels)
            loop_candidates: Dict[str, List[Dict]] = repairs.merge_loop(relations_json)
            proposed: Dict[str, List[Dict]] = loop_candidates
            falsified: List[Dict] = []
            if not args.skip_loopsynth:
                clock.start("loopsynth")
                _write_contract_facts(project_root, contract_level)
                print("[LS] Running LoopSynth...")
                left = remaining()
                loopsynth_dir = run_loopsynth(
                    contract_base,
                    Path(theory_sol_out_path),
                    Path(contract_path),
                    ir_path=ir_out_path,
                    timeout=args.loopsynth_timeout if left is None else int(max(30, min(args.loopsynth_timeout, 0.25 * left))),
                )
                proposed = repairs.merge_loop(_loopsynth_candidates(relations_json, loopsynth_dir, strategies_kept))
                loop_candidates, falsified = drop_contradicted(proposed, loop_summary, _loops_of(ir_for_audit))
                print(
                    f"[LS] {len(falsified)} LoopSynth candidates contradicted by recorded loop states "
                    "were dropped before the solver"
                )
            clock.start("auditor")
            outcome = source_audit.run(ir_for_audit, loop_candidates, contract_level, post_candidates, origins)
            verdicts, posts, cross, pres = outcome["loops"], outcome["post"], outcome["contract"], outcome["pre"]
        else:
            clock.start("auditor")
            verdicts = audit_contract(ir_for_audit, relations_json, checked=checked)
            posts = audit_function_postconditions(ir_for_audit, post_candidates)
            cross = audit_contract_invariants(ir_for_audit, contract_level, checked=checked)
        report = {
            "summary": summarise_verdicts(verdicts),
            "verdicts": [v.to_dict() for v in verdicts],
            "auditor": "source" if source_audit is not None else "summary",
        }
        report["contract_sources"] = {
            expr: "+".join(
                [name for name, group in (("template", from_templates), ("daikon", from_daikon)) if expr in group]
                + ([from_facts[expr]] if expr in from_facts else [])
            )
            for expr in contract_level
        }
        report["function_post"] = [v.to_dict() for v in posts]
        report["function_pre"] = [v.to_dict() for v in pres]
        if source_audit is not None and not args.skip_loopsynth:
            report["strategies"] = _strategy_tally(proposed, verdicts, falsified)
            report["loopsynth_checked"] = True
        if pres:
            print(
                f"[PR] {len(pres)} require conditions checked as preconditions: "
                f"{sum(1 for v in pres if v.status == 'verified')} hold at entry"
            )
        if posts:
            print(
                f"[PO] {len(posts)} checks of Daikon postconditions: "
                f"{sum(1 for v in posts if v.status == 'verified')} verified"
            )
        if cross:
            report["cross_function"] = [v.to_dict() for v in cross]
            preserved = sum(1 for v in cross if v.status == "verified")
            checkable = {
                v.invariant for v in cross if v.status != "unsupported"
            }
            established = sorted(
                inv
                for inv in checkable
                if all(v.status == "verified" for v in cross if v.invariant == inv)
            )
            skipped = len(contract_level) - len(checkable)
            report["contract_invariants"] = established
            print(
                f"[XF] {len(checkable)} checkable of {len(contract_level)} "
                f"contract invariants: {preserved} function checks preserved, "
                f"{len(established)} hold contract-wide"
                + (f", {skipped} outside the fragment" if skipped else "")
            )

        # Written after the cross-function results are attached, or they would
        # not reach the file.
        write_text(audit_path, json.dumps(report, indent=2))
        for found in violated_candidates(ir_for_audit, report, Path(contract_path).read_bytes()):
            violated.setdefault(
                (found["scope"], found["loop_id"] or found["function"], found["expr"]),
                dict(found, round=round_index),
            )

        counts = report["summary"]["counts"]
        refutable = list(verdicts) + list(posts or []) + list(cross or [])
        refuted = sum(1 for v in refutable if v.status == VERDICT_REFUTED)
        refuted_keys = {(v.scope, v.loop_id, v.invariant) for v in refutable if v.status == VERDICT_REFUTED}
        newly_refuted = refuted_keys - refuted_before
        refuted_before |= refuted_keys
        print(
            f"[SA] Checked {report['summary']['checked']} invariants: "
            + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        )

        split_checked = [v for v in refutable if getattr(v, "origin", "") == REPAIR_ORIGIN]
        if split_checked:
            print(
                f"[RF] {sum(1 for v in split_checked if v.status == 'verified')} of {len(split_checked)} "
                "candidates split on a counterexample branch are verified"
            )
        new_repairs = 0
        if "repair" not in args.ablate and round_index < args.refine:
            repairs, new_repairs = repairs_from_verdicts(refutable, Path(contract_path).read_bytes(), repairs)
            if new_repairs:
                print(f"[RF] {new_repairs} refuted candidates split on the branch their counterexample took")
        verified_total = (
            counts.get("verified", 0)
            + sum(1 for v in (posts or []) if v.status == "verified")
            + sum(1 for v in (pres or []) if v.status == "verified")
            + len(report.get("contract_invariants") or [])
        )

        seeds = seeds_from_verdicts(ir_for_audit, refutable)
        priority = priority_functions(refutable, ir_for_audit)
        targets = fuzz_targets(refutable, ir_for_audit, Path(contract_path).read_bytes())
        write_text(
            seeds_path,
            json.dumps(
                {"seeds": [s.to_dict() for s in seeds], "priority": priority, "targets": targets},
                indent=2,
            ),
        )

        # Compare whole seeds, not individual lines. Two rounds that rediscover
        # the same failure render tests that share most of their text, and
        # dropping the shared lines would leave a fragment that cannot compile.
        fresh_seeds = [s for s in seeds if _seed_key(s) not in seen_seeds]
        for seed in fresh_seeds:
            seen_seeds.add(_seed_key(seed))
        fresh = render_seed_tests(
            fresh_seeds,
            ir_for_audit,
            round_index=round_index,
            call=(lambda fn, args: call_statement(fn, list(args), "", True)) if legacy_target else typed_call,
        )

        for seed in seeds:
            for request in seed.shape:
                print(
                    f"[RF] shape {request.symbol} = {request.target} via {request.var}"
                )
        print(f"[RF] {len(seeds)} seeds, {len(fresh_seeds)} not seen before")

        history.append(
            RoundSummary(
                round_index=round_index,
                checked=report["summary"]["checked"],
                verified=verified_total,
                refuted=refuted,
                new_seeds=len(fresh_seeds),
                priority=priority,
                new_counterexamples=len(newly_refuted),
                new_repairs=new_repairs,
            )
        )
        write_text(
            rounds_path, json.dumps([h.to_dict() for h in history], indent=2)
        )

        # A failing generated test (for example a loop test whose seeding
        # reverts) does not invalidate the traces the other tests recorded.
        usable = not result.timed_out and (observed > 0 or len(state_calls) > 0)
        score = (verified_total, observed)
        if usable and (best_score is None or score > best_score):
            best_score, best_round = score, round_index
        _snapshot_round(round_artifacts, rounds_dir, round_index)

        if not usable:
            print(
                f"[RD] Round {round_index} produced no usable traces "
                f"(forge exit {result.returncode}, {observed} loops observed). "
                "Refinement stops here rather than carrying a broken harness forward."
            )
            break

        if round_index == args.refine:
            break
        if has_converged(history):
            print("[RD] No further refinement is possible; stopping early")
            break

        seed_lines.extend(fresh)

    if best_round is not None:
        _restore_round(round_artifacts, rounds_dir, best_round)
        print(
            f"[RD] Keeping round {best_round} "
            f"({best_score[0]} verified, {best_score[1]} loops observed)"
        )
    else:
        print("[RD] No round produced usable traces")

    # 8) LoopSynth on the exported theory
    if args.skip_loopsynth:
        print("[LS] Skipped")
    elif source_audit is not None:
        print("[LS] LoopSynth ran inside every refinement round; its candidates are in the kept round")
    else:
        clock.start("loopsynth")
        print("[LS] Running LoopSynth...")
        _ = run_loopsynth(
            contract_base,
            Path(theory_sol_out_path),
            Path(contract_path),
            ir_path=ir_out_path,
            timeout=args.loopsynth_timeout,
        )

    # 9) The reported set: only what the solver verified
    clock.start("auditor")
    report_path = os.path.join(project_root, "outputs", "invariants.json")
    state_path = os.path.join(project_root, "outputs", "state_traces.json")
    audit_now = read_json(audit_path) if os.path.exists(audit_path) else {}
    relations_now = (
        read_json(os.path.join(project_root, "outputs", "relations.json"))
        if os.path.exists(os.path.join(project_root, "outputs", "relations.json"))
        else {}
    )
    report = final_report(
        read_json(ir_out_path),
        audit_now,
        relations_now,
        Path(project_root) / "outputs" / "loopsynth",
        Path(contract_path).read_bytes(),
        checked,
        solc=settings.get("solc") or "",
        calls=(read_json(state_path) or {}).get("observations") or [] if os.path.exists(state_path) else [],
    )
    for found in report.get("violations") or []:
        violated.setdefault((found["scope"], found["loop_id"] or found["function"], found["expr"]), found)
    report["violations"] = list(violated.values())
    report["counts"]["violations"] = len(violated)
    report["seconds"] = clock.stop()
    write_text(report_path, json.dumps(report, indent=2))
    counts = report["counts"]
    print(
        f"[OUT] {counts['reported']} verified invariants reported "
        f"({counts['loop']} loop, {counts['pre']} precondition, {counts['post']} postcondition, "
        f"{counts['contract']} contract) -> {report_path}"
    )
    for label, key in (("by class", "by_class"), ("by loop category", "by_loop_category")):
        if counts.get(key):
            print(f"[OUT]   {label}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts[key].items())))
    for found in report["violations"]:
        where = found["function"] or "contract"
        print(f"[violated] {where}: {found['expr']}   (fails {found['failed']}, {found['vulnerability']})")
    print("[TIME] " + ", ".join(f"{name} {value:.1f}s" for name, value in report["seconds"].items()))
    print(f"[DONE] Pipeline complete. Invariants → {report_path}")


if __name__ == "__main__":
    main()

