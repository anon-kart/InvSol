import re
from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_UNKNOWN, VERDICT_VERIFIED
from invsol_audit.mining import mine
from invsol_audit.solast import Program, units_from
from invsol_audit.symexec import assembly_effects
from invsol_audit.verify import ENTRY_BOUND, SourceVerifier, implication_condition

SOURCE = Path(__file__).parent / "fixtures" / "moves" / "Moves.sol"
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
            "sources": {"Moves.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def verifier(program):
    return SourceVerifier(program, "Moves", checked=True, timeout_ms=10000, arithmetic="int")


def test_the_condition_of_an_implication_is_found_at_the_top_level_only():
    assert implication_condition("old(amount == 0) ==> (pending == old(pending) + amount)") == "old(amount == 0)"
    assert implication_condition("msg.sender != to => balances[to] == old(balances[to]) + value") == "msg.sender != to"
    assert implication_condition("total >= old(total)") is None
    assert implication_condition("\\forall j : uint ; j < n ==> a[j] > 0") is None


def test_an_implication_whose_condition_never_holds_is_not_verified(program):
    vacuous = "old(amount == 0) ==> (pending == old(pending) - amount)"
    real = "old(amount > 5) ==> (pending == old(pending) + amount)"
    found = {v.invariant: v for v in verifier(program).verify_function_conditions({}, {"add": [vacuous, real]})}
    assert found[vacuous].status == VERDICT_UNKNOWN
    assert "never holds" in found[vacuous].detail
    assert found[real].status == VERDICT_VERIFIED


def test_a_settled_amount_is_proposed_as_a_move_and_a_reset(program):
    post = mine(program, "Moves", SOURCE.read_bytes()).post.get("settle", {})
    assert "total == old(total) + old(pending)" in post
    assert "pending == 0" in post
    candidates = ["total == old(total) + old(pending)", "total == old(total) - old(pending)", "pending == 0"]
    found = {v.invariant: v.status for v in verifier(program).verify_function_conditions({}, {"settle": candidates})}
    assert found["total == old(total) + old(pending)"] == VERDICT_VERIFIED
    assert found["pending == 0"] == VERDICT_VERIFIED
    assert found["total == old(total) - old(pending)"] == VERDICT_REFUTED


@pytest.mark.parametrize("arithmetic", ["int", "bv"])
def test_a_counter_that_could_wrap_only_from_a_huge_stored_value_holds_under_the_entry_bound(program, arithmetic):
    checker = SourceVerifier(program, "Counter", checked=True, timeout_ms=10000, arithmetic=arithmetic)
    found = {v.invariant: v for v in checker.verify_function_conditions({}, {"bump": ["count == old(count) + 1"]})}
    verdict = found["count == old(count) + 1"]
    if arithmetic == "int":
        assert verdict.status == VERDICT_VERIFIED
    assert verdict.status != VERDICT_REFUTED
    if verdict.status == VERDICT_VERIFIED:
        assert ENTRY_BOUND in verdict.assumptions


@pytest.mark.parametrize("arithmetic", ["int", "bv"])
def test_the_entry_bound_never_covers_a_wrap_an_argument_causes(program, arithmetic):
    checker = SourceVerifier(program, "Counter", checked=True, timeout_ms=10000, arithmetic=arithmetic)
    found = {v.invariant: v for v in checker.verify_function_conditions({}, {"add": ["total == old(total) + amount"]})}
    verdict = found["total == old(total) + amount"]
    assert ENTRY_BOUND not in verdict.assumptions
    if arithmetic == "int":
        assert verdict.status == VERDICT_REFUTED


def test_an_argument_checked_and_then_stored_gives_an_ordering_of_state(program):
    mined = mine(program, "Threshold", SOURCE.read_bytes())
    assert "threshold <= members" in mined.contract
    checker = SourceVerifier(program, "Threshold", checked=True, timeout_ms=10000, arithmetic="int")
    found = checker.verify_contract_invariants(["threshold <= members"])
    assert found[0].status == VERDICT_VERIFIED


def test_only_moves_the_code_makes_are_proposed(program):
    mined = mine(program, "Moves", SOURCE.read_bytes())
    assert not any(re.search(r"old\(\w+\) [+-] old\(", text) for text in mined.post.get("add", {}))
    assert "pending == old(pending) + old(total)" not in mined.post.get("settle", {})


def test_assembly_that_calls_out_is_an_external_call_and_one_that_writes_storage_is_not():
    assert assembly_effects({"operations": "{ sstore(0, 1) }"}) == (True, False)
    assert assembly_effects({"operations": "{ let ok := call(gas, t, 0, 0, 0, 0, 0) }"}) == (False, True)
    assert assembly_effects({"operations": "{ let ok := staticcall(gas, t, 0, 0, 0, 0) }"}) == (False, False)
    assert assembly_effects({"operations": "{ let ok := delegatecall(gas, t, 0, 0, 0, 0) }"}) == (True, False)


def test_an_assembly_call_is_checked_like_an_external_call(program):
    candidates = ["total == old(total) + old(pending)", "pending == 0"]
    checker = SourceVerifier(program, "AsmPay", checked=True, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v for v in checker.verify_function_conditions({}, {"settle": candidates})}
    assert found["total == old(total) + old(pending)"].status == VERDICT_VERIFIED
    assert found["pending == 0"].status == VERDICT_UNKNOWN
    assert "re-enter" in found["pending == 0"].detail


def test_a_function_behind_the_same_guard_is_not_re_entered(program):
    candidates = ["total == old(total) + old(pending)", "pending == 0"]
    checker = SourceVerifier(program, "GuardedPay", checked=True, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"settle": candidates})}
    assert found == {text: VERDICT_VERIFIED for text in candidates}


def test_a_value_built_from_the_block_time_and_unchanged_state_is_proposed_and_checked(program):
    mined = mine(program, "Rewards", SOURCE.read_bytes())
    post = mined.post.get("notify", {})
    assert {"updated == block.timestamp", "updated >= block.timestamp", "finish == block.timestamp + duration"} <= set(post)
    checker = SourceVerifier(program, "Rewards", checked=True, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"notify": sorted(post)})}
    assert found["finish == block.timestamp + duration"] == VERDICT_VERIFIED
    assert found["updated == block.timestamp"] == VERDICT_VERIFIED


def test_effects_are_followed_through_super_calls_overrides_and_modifiers(program):
    mined = mine(program, "SyncedVault", SOURCE.read_bytes())
    post = mined.post.get("deposit", {})
    assert "stored == old(stored) + assets" in post
    assert "stored == old(stored) + shares" in post
    checker = SourceVerifier(program, "SyncedVault", checked=True, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, {"deposit": ["stored == old(stored) + assets"]})}
    assert found["stored == old(stored) + assets"] == VERDICT_VERIFIED


def test_a_store_made_by_a_modifier_is_proposed_through_the_helpers_it_reads(program):
    mined = mine(program, "Accrual", SOURCE.read_bytes())
    expected = "updated == (block.timestamp < finish ? block.timestamp : finish)"
    assert expected in mined.post.get("stake", {})
    assert expected in mined.post.get("notify", {})
    checker = SourceVerifier(program, "Accrual", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"stake": [expected], "notify": [expected]})
    found = {v.loop_id: v.status for v in verdicts if v.invariant == expected}
    assert found == {"stake::post": VERDICT_VERIFIED, "notify::post": VERDICT_VERIFIED}


def test_a_view_function_beyond_the_inlining_depth_leaves_storage_as_it_was(program):
    checker = SourceVerifier(program, "Deep", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"put": ["stored == a", "factor == old(factor)"]})
    found = {v.invariant: v.status for v in verdicts if v.invariant in ("stored == a", "factor == old(factor)")}
    assert found == {"stored == a": VERDICT_VERIFIED, "factor == old(factor)": VERDICT_VERIFIED}


def test_functions_that_only_forward_to_another_are_not_tried_as_re_entries(program):
    checker = SourceVerifier(program, "Many", checked=True, timeout_ms=10000, arithmetic="int")
    names = sorted(str(fn.get("name")) for fn in checker.reentry_points())
    assert "bumpAll" not in names and "bumpTwo" not in names and "bump" in names
    assert len(names) == 11
    verdicts = checker.verify_function_conditions({}, {"bump": ["count == old(count)"]})
    found = {v.invariant: v.status for v in verdicts if v.invariant == "count == old(count)"}
    assert found == {"count == old(count)": VERDICT_VERIFIED}


def test_a_checked_bound_is_carried_to_the_state_after_the_call(program):
    mined = mine(program, "Sale", SOURCE.read_bytes())
    assert {"totalSupply() <= cap", "limited ==> totalSupply() <= limit"} <= set(mined.post.get("mint", {}))
    assert "totalSupply() <= cap" in mined.contract
    assert "allowance[msg.sender] == old(allowance[msg.sender]) - 1" in mined.post.get("claim", {})
    assert "buyers.length <= 3 + 1" in mined.post.get("join", {})
    checker = SourceVerifier(program, "Sale", checked=True, timeout_ms=10000, arithmetic="int")
    posts = {
        "mint": ["totalSupply() <= cap", "limited ==> totalSupply() <= limit"],
        "claim": ["allowance[msg.sender] == old(allowance[msg.sender]) - 1"],
        "join": ["buyers.length <= 3 + 1"],
    }
    verdicts = checker.verify_function_conditions({}, posts)
    wanted = {text for texts in posts.values() for text in texts}
    found = {v.invariant: v.status for v in verdicts if v.invariant in wanted}
    assert found == {text: VERDICT_VERIFIED for text in wanted}
    assert checker.verify_contract_invariants(["totalSupply() <= cap"])[0].status == VERDICT_VERIFIED


def test_a_check_made_inside_an_if_is_a_precondition_under_its_condition(program):
    checker = SourceVerifier(program, "Sale", checked=True, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert found.get("freeMint ==> msg.sender == owner") == VERDICT_VERIFIED
    assert "msg.sender == owner" not in found


def test_counters_of_a_loop_that_calls_out_keep_their_relation_to_the_pass_count(program):
    checker = SourceVerifier(program, "Batch", checked=True, timeout_ms=10000, arithmetic="int")
    posts = ["next == old(next) + quantity", "next <= cap"]
    verdicts = checker.verify_function_conditions({}, {"mint": posts})
    found = {v.invariant: v.status for v in verdicts if v.invariant in posts}
    assert found == {text: VERDICT_VERIFIED for text in posts}


def test_checks_on_returned_values_library_constants_and_decoded_structs(program):
    mined = mine(program, "Router", SOURCE.read_bytes())
    assert "amountOut >= params.amountOutMinimum" in mined.post.get("swap", {})
    checker = SourceVerifier(program, "Router", checked=True, timeout_ms=10000, arithmetic="int")
    posts = ["amountOut >= params.amountOutMinimum", "amountOut == params.amountIn + 56", "last == 1 || last == 56"]
    verdicts = checker.verify_function_conditions({}, {"swap": posts})
    found = {v.invariant: v.status for v in verdicts if v.invariant in posts}
    assert found == {text: VERDICT_VERIFIED for text in posts}
    pre = {v.invariant: v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get("block.timestamp <= params.deadline") == VERDICT_VERIFIED


def test_bytes_keys_and_byte_string_constants_can_be_executed(program):
    checker = SourceVerifier(program, "Orders", checked=True, timeout_ms=10000, arithmetic="int")
    for fn in checker.entry_points():
        if fn.get("name") in ("invalidate", "choose"):
            engine = checker.engine()
            assert engine.run_entry(checker._start(engine, fn, ()), fn) is not None
    expected = "kind == 455846542712823157032490755191672977083490845393909691195374399933495902208"
    verdicts = checker.verify_function_conditions({}, {"choose": [expected]})
    assert {v.invariant: v.status for v in verdicts if v.invariant == expected} == {expected: VERDICT_VERIFIED}


def test_assembly_on_a_struct_field_leaves_the_rest_of_the_struct(program):
    checker = SourceVerifier(program, "Paths", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"run": ["owner == msg.sender"]})
    found = {v.invariant: v.status for v in verdicts if v.invariant == "owner == msg.sender"}
    assert found == {"owner == msg.sender": VERDICT_VERIFIED}


def test_type_bound_constants_and_no_preconditions_on_returned_values(program):
    checker = SourceVerifier(program, "Cache", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"use": ["cached == DEFAULT", "out <= v"]})
    found = {v.invariant: v.status for v in verdicts if v.invariant in ("cached == DEFAULT", "out <= v")}
    assert found == {"cached == DEFAULT": VERDICT_VERIFIED, "out <= v": VERDICT_VERIFIED}
    pre = {v.invariant for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert "out <= v" not in pre


def test_a_check_on_the_last_element_of_a_returned_array_is_a_postcondition(program):
    expected = "amounts[amounts.length - 1] >= amountOutMin"
    assert expected in mine(program, "Swaps", SOURCE.read_bytes()).post.get("swap", {})
    checker = SourceVerifier(program, "Swaps", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"swap": [expected]})
    assert {v.invariant: v.status for v in verdicts if v.invariant == expected} == {expected: VERDICT_VERIFIED}


def test_stores_in_called_helpers_returned_state_and_small_helpers_written_out(program):
    post = mine(program, "Feed", SOURCE.read_bytes()).post
    assert {"_owner == address(0)", "lastGoodPrice == price"} <= set(post.get("setup", {}))
    assert "result == lastGoodPrice" in post.get("fetch", {})
    checker = SourceVerifier(program, "Feed", checked=True, timeout_ms=10000, arithmetic="int")
    wanted = {"setup": ["_owner == address(0)", "lastGoodPrice == price"], "fetch": ["result == lastGoodPrice"]}
    verdicts = checker.verify_function_conditions({}, wanted)
    texts = {t for ts in wanted.values() for t in ts}
    assert {v.invariant: v.status for v in verdicts if v.invariant in texts} == {t: VERDICT_VERIFIED for t in texts}
    pre = {v.invariant: v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get("msg.sender == _owner") == VERDICT_VERIFIED


def test_nested_stores_negated_checks_helpers_with_arguments_and_file_constants(program):
    post = mine(program, "Market", SOURCE.read_bytes()).post
    assert "accrualBlockNumber == block.number" in post.get("deposit", {})
    checker = SourceVerifier(program, "Market", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"deposit": ["accrualBlockNumber == block.number"]})
    assert [v.status for v in verdicts if v.invariant == "accrualBlockNumber == block.number"] == [VERDICT_VERIFIED]
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("withdraw::pre", "msg.sender == onBehalf || isAuthorized[onBehalf][msg.sender]")) == VERDICT_VERIFIED
    assert pre.get(("withdraw::pre", "lltv < UNIT_WAD")) == VERDICT_VERIFIED
    assert pre.get(("pause::pre", "msg.sender == governor || msg.sender == guardian")) == VERDICT_VERIFIED


def test_a_guard_held_by_an_internal_function_keeps_out_calls_that_pass_it_first(program):
    checker = SourceVerifier(program, "Vaulted", checked=True, timeout_ms=10000, arithmetic="int")
    posts = ["shares == old(shares) + amount", "accrued == block.number"]
    verdicts = checker.verify_function_conditions({}, {"mint": posts})
    found = {v.invariant: v.status for v in verdicts if v.invariant in posts}
    assert found == {text: VERDICT_VERIFIED for text in posts}


def test_a_store_after_a_sender_check_and_a_check_against_a_type_bound(program):
    posts = mine(program, "Admin", SOURCE.read_bytes()).post.get("accept", {})
    assert "admin == msg.sender" in posts and "pendingAdmin == payable(address(0))" in posts
    checker = SourceVerifier(program, "Admin", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"accept": ["admin == msg.sender", "pendingAdmin == payable(address(0))"]})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED, VERDICT_VERIFIED]
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("liquidate::pre", "repayAmount != type(uint).max")) == VERDICT_VERIFIED
    assert pre.get(("accept::pre", "msg.sender == pendingAdmin && msg.sender != address(0)")) == VERDICT_VERIFIED


def test_a_store_from_a_local_copy_of_the_same_value(program):
    expr = "minterAllowed[msg.sender] == old(minterAllowed[msg.sender]) - amount"
    assert expr in mine(program, "Minting", SOURCE.read_bytes()).post.get("mint", {})
    checker = SourceVerifier(program, "Minting", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"mint": [expr]})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED]


def test_conditions_of_calls_that_return_no_error(program):
    mined = mine(program, "Coded", SOURCE.read_bytes()).post
    assert {"admin == msg.sender", "pendingAdmin == address(0)"} <= set(mined.get("acceptAdmin", {}))
    assert "accrualBlockNumber == block.number" in mined.get("reduce", {})
    checker = SourceVerifier(program, "Coded", checked=True, timeout_ms=10000, arithmetic="int")
    posts = {
        "acceptAdmin": ["admin == msg.sender", "pendingAdmin == address(0)"],
        "setPendingAdmin": ["pendingAdmin == next"],
        "reduce": ["accrualBlockNumber == block.number", "reserves == old(reserves) - amount"],
    }
    verdicts = checker.verify_function_conditions({}, posts)
    assert {(v.loop_id, v.invariant): v.status for v in verdicts} == {
        (f"{name}::post", text): VERDICT_VERIFIED for name, texts in posts.items() for text in texts
    }
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("setPendingAdmin::pre", "msg.sender == admin")) == VERDICT_VERIFIED
    assert pre.get(("acceptAdmin::pre", "msg.sender == pendingAdmin && msg.sender != address(0)")) == VERDICT_VERIFIED
    assert pre.get(("reduce::pre", "amount <= reserves")) == VERDICT_VERIFIED


def test_checks_on_state_the_call_changed_first(program):
    assert "open == false" not in mine(program, "Coded", SOURCE.read_bytes()).post.get("take", {})
    checker = SourceVerifier(program, "Coded", checked=True, timeout_ms=10000, arithmetic="int")
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("take::pre", "amount <= reserves")) == VERDICT_VERIFIED
    assert ("take::pre", "accrualBlockNumber == block.number") not in pre


def test_a_bound_checked_by_an_error_return_is_a_contract_invariant(program):
    assert "factor <= MAX_FACTOR" in mine(program, "Coded", SOURCE.read_bytes()).contract
    checker = SourceVerifier(program, "Coded", checked=True, timeout_ms=10000, arithmetic="int")
    assert [v.status for v in checker.verify_contract_invariants(["factor <= MAX_FACTOR"])] == [VERDICT_VERIFIED]


def test_stores_into_two_fields_of_one_entry(program):
    posts = [
        "cooldowns[msg.sender].cooldownEnd == uint104(block.timestamp) + cooldownDuration",
        "cooldowns[msg.sender].underlyingAmount == old(cooldowns[msg.sender].underlyingAmount) + assets",
    ]
    mined = mine(program, "Cooldowns", SOURCE.read_bytes()).post.get("cooldown", {})
    assert set(posts) <= set(mined)
    checker = SourceVerifier(program, "Cooldowns", checked=True, timeout_ms=10000, arithmetic="int")
    assert [v.status for v in checker.verify_function_conditions({}, {"cooldown": posts})] == [VERDICT_VERIFIED] * 2


def test_a_constructor_that_reads_the_head_of_a_string(program):
    checker = SourceVerifier(program, "Short", checked=True, timeout_ms=10000, arithmetic="int")
    assert [v.status for v in checker.verify_contract_invariants(["count >= 1"])] == [VERDICT_VERIFIED]


def test_places_a_loop_sets_to_one_value(program):
    mined = mine(program, "Lists", SOURCE.read_bytes())
    expected = {
        "setApproved": "\\forall i: uint256; i < users.length ==> (approval || users[i] != msg.sender) ==> approved[users[i]] == approval",
        "lockdown": "\\forall i: uint256; i < spenders.length ==> allowanceOf[msg.sender][spenders[i]] == 0",
        "useAll": "\\forall i: uint256; i < ids.length ==> used[ids[i]] == true",
        "revokeAll": "\\forall i: uint256; i < pairs.length ==> grants[msg.sender][pairs[i].token][pairs[i].spender].amount == 0",
        "claimAll": "\\forall i: uint256; i < ids.length ==> claimed[ids[i]] == true",
    }
    for name, text in expected.items():
        assert text in mined.post.get(name, {})
    assert not any("forall" in text for text in mined.post.get("seed", {}))
    checker = SourceVerifier(program, "Lists", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {name: [text] for name, text in expected.items()})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 5


def test_fields_of_a_stored_struct_and_user_defined_value_types(program):
    mined = mine(program, "Records", SOURCE.read_bytes())
    fields = ["recordOf[key].valueHash == valueHash", "recordOf[key].updatedAt == block.timestamp", "recordOf[key].updatedBy == msg.sender"]
    assert set(fields) <= set(mined.post.get("setRecord", {}))
    assert set(fields) <= set(mined.post.get("setNamed", {}))
    assert not any("uri" in text for text in mined.post.get("setRecord", {}))
    checker = SourceVerifier(program, "Records", checked=True, timeout_ms=10000, arithmetic="int")
    kept = ["points[tip].hash == tipHash", "points[tip].at == block.timestamp"]
    assert set(kept) <= set(mined.post.get("advance", {}))
    verdicts = checker.verify_function_conditions({}, {"setNamed": fields, "pay": ["count == old(count)"], "advance": kept})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 6


def test_calls_to_virtual_functions_find_the_override(program):
    mined = mine(program, "Streams", SOURCE.read_bytes())
    posts = ["_streams[streamId].cancelable == false", "_streams[streamId].canceled == true"]
    assert set(posts) <= set(mined.post.get("cancel", {}))
    checker = SourceVerifier(program, "Streams", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"cancel": posts})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 2
    pre = {v.invariant: v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get("msg.sender == _streams[streamId].sender") == VERDICT_VERIFIED


def test_functions_are_checked_from_the_cheapest(program):
    checker = SourceVerifier(program, "Deep", checked=True, timeout_ms=10000, arithmetic="int")
    by_name = {fn.get("name"): fn for fn in program.functions(program.contract("Deep"))}
    sizes = [checker.function_size(by_name[name]) for name in ("d7", "d6", "d0", "put")]
    assert sizes == sorted(sizes) and len(set(sizes)) == 4
    assert checker.size_of("put") == sizes[-1]
    assert checker.size_of("missing") == 0


def test_a_constructor_that_encodes_a_call_and_decodes_an_array(program):
    checker = SourceVerifier(program, "Configured", checked=True, timeout_ms=10000, arithmetic="int")
    found = checker.verify_contract_invariants(["limit <= 1000", "assetDecimals >= 6"])
    assert [v.status for v in found] == [VERDICT_VERIFIED] * 2


def test_bounds_checked_by_revert_in_a_modifier_or_on_a_copy(program):
    mined = mine(program, "Capped", SOURCE.read_bytes())
    assert "minted <= MAX_SUPPLY" in mined.post.get("mint", {})
    assert "minted <= MAX_SUPPLY" in mined.contract
    bounds = ["history[msg.sender].amount <= 5", "nextId <= END_ID + 1"]
    assert set(bounds) <= set(mined.post.get("auction", {}))
    checker = SourceVerifier(program, "Capped", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"mint": ["minted <= MAX_SUPPLY"], "auction": bounds})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 3
    assert [v.status for v in checker.verify_contract_invariants(["minted <= MAX_SUPPLY"])] == [VERDICT_VERIFIED]


def test_the_check_of_a_public_function_called_inside(program):
    checker = SourceVerifier(program, "Registry", checked=True, timeout_ms=10000, arithmetic="int")
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("setRecord::pre", "records[node].owner == msg.sender")) == VERDICT_VERIFIED


def test_steps_written_with_add_and_sub_helpers(program):
    mined = mine(program, "Chief", SOURCE.read_bytes()).post
    lock = "deposits[msg.sender] == old(deposits[msg.sender]) + wad"
    free = "deposits[msg.sender] == old(deposits[msg.sender]) - wad"
    assert lock in mined.get("lock", {}) and free in mined.get("free", {})
    checker = SourceVerifier(program, "Chief", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"lock": [lock], "free": [free]})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 2


def test_a_delete_leaves_the_zero_of_the_type(program):
    posts = ["splits[split].newPotentialController == address(0)", "splits[split].controller == msg.sender"]
    assert set(posts) <= set(mine(program, "Control", SOURCE.read_bytes()).post.get("acceptControl", {}))
    checker = SourceVerifier(program, "Control", checked=True, timeout_ms=10000, arithmetic="int")
    assert [v.status for v in checker.verify_function_conditions({}, {"acceptControl": posts})] == [VERDICT_VERIFIED] * 2


def test_a_total_kept_by_internal_helpers_is_the_sum_of_the_balances(program):
    assert "sum(_balances) == _totalSupply" in mine(program, "Ledger", SOURCE.read_bytes()).contract
    checker = SourceVerifier(program, "Ledger", checked=True, timeout_ms=10000, arithmetic="int")
    assert [v.status for v in checker.verify_contract_invariants(["sum(_balances) == _totalSupply"])] == [VERDICT_VERIFIED]


def test_a_check_made_on_every_pass_of_a_loop(program):
    checker = SourceVerifier(program, "Splits", checked=True, timeout_ms=10000, arithmetic="int")
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    sorted_accounts = "\\forall i: uint256; i < accounts.length - 1 ==> accounts[i] < accounts[i + 1]"
    nonzero = "\\forall i: uint256; i < recipients.length ==> recipients[i] != address(0)"
    assert pre.get(("create::pre", sorted_accounts)) == VERDICT_VERIFIED
    assert pre.get(("send::pre", nonzero)) == VERDICT_VERIFIED
    for field in ("maxIn", "maxOut"):
        assert pre.get(("setCaps::pre", f"\\forall i: uint256; i < caps.length ==> caps[i].{field} <= 100")) == VERDICT_VERIFIED


def test_checked_values_that_are_stored_and_checks_in_a_library(program):
    mined = mine(program, "Settings", SOURCE.read_bytes()).post
    fees = ["fees.swapFee <= MAX_FEE", "buyA + buyB <= MAX_FEE"]
    counts = ["count[who] <= 100", "ids.length <= 500"]
    assert set(fees) <= set(mined.get("setFees", {}))
    assert set(counts) <= set(mined.get("enroll", {}))
    checker = SourceVerifier(program, "Settings", checked=True, timeout_ms=10000, arithmetic="int")
    verdicts = checker.verify_function_conditions({}, {"setFees": fees, "enroll": counts})
    assert [v.status for v in verdicts] == [VERDICT_VERIFIED] * 4
    pre = {(v.loop_id, v.invariant): v.status for v in checker.verify_entry_requires(SOURCE.read_bytes())}
    assert pre.get(("plan::pre", "amount > 0")) == VERDICT_VERIFIED
    assert pre.get(("plan::pre", "rate <= amount")) == VERDICT_VERIFIED
    mined_all = mine(program, "Settings", SOURCE.read_bytes())
    assert "buyA + buyB <= MAX_FEE" in mined_all.contract
    assert "queue.length <= MAX_QUEUE" in mined_all.post.get("setQueue", {})
    assert "count[who] <= 100" in mined_all.post.get("enrollVia", {})
    assert "pool.fee <= MAX_POOL_FEE" in mined_all.post.get("setPoolFee", {})
    later = checker.verify_function_conditions(
        {},
        {
            "enrollVia": ["count[who] <= 100"],
            "setPoolFee": ["pool.fee <= MAX_POOL_FEE", "pool.fee <= Pools.MAX_POOL_FEE"],
        },
    )
    assert [v.status for v in later] == [VERDICT_VERIFIED] * 3
