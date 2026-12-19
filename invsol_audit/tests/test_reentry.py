from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import REENTRY_DETAIL, VERDICT_REFUTED, VERDICT_UNKNOWN, VERDICT_VERIFIED
from invsol_audit.report import overwrites, violations
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier, readable_reentries

FIXTURE = Path(__file__).parent / "fixtures" / "reentry" / "ast_Reentry.json"
SOURCE = (Path(__file__).parent / "fixtures" / "reentry" / "Reentry.sol").read_bytes()
FALLS = "balances[msg.sender] <= old(balances[msg.sender])"


def verdicts(post):
    program = Program(load_units(str(FIXTURE)))
    verifier = SourceVerifier(program, "Reentry", checked=False, timeout_ms=30000, arithmetic="int")
    return {(v.loop_id.split("::")[0], v.invariant): v for v in verifier.verify_function_conditions({}, post)}


def test_an_update_after_the_call_is_broken_by_calling_back_into_a_withdrawal():
    found = verdicts({"withdraw": [FALLS]})[("withdraw", FALLS)]
    assert found.status == VERDICT_REFUTED
    assert REENTRY_DETAIL in found.detail
    assert found.counterexample["re-entered"] in ("withdraw", "withdrawFirst")


def test_an_update_before_the_call_survives_re_entry():
    found = verdicts({"withdrawFirst": [FALLS]})[("withdrawFirst", FALLS)]
    assert found.status == VERDICT_VERIFIED


def test_state_the_function_never_writes_is_not_blamed_on_re_entry():
    found = verdicts({"withdraw": ["limit == old(limit)"]})[("withdraw", "limit == old(limit)")]
    assert found.status == VERDICT_UNKNOWN
    assert "re-enters" in found.detail


def test_only_the_arguments_of_the_chosen_function_are_shown():
    shown = readable_reentries({
        "re-entry 1 (0 = none, 1 = setLimit, 2 = withdraw)": "2",
        "re-entry 1 into setLimit: value": "7",
        "re-entry 1 into withdraw: amount": "1",
        "amount": "3",
    })
    assert shown == {"re-entry 1": "withdraw", "re-entry 1 into withdraw: amount": "1", "amount": "3"}


def test_a_re_entry_refutation_is_reported_whatever_proposed_it():
    audit = {"function_post": [{"loop_id": "withdraw::post", "invariant": FALLS, "status": "refuted",
                                "origin": "daikon", "detail": f"{REENTRY_DETAIL} during an external call in withdraw"}]}
    found = violations({"contract": {"functions": []}}, audit, SOURCE)
    assert [(v["function"], v["vulnerability"]) for v in found] == [("withdraw", "reentrancy")]


def test_a_setter_is_not_reported_for_breaking_a_monotonic_relation():
    start = SOURCE.index(b"{", SOURCE.index(b"function setLimit"))
    end = SOURCE.index(b"}", start) + 1
    ir = {"contract": {"functions": [{"name": "setLimit", "body_src": f"{start}:{end - start}:0"}]}}
    assert overwrites(ir, SOURCE, "setLimit", "limit")
    audit = {"cross_function": [{"loop_id": "contract", "invariant": "limit >= old(limit)", "status": "refuted",
                                 "origin": "template", "detail": "not preserved by setLimit"}]}
    assert violations(ir, audit, SOURCE) == []


def test_a_template_claim_about_re_entry_is_not_reported_when_it_fails_without_it():
    audit = {"function_post": [{"loop_id": "deposit::post", "invariant": "balances[msg.sender] >= old(balances[msg.sender])",
                                "status": "refuted", "origin": "template:ReentrancyGuardedState",
                                "detail": "a call can return without it"}]}
    assert violations({"contract": {"functions": []}}, audit, SOURCE) == []
