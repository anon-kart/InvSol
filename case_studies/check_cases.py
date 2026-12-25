from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "invsol_audit"))

from invsol_audit.source_audit import SourceAudit

CASES = [
    {
        "path": "case_study_B/CaseBPrefixSum.sol",
        "loops": {"distribute": ["total <= balanceBefore", "total <= sum(shares)"]},
    },
    {
        "path": "case_study_B/CaseBPrefixSumGuarded.sol",
        "loops": {"distribute": ["total <= balanceBefore", "total <= sum(shares)"]},
    },
    {
        "path": "case_study_C/CaseCStateConsistency.sol",
        "contract": ["balance >= old(balance)"],
        "post": {"update": ["balance == old(balance) + amount"]},
    },
    {
        "path": "case_study_D/CaseDRarePathPayout.sol",
        "loops": {"distribute": ["total <= bal0", "total <= sum(share)"]},
    },
]


def show(verdict) -> None:
    print(f"  [{verdict.status}] {verdict.loop_id}: {verdict.invariant}")
    if verdict.status == "verified":
        return
    if verdict.detail:
        print(f"      {verdict.detail}")
    for name, value in (verdict.counterexample or {}).items():
        print(f"      {name} = {value}")


def main() -> int:
    for case in CASES:
        path = Path(__file__).resolve().parent / case["path"]
        print(path.name)
        audit = SourceAudit.open(str(path), path.stem, timeout_ms=30000)
        if audit is None:
            return 1
        loops = {
            name: [{"expr": text, "scope": "loop"} for text in texts]
            for name, texts in case.get("loops", {}).items()
        }
        if loops:
            for verdict in audit.verifier().verify_loops(loops):
                show(verdict)
        if case.get("contract"):
            for verdict in audit.verifier().verify_contract_invariants(case["contract"]):
                show(verdict)
        if case.get("post"):
            for verdict in audit.verifier().verify_function_conditions({}, case["post"]):
                show(verdict)
        for verdict in audit.verifier().verify_entry_requires(audit.source):
            show(verdict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
