from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "storage" / "ast_Storage.json"


def verdict(contract, invariant):
    program = Program(load_units(str(FIXTURE)))
    verifier = SourceVerifier(program, contract, checked=False, timeout_ms=30000, arithmetic="int")
    return verifier.verify_contract_invariants([invariant])[0]


def test_a_delegatecall_may_overwrite_state_no_function_writes():
    found = verdict("Forwarder", "owner == old(owner)")
    assert found.status == VERDICT_REFUTED
    assert found.counterexample["function"] == "forward"


def test_an_ordinary_call_cannot_change_state_no_function_writes():
    assert verdict("Caller", "owner == old(owner)").status == VERDICT_VERIFIED


def test_an_element_written_after_the_caller_sets_the_length_may_land_anywhere():
    found = verdict("Grow", "owner == old(owner)")
    assert found.status == VERDICT_REFUTED
    assert found.counterexample["function"] == "set"


def test_an_element_of_an_array_the_call_does_not_resize_stays_in_place():
    assert verdict("Bounded", "owner == old(owner)").status == VERDICT_VERIFIED


def test_destroying_without_any_sender_check_is_seen():
    found = verdict("Doomed", "destroyed() == false")
    assert found.status == VERDICT_REFUTED
    assert found.counterexample["function"] == "end"


def test_destroying_only_for_the_owner_keeps_the_rule():
    assert verdict("Guarded", "destroyed() ==> msg.sender == old(owner)").status == VERDICT_VERIFIED
