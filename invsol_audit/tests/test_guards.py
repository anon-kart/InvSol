from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit.auditor import VERDICT_VERIFIED
from invsol_audit.mining import mine
from invsol_audit.solast import Program, units_from
from invsol_audit.verify import SourceVerifier

SOURCE = Path(__file__).parent / "fixtures" / "guards" / "Guards.sol"
VERSION = "0.8.19"


@pytest.fixture(scope="module")
def program():
    try:
        solcx.install_solc(VERSION)
    except Exception:
        pass
    if VERSION not in [str(v) for v in solcx.get_installed_solc_versions()]:
        pytest.skip("solc 0.8.19 is not available")
    out = solcx.compile_standard(
        {
            "language": "Solidity",
            "sources": {"Guards.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def verifier(program, contract):
    return SourceVerifier(program, contract, checked=True, timeout_ms=10000, arithmetic="int")


def test_a_time_check_and_an_owner_check_in_a_helper_are_preconditions(program):
    found = {v.invariant: v.status for v in verifier(program, "Timed").verify_entry_requires(SOURCE.read_bytes())}
    assert found.get("block.timestamp > expiresAt") == VERDICT_VERIFIED
    assert found.get("owner == msg.sender") == VERDICT_VERIFIED


def test_a_memory_struct_assigned_on_one_branch_can_be_executed(program):
    found = verifier(program, "Merge").verify_contract_invariants(["total >= 0"])
    assert found[0].status == VERDICT_VERIFIED


def test_a_list_kept_with_a_membership_flag_has_distinct_listed_members(program):
    mined = mine(program, "Registry", SOURCE.read_bytes())
    membership = "\\forall j : uint ; j < members.length ==> isMember[members[j]]"
    assert membership in mined.contract
    assert "quorum >= 1" in mined.contract
    assert "members.length >= 1" in mined.contract
    candidates = [c for c in mined.contract if "members" in c or c == "quorum >= 1"]
    found = {v.invariant: v.status for v in verifier(program, "Registry").verify_contract_invariants(candidates)}
    assert found[membership] == VERDICT_VERIFIED
    assert found["quorum >= 1"] == VERDICT_VERIFIED
    assert found["members.length >= 1"] == VERDICT_VERIFIED


def test_removing_an_owner_with_a_scan_loop_keeps_the_list_consistent(program):
    mined = mine(program, "Owners", SOURCE.read_bytes())
    membership = "\\forall j : uint ; j < owners.length ==> isOwner[owners[j]]"
    distinct = [c for c in mined.contract if "owners[j] != owners[k]" in c]
    assert membership in mined.contract and distinct
    found = {v.invariant: v.status for v in verifier(program, "Owners").verify_contract_invariants([membership] + distinct)}
    assert found[membership] == VERDICT_VERIFIED
    assert found[distinct[0]] == VERDICT_VERIFIED


def test_a_checked_sum_and_a_field_update_through_a_pointer_are_proposed(program):
    mined = mine(program, "Auction", SOURCE.read_bytes())
    assert "totalBids <= totalForAuction" in mined.contract
    assert "tickets[index].approvals == old(tickets[index].approvals) + 1" in mined.post.get("approve", {})
    found = {v.invariant: v.status for v in verifier(program, "Auction").verify_contract_invariants(["totalBids <= totalForAuction"])}
    assert found["totalBids <= totalForAuction"] == VERDICT_VERIFIED


def test_an_invariant_the_loop_does_not_touch_survives_its_external_calls(program):
    found = verifier(program, "Refunds").verify_contract_invariants(["progress <= count"])
    assert found[0].status == VERDICT_VERIFIED


def test_a_role_check_reached_through_a_modifier_argument_is_a_precondition(program):
    found = {v.invariant: v.status for v in verifier(program, "Minter").verify_entry_requires(SOURCE.read_bytes())}
    assert found.get("hasRole(MINTER, msg.sender)") == VERDICT_VERIFIED


def test_a_constructor_chain_passing_arguments_down_can_be_executed(program):
    found = verifier(program, "Minter").verify_contract_invariants(["supply <= cap"])
    assert found[0].status == VERDICT_VERIFIED


def test_a_role_named_by_a_hashed_constant_is_a_precondition(program):
    found = {v.invariant: v.status for v in verifier(program, "Pauser").verify_entry_requires(SOURCE.read_bytes())}
    assert found.get("hasRole(PAUSER, msg.sender)") == VERDICT_VERIFIED


def test_checks_on_a_local_storage_pointer_are_stated_on_the_state_it_names(program):
    found = {v.invariant: v.status for v in verifier(program, "Deposits").verify_entry_requires(SOURCE.read_bytes())}
    assert found.get("!deposits[msg.sender][id].withdrawn") == VERDICT_VERIFIED
    assert found.get("block.timestamp >= deposits[msg.sender][id].endTime") == VERDICT_VERIFIED


def test_effects_made_through_an_internal_function_are_proposed(program):
    post = mine(program, "Ledger", SOURCE.read_bytes()).post.get("mint", {})
    assert "supply == old(supply) + amount" in post
    assert "balance[to] == old(balance[to]) + amount" in post


def test_a_function_with_try_and_catch_can_be_executed(program):
    found = verifier(program, "Feed").verify_contract_invariants(["lastGood >= 1"])
    assert found[0].status == VERDICT_VERIFIED


def test_moves_between_two_entries_and_nested_entries_are_proposed_and_verified(program):
    post = mine(program, "Tokens", SOURCE.read_bytes()).post
    moved = "msg.sender != to => balanceOf[msg.sender] == old(balanceOf[msg.sender]) - amount"
    spent = "allowance[from][msg.sender] == old(allowance[from][msg.sender]) - amount"
    assert moved in post.get("transfer", {})
    assert spent in post.get("transferFrom", {})
    checker = verifier(program, "Tokens")
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"transfer": [moved]})}
    assert found.get(moved) == VERDICT_VERIFIED
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"transferFrom": [spent]})}
    assert found.get(spent) == VERDICT_VERIFIED
    unguarded = "balanceOf[msg.sender] == old(balanceOf[msg.sender]) - amount"
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"transfer": [unguarded]})}
    assert found.get(unguarded) != VERDICT_VERIFIED
