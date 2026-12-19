from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.report import violations
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "wrap" / "ast_Wrap.json"
SOURCE = (Path(__file__).parent / "fixtures" / "wrap" / "Wrap.sol").read_bytes()


def by_function():
    program = Program(load_units(str(FIXTURE)))
    verifier = SourceVerifier(program, "Wrap", checked=False, timeout_ms=30000)
    found = {}
    for verdict in verifier.verify_wraparound():
        found.setdefault(verdict.loop_id.split("::")[0], []).append(verdict)
    return found


def statuses(found, name):
    return sorted(v.status for v in found.get(name, []))


def test_an_argument_can_wrap_an_unchecked_addition():
    found = by_function()
    assert statuses(found, "run") == [VERDICT_REFUTED]
    assert found["run"][0].invariant == f"nowrap({SOURCE.index(b'count += input')})"


def test_a_wrap_that_reverts_is_not_counted():
    assert statuses(by_function(), "safeRun") == [VERDICT_VERIFIED]


def test_ether_amounts_and_stored_balances_stay_within_realistic_bounds():
    found = by_function()
    assert set(statuses(found, "deposit")) == {VERDICT_VERIFIED}
    assert set(statuses(found, "transfer")) == {VERDICT_VERIFIED}


def test_a_wrap_is_reported_as_arithmetic_at_its_line():
    offset = SOURCE.index(b"count += input")
    audit = {"function_post": [{"loop_id": "run::post", "invariant": f"nowrap({offset})", "status": "refuted",
                                "origin": "fact:arithmetic", "detail": "a run can wrap here and still return normally"}]}
    found = violations({"contract": {"functions": []}}, audit, SOURCE)
    assert [(v["function"], v["vulnerability"], v["line"]) for v in found] == [("run", "arithmetic", 8)]
