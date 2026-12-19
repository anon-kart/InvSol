from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.report import violations
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "solvency" / "ast_Solvency.json"
SOURCE = (FIXTURE.parent / "Solvency.sol").read_bytes()


def verifier(contract, arithmetic="bv"):
    return SourceVerifier(Program(load_units(str(FIXTURE))), contract, checked=False, timeout_ms=5000,
                          arithmetic=arithmetic)


def solvency(contract):
    check = verifier(contract)
    texts = check.solvency_candidates()
    return texts, check.verify_contract_invariants(texts)


def test_a_mapping_credited_with_msg_value_must_stay_covered_by_the_balance():
    texts, found = solvency("Bank")
    assert texts == ["sum(balances) <= this.balance"]
    assert [v.status for v in found] == [VERDICT_VERIFIED]


def test_a_refund_that_keeps_the_credit_breaks_solvency():
    _, found = solvency("Refunder")
    assert found[0].status == VERDICT_REFUTED
    assert found[0].detail == "not preserved by refund"


def test_paying_before_lowering_the_credit_breaks_solvency_at_the_call():
    _, found = solvency("Reentrant")
    assert found[0].status == VERDICT_REFUTED
    assert found[0].detail == "broken before an external call in withdraw"


def test_a_contract_created_in_the_constructor_cannot_change_its_creator():
    _, found = solvency("Logged")
    assert found[0].detail != "the constructor does not establish it"


def test_a_contract_without_credited_mapping_has_no_solvency_candidate():
    assert verifier("AirDrop").solvency_candidates() == []


def test_solvency_rows_are_reported_as_access_control_or_reentrancy():
    audit = {"cross_function": [
        {"loop_id": "contract", "invariant": "sum(balances) <= this.balance", "status": "refuted",
         "detail": "not preserved by refund"},
        {"loop_id": "contract", "invariant": "sum(credit) <= this.balance", "status": "refuted",
         "detail": "broken before an external call in withdraw"},
    ]}
    found = violations({"contract": {"functions": []}}, audit, SOURCE)
    assert [(v["broken_by"], v["vulnerability"]) for v in found] == [
        ("refund", "access control"), ("withdraw", "reentrancy")]


def test_an_ignored_call_in_a_loop_is_refuted_despite_a_hard_path():
    offset = SOURCE.index(b"token.call(")
    found = verifier("AirDrop").verify_function_conditions({}, {"transfer": [f"succeeded({offset})"]})
    assert [v.status for v in found] == [VERDICT_REFUTED]
