from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.report import violations
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "payments" / "ast_Payments.json"


def verifier(contract):
    return SourceVerifier(Program(load_units(str(FIXTURE))), contract, checked=False, timeout_ms=30000, arithmetic="int")


def verdicts(contract):
    return {v.loop_id: v for v in verifier(contract).verify_independence()}


def test_a_refund_the_last_leader_must_accept_lets_that_leader_stop_bidding():
    found = verdicts("Auction")["bid::post"]
    assert found.status == VERDICT_REFUTED
    assert found.invariant.startswith("independent(")


def test_a_refund_that_is_kept_for_later_when_it_fails_does_not_block():
    assert verdicts("PullAuction")["bid::post"].status == VERDICT_VERIFIED


def test_one_payee_that_refuses_stops_a_loop_paying_everyone():
    assert verdicts("Refunds")["refundAll::post"].status == VERDICT_REFUTED


def test_payments_to_the_caller_or_to_a_checked_role_are_not_checked():
    assert verifier("Owned").blocking_sites() == {}


def test_a_receiver_that_can_stop_a_function_is_reported_as_denial_of_service():
    source = (FIXTURE.parent / "Payments.sol").read_bytes()
    offset = source.index(b"leader.send(best)")
    audit = {"function_post": [{"loop_id": "bid::post", "invariant": f"independent({offset})", "status": "refuted",
                                "origin": "fact:liveness", "detail": "the function completes only if this call succeeds"}]}
    found = violations({"contract": {"functions": []}}, audit, source)
    assert [(v["function"], v["vulnerability"], v["line"]) for v in found] == [("bid", "denial of service", 10)]


def test_an_array_that_grows_past_one_call_is_reported_as_denial_of_service():
    audit = {"cross_function": [{"loop_id": "contract", "invariant": "payees.length <= 1600", "status": "refuted",
                                 "origin": "template", "detail": "not preserved by join"}]}
    found = violations({"contract": {"functions": []}}, audit, b"")
    assert [(v["broken_by"], v["vulnerability"]) for v in found] == [("join", "denial of service")]


def test_a_check_is_run_again_with_quantified_invariants_only_when_unsettled():
    from invsol_audit.auditor import Verdict
    from invsol_audit.verify import _settled

    seen = []

    def check(given):
        seen.append(list(given))
        status = "unknown" if len(given) == 1 else VERDICT_REFUTED
        return [Verdict(loop_id="f::post", invariant="independent(1)", status=status, detail="")]

    found = _settled(["x <= 1", "\\forall j : uint ; j < n ==> a[j] > 0"], check)
    assert seen == [["x <= 1"], ["x <= 1", "\\forall j : uint ; j < n ==> a[j] > 0"]]
    assert [v.status for v in found] == [VERDICT_REFUTED]
