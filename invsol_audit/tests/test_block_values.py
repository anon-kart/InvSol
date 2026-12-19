from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.report import violations
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "blocks" / "ast_Blocks.json"
SOURCE = (FIXTURE.parent / "Blocks.sol").read_bytes()


def verifier(contract):
    return SourceVerifier(Program(load_units(str(FIXTURE))), contract, checked=False, timeout_ms=30000, arithmetic="int")


def statuses(found, prefix):
    return {v.status for v in found if v.invariant.startswith(prefix)}


def test_a_payment_decided_by_the_time_modulo_a_number_depends_on_the_block_time():
    found = verifier("Wheel").verify_block_values()
    assert statuses(found, "timefree") == {VERDICT_REFUTED}


def test_a_payment_after_a_deadline_does_not_count_as_decided_by_the_time():
    found = verifier("Vault").verify_block_values()
    assert statuses(found, "timefree") == {VERDICT_VERIFIED}
    assert statuses(found, "blockfree") == {VERDICT_VERIFIED}


def test_a_payment_decided_by_a_block_hash_depends_on_the_block_producer():
    found = verifier("Coin").verify_block_values()
    assert statuses(found, "blockfree") == {VERDICT_REFUTED}


def test_a_reward_the_owner_can_change_first_depends_on_the_order_of_calls():
    found = {(v.loop_id, v.invariant): v.status for v in verifier("Bounty").verify_order()}
    assert found[("claim::post", "orderfree(setReward)")] == VERDICT_REFUTED


def test_withdrawals_of_separate_balances_do_not_depend_on_their_order():
    found = {(v.loop_id, v.invariant): v.status for v in verifier("Vault").verify_order()}
    assert found[("withdraw::post", "orderfree(withdraw)")] == VERDICT_VERIFIED
    assert found[("withdraw::post", "orderfree(deposit)")] == VERDICT_VERIFIED


@pytest.mark.parametrize("invariant, kind", [
    ("timefree({offset})", "time manipulation"),
    ("blockfree({offset})", "bad randomness"),
    ("orderfree(setReward)", "front running"),
])
def test_block_and_order_checks_are_reported_under_their_vulnerability(invariant, kind):
    offset = SOURCE.index(b"msg.sender.transfer(reward)")
    audit = {"function_post": [{"loop_id": "claim::post", "invariant": invariant.format(offset=offset),
                                "status": "refuted", "origin": "fact:block-values", "detail": ""}]}
    found = violations({"contract": {"functions": []}}, audit, SOURCE)
    assert [(v["function"], v["vulnerability"]) for v in found] == [("claim", kind)]
