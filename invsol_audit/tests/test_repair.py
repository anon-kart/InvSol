import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from invsol_audit.refine import RoundSummary, has_converged
from invsol_audit.repair import ORIGIN, Repairs, branch_conditions, repairs_from_verdicts, split_on, strip_old

SOURCE = b"""contract C {
    modifier onlyOwner { if (msg.sender == owner) _; }
    function withdraw(uint256 amount) external {
        require(balances[msg.sender] >= amount);
        if (amount > freeLimit) {
            fee = amount / 100;
        }
        for (uint256 i = 0; i < n; i++) {
            if (skip[i]) { continue; }
        }
        if (msg.value > 0.25 ether) { x = 1; }
    }
}
"""

FIXTURE = Path(__file__).parent / "fixtures" / "repair" / "FeeVault.sol"
FRAME = "feesCollected == old(feesCollected)"
SPLIT = "!(old(amount > freeLimit)) ==> (feesCollected == old(feesCollected))"


def refuted(loop_id, invariant, predicates, scope="post"):
    return SimpleNamespace(
        loop_id=loop_id,
        scope=scope,
        invariant=invariant,
        status="refuted",
        counterexample={"path_predicates": predicates},
    )


def test_only_if_conditions_are_taken_from_the_path():
    predicates = (
        "line 4: balances[msg.sender] >= amount is true ; line 5: amount > freeLimit is true ; "
        "line 8: i < n is true ; line 11: msg.value > 0.25 ether is false"
    )
    assert branch_conditions(predicates, SOURCE) == [("amount > freeLimit", True)]


def test_conditions_in_modifiers_are_found():
    assert branch_conditions("line 2: msg.sender == owner is false", SOURCE) == [("msg.sender == owner", False)]


def test_a_postcondition_is_kept_for_the_side_the_counterexample_avoided():
    assert split_on(FRAME, "amount > freeLimit", True, at_entry=True) == SPLIT
    assert (
        split_on("owner == newOwner", "msg.sender == owner", False, at_entry=True)
        == "old(msg.sender == owner) ==> (owner == newOwner)"
    )


def test_a_loop_invariant_reads_its_condition_at_the_loop_head():
    assert split_on("total <= cap", "skip[i]", True, at_entry=False) == "!((skip[i])) ==> (total <= cap)"


def test_splits_that_restate_their_condition_or_a_call_outcome_are_not_made():
    assert split_on("msg.sender == old(owner)", "msg.sender == owner", False, at_entry=True) is None
    assert split_on("owner == msg.sender", "msg.sender == owner", False, at_entry=True) is None
    assert split_on("succeeded(713)", "owner == msg.sender", False, at_entry=True) is None
    assert split_on("a ==> b", "c", True, at_entry=True) is None


def test_strip_old_removes_nested_wrappers():
    assert strip_old("old(a[old(b)]) == c") == "a[b] == c"
    assert strip_old("bold(x)") == "bold(x)"


def test_repairs_are_collected_once_and_merged_into_the_next_round():
    verdicts = [
        refuted("withdraw::post", FRAME, "line 5: amount > freeLimit is true"),
        refuted("withdraw::post", FRAME, "line 5: amount > freeLimit is true"),
        refuted("C.withdraw#loop0", "total <= cap", "line 9: skip[i] is true", scope="loop"),
        refuted("withdraw::post", "x == 1", "line 4: balances[msg.sender] >= amount is false"),
    ]
    repairs, added = repairs_from_verdicts(verdicts, SOURCE)
    assert added == 2
    assert repairs.post == {"withdraw": {SPLIT: ORIGIN}}
    assert repairs.loop["withdraw"][0]["loop_id"] == "C.withdraw#loop0"
    _, again = repairs_from_verdicts(verdicts, SOURCE, repairs)
    assert again == 0

    posts, origins = {"withdraw": [FRAME]}, {}
    assert repairs.merge_post(posts, origins) == 1
    assert posts["withdraw"] == [FRAME, SPLIT]
    assert origins[("withdraw", SPLIT)] == ORIGIN
    loops = repairs.merge_loop({"withdraw": [{"expr": "i <= n", "scope": "loop", "loop_id": "C.withdraw#loop0"}]})
    assert [c["expr"] for c in loops["withdraw"]] == ["i <= n", "!((skip[i])) ==> (total <= cap)"]


def test_refinement_continues_while_rewritten_candidates_wait_to_be_checked():
    waiting = RoundSummary(round_index=0, checked=5, verified=3, refuted=2, new_seeds=0, new_repairs=1)
    assert not has_converged([waiting])
    done = RoundSummary(round_index=1, checked=6, verified=4, refuted=2, new_seeds=0, new_repairs=0)
    assert has_converged([waiting, done])


def test_empty_repairs_change_nothing():
    repairs = Repairs()
    posts = {"f": ["a == b"]}
    assert repairs.merge_post(posts, {}) == 0
    assert posts == {"f": ["a == b"]}


@pytest.mark.skipif(shutil.which("solc") is None, reason="solc is not installed")
def test_the_split_frame_condition_of_a_fee_tier_is_proved():
    pytest.importorskip("z3")
    from invsol_audit.solast import Program, compile_units
    from invsol_audit.verify import SourceVerifier

    source = FIXTURE.read_bytes()
    verifier = SourceVerifier(Program(compile_units(str(FIXTURE))), "FeeVault", checked=True, timeout_ms=30000)
    verifier.source = source
    first = {v.invariant: v for v in verifier.verify_function_conditions({}, {"withdraw": [FRAME]})}
    assert first[FRAME].status == "refuted"
    assert "amount > freeLimit is true" in first[FRAME].counterexample["path_predicates"]

    repairs, added = repairs_from_verdicts(list(first.values()), source)
    assert added == 1 and SPLIT in repairs.post["withdraw"]

    second = {v.invariant: v for v in verifier.verify_function_conditions({}, {"withdraw": [SPLIT]})}
    assert second[SPLIT].status == "verified"


def test_negation_is_read_by_the_invariant_parser():
    from invsol_audit.expr import Not, parse_expression

    parsed = parse_expression("!(old(amount > freeLimit)) => (feesCollected == old(feesCollected))")
    assert isinstance(parsed.left, Not)
