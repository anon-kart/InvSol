from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.solast import Program, load_units, units_from
from invsol_audit.verify import SourceVerifier

FIXTURES = Path(__file__).parent / "fixtures" / "paper"


def verifier(name):
    program = Program(load_units(str(FIXTURES / f"ast_{name}.json")))
    return SourceVerifier(program, name, timeout_ms=30000)


def loop_verdicts(name, function, items):
    relations = {function: [{"expr": expr, "scope": scope} for expr, scope in items]}
    return {v.invariant: v for v in verifier(name).verify_loops(relations)}


def test_compact_output_with_several_files_keeps_every_unit():
    text = (FIXTURES / "ast_CaseCStateConsistency.json").read_text()
    other = (FIXTURES / "ast_Fig2AssetTransfer.json").read_text()
    combined = "======= a.sol =======\n" + text + "\n======= b.sol =======\n" + other
    units = units_from(combined)
    assert [u["nodes"][-1]["name"] for u in units] == ["CaseCStateConsistency", "Fig2AssetTransfer"]


def test_require_inside_the_loop_body_makes_the_bound_inductive():
    found = loop_verdicts(
        "CaseDRarePathPayout",
        "distribute",
        [("total <= bal0", "loop"), ("i <= payees.length", "loop"), ("i >= old(i)", "loop")],
    )
    assert found["total <= bal0"].status == VERDICT_VERIFIED
    assert found["i <= payees.length"].status == VERDICT_VERIFIED
    assert found["i >= old(i)"].status == VERDICT_VERIFIED


def test_false_loop_candidates_are_not_verified():
    found = loop_verdicts(
        "CaseDRarePathPayout",
        "distribute",
        [("total <= 5", "loop"), ("i < payees.length", "loop")],
    )
    assert found["total <= 5"].status != VERDICT_VERIFIED
    assert found["i < payees.length"].status != VERDICT_VERIFIED


def test_iteration_counter_follows_the_index():
    found = loop_verdicts("CaseDRarePathPayout", "distribute", [("i == iterations - 1", "loop")])
    assert found["i == iterations - 1"].status == VERDICT_VERIFIED


def test_partial_sum_over_a_memory_array():
    relations = {
        "distribute": [
            {"expr": "total <= sum(shares)", "scope": "loop"},
            {"expr": "total <= sum(shares)", "scope": "post"},
            {"expr": "total == sum(shares)", "scope": "post"},
        ]
    }
    in_loop, at_exit, equal_at_exit = verifier("CaseBPrefixSum").verify_loops(relations)
    assert in_loop.status == VERDICT_VERIFIED
    assert at_exit.status == VERDICT_VERIFIED
    assert equal_at_exit.status != VERDICT_VERIFIED


def test_bound_that_depends_on_the_token_is_not_claimed():
    found = loop_verdicts("CaseBPrefixSum", "distribute", [("total <= balanceBefore", "loop")])
    assert found["total <= balanceBefore"].status != VERDICT_VERIFIED


def test_loop_with_nonlinear_body_keeps_its_index_bound():
    found = loop_verdicts("Fig1Distribute", "distribute", [("i <= payees.length", "loop")])
    assert found["i <= payees.length"].status == VERDICT_VERIFIED


def test_monotonic_balance_is_a_contract_invariant():
    found = {v.invariant: v for v in verifier("CaseCStateConsistency").verify_contract_invariants(
        ["balance >= old(balance)", "balance <= old(balance)"]
    )}
    assert found["balance >= old(balance)"].status == VERDICT_VERIFIED
    refuted = found["balance <= old(balance)"]
    assert refuted.status == VERDICT_REFUTED
    assert "amount" in refuted.counterexample


def test_share_total_is_established_and_preserved():
    found = {v.invariant: v for v in verifier("Fig1Distribute").verify_contract_invariants(
        ["totalShares <= 100", "sum(shares) == totalShares", "totalShares >= old(totalShares)", "totalShares <= 50"]
    )}
    assert found["totalShares <= 100"].status == VERDICT_VERIFIED
    assert found["sum(shares) == totalShares"].status == VERDICT_VERIFIED
    assert found["totalShares >= old(totalShares)"].status == VERDICT_VERIFIED
    assert found["totalShares <= 50"].status == VERDICT_REFUTED


def test_ownership_transfer_pre_and_postconditions():
    pre = {"transferOwnership": ["msg.sender == owner", "newOwner != address(0)"]}
    post = {"transferOwnership": ["owner == newOwner", "owner == msg.sender"]}
    found = {(v.loop_id, v.invariant): v for v in verifier("Fig2AssetTransfer").verify_function_conditions(pre, post)}
    assert found[("transferOwnership::pre", "msg.sender == owner")].status == VERDICT_VERIFIED
    assert found[("transferOwnership::pre", "newOwner != address(0)")].status == VERDICT_REFUTED
    assert found[("transferOwnership::post", "owner == newOwner")].status == VERDICT_VERIFIED
    assert found[("transferOwnership::post", "owner == msg.sender")].status == VERDICT_REFUTED


def test_duplicate_recipients_break_the_distinctness_property():
    text = "\\forall j : uint ; \\forall k : uint ; j < k && k < i ==> recipients[j] != recipients[k]"
    found = loop_verdicts("CaseADuplicatePayout", "distribute", [(text, "loop")])
    assert found[text].status != VERDICT_VERIFIED


def test_length_written_by_the_state_probe_is_read_as_the_array_length():
    found = loop_verdicts("CaseDRarePathPayout", "distribute", [("i <= payees_length", "loop")])
    assert found["i <= payees_length"].status == VERDICT_VERIFIED


def test_candidate_naming_a_variable_outside_the_loop_is_not_checked():
    check = verifier("CaseDRarePathPayout")
    relations = {"distribute": [{"expr": "j <= payees.length", "scope": "loop"},
                                {"expr": "i <= payees.length", "scope": "loop"}]}
    found = {v.invariant: v for v in check.verify_loops(relations)}
    assert "j <= payees.length" not in found
    assert found["i <= payees.length"].status == VERDICT_VERIFIED
    assert [(expr, names) for _, expr, names in check.out_of_scope] == [("j <= payees.length", ["j"])]


def test_one_false_candidate_does_not_hide_the_true_ones():
    found = loop_verdicts(
        "CaseDRarePathPayout",
        "distribute",
        [("total <= bal0", "loop"), ("i <= payees.length", "loop"), ("total == 0", "loop"), ("i == 0", "loop")],
    )
    assert found["total <= bal0"].status == VERDICT_VERIFIED
    assert found["i <= payees.length"].status == VERDICT_VERIFIED
    assert found["total == 0"].status != VERDICT_VERIFIED
    assert found["i == 0"].status != VERDICT_VERIFIED


def array_loops():
    program = Program(load_units(str(Path(__file__).parent / "fixtures" / "examples" / "ast_ArrayLoops.json")))
    return SourceVerifier(program, "ArrayLoops", timeout_ms=30000)


def test_loop_writing_elements_keeps_the_array_length():
    found = {v.invariant: v.status for v in array_loops().verify_contract_invariants(
        ["grid.length >= old(grid.length)", "numbers.length >= old(numbers.length)"])}
    assert found["grid.length >= old(grid.length)"] == VERDICT_VERIFIED
    assert found["numbers.length >= old(numbers.length)"] == VERDICT_REFUTED


def test_index_below_the_length_converts_to_a_non_negative_int():
    relations = {"firstAbove": [{"expr": "idx == entry(idx)", "scope": "loop"},
                                {"expr": "idx >= entry(idx)", "scope": "post"}]}
    found = {(v.scope, v.invariant): v for v in array_loops().verify_loops(relations)}
    assert found[("loop", "idx == entry(idx)")].status == VERDICT_VERIFIED
    assert found[("post", "idx >= entry(idx)")].status == VERDICT_VERIFIED


def bit_ops(**options):
    program = Program(load_units(str(Path(__file__).parent / "fixtures" / "examples" / "ast_BitOps.json")))
    return SourceVerifier(program, "BitOps", timeout_ms=30000, **options)


def test_bitvector_arithmetic_follows_the_evm():
    posts = {
        "tick": ["counter > old(counter)", "counter == old(counter) + 1 || counter == 0"],
        "lower": ["level == old(level) - d"],
        "clearLow": ["flags % 256 == 0", "flags <= old(flags)"],
        "setFlag": ["flags >= old(flags)"],
    }
    found = {v.invariant: v.status for v in bit_ops().verify_function_conditions({}, posts)}
    assert found == {
        "counter > old(counter)": VERDICT_REFUTED,
        "counter == old(counter) + 1 || counter == 0": VERDICT_VERIFIED,
        "level == old(level) - d": VERDICT_VERIFIED,
        "flags % 256 == 0": VERDICT_VERIFIED,
        "flags <= old(flags)": VERDICT_VERIFIED,
        "flags >= old(flags)": VERDICT_VERIFIED,
    }


def test_integer_mode_cannot_see_through_a_mask():
    found = {v.invariant: v.status for v in bit_ops(arithmetic="int").verify_function_conditions(
        {}, {"clearLow": ["flags % 256 == 0"]})}
    assert found["flags % 256 == 0"] != VERDICT_VERIFIED


def test_slicing_and_composition_give_the_same_verdicts():
    relations = {"distribute": [("total <= bal0", "loop"), ("i <= payees.length", "loop"), ("total == 0", "loop")]}
    def run(slicing):
        check = verifier("CaseDRarePathPayout")
        check.slicing = slicing
        items = {"distribute": [{"expr": e, "scope": s} for e, s in relations["distribute"]]}
        return {v.invariant: v.status for v in check.verify_loops(items)}
    assert run(True) == run(False)


def test_weakest_precondition_composes_backwards():
    import z3
    from invsol_audit.verify import weakest_precondition

    x, y = z3.Ints("x y")
    condition = weakest_precondition([x > 0, y == x + 1], y > 1)
    assert z3.eq(condition, z3.Implies(x > 0, z3.Implies(y == x + 1, y > 1)))
    solver = z3.Solver()
    solver.add(z3.Not(condition))
    assert solver.check() == z3.unsat


def test_slice_keeps_what_the_goal_depends_on():
    import z3

    a, b, c, d = z3.Ints("a b c d")
    check = verifier("CaseDRarePathPayout")
    kept, dropped = check.slice([a == b + 1, b > 3, c == d, d < 0], a > 4)
    assert [str(k) for k in kept] == ["a == b + 1", "b > 3"]
    assert [str(k) for k in dropped] == ["c == d", "d < 0"]


def test_counterexample_carries_the_path_predicates():
    check = verifier("CaseADuplicatePayout")
    check.source = (Path(__file__).parent / "fixtures" / "paper" / "CaseADuplicatePayout.sol").read_bytes()
    text = "\\forall j : uint ; \\forall k : uint ; j < k && k < i ==> recipients[j] != recipients[k]"
    found = check.verify_loops({"distribute": [{"expr": text, "scope": "loop"}]})[0]
    assert found.status == VERDICT_REFUTED
    assert "i < recipients.length is true" in found.counterexample["path_predicates"]
    assert found.counterexample["path_predicates"].startswith("line ")
