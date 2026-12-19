import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from terms import decode, encode, split_comparison, substitute_globals


def test_aggregate_terms_round_trip():
    text = "sumShares <= sum(shares) && n == old(payees.length) + entry(m[k])"
    assert "(" not in encode(text).replace("&&", "")
    assert decode(encode(text)) == text


def test_split_respects_brackets_and_rejects_compound_formulas():
    assert split_comparison("(a[i] + 1) <= f(x, y)") == ("a[i] + 1", "<=", "f(x, y)")
    assert split_comparison("a < b && b < c") is None
    assert split_comparison("a < b < c") is None


def test_local_value_inherits_the_global_bound():
    relations = ["sumShares <= sum(shares)", "0 <= i"]
    facts = ["sum(shares) == totalShares", "totalShares <= 100"]
    assert substitute_globals(relations, facts) == ["sumShares <= totalShares", "sumShares <= 100"]


def test_equality_is_relaxed_in_both_directions():
    found = substitute_globals(["paid == sum(balances)"], ["sum(balances) == supply"])
    assert found == ["paid <= supply", "paid >= supply"]


def test_nothing_is_proposed_without_facts():
    assert substitute_globals(["total <= sum(share)"], []) == []


def test_loop_indices_come_from_guard_and_update():
    from terms import loop_indices

    posts = ["0 <= i;", "Guard((i < payees.length));", "Update((i++));", "Guard((j < n))"]
    assert loop_indices(posts) == ["i", "j"]


def test_integer_quantifier_is_instantiated_at_the_loop_counter():
    from terms import instantiate_quantifiers

    fact = "\\forall j : uint ; j < payees.length ==> shares[payees[j]] > 0"
    assert instantiate_quantifiers([fact, "i <= n"], ["i"]) == [
        "i < payees.length ==> shares[payees[i]] > 0"
    ]


def test_nested_quantifier_needs_distinct_counters():
    from terms import instantiate_quantifiers

    fact = (
        "\\forall j : uint ; \\forall k : uint ; "
        "j < a.length && k < a.length && j != k ==> a[j] != a[k]"
    )
    assert instantiate_quantifiers([fact], ["i"]) == []
    assert "i < a.length && j < a.length && i != j ==> a[i] != a[j]" in instantiate_quantifiers([fact], ["i", "j"])


def test_address_quantifier_is_instantiated_at_elements_read_by_the_loop():
    from terms import element_terms, instantiate_quantifiers

    elements = element_terms(["shares[payees[i]] > 0"], ["i"])
    assert elements == ["payees[i]"]
    fact = "\\forall k : address ; balances[k] <= totalSupply"
    assert instantiate_quantifiers([fact], ["i"], elements) == ["balances[payees[i]] <= totalSupply"]
    assert instantiate_quantifiers([fact], ["i"]) == []


def test_bounds_moved_by_a_constant_against_a_symbol_are_dropped():
    from terms import drop_shifted

    found = drop_shifted(["x <= total", "x <= total + 1", "i <= n", "i < n + 1", "sumSoFar <= 100", "sumSoFar <= 105", "y <= z + 1"])
    assert found == ["x <= total", "i <= n", "sumSoFar <= 100", "sumSoFar <= 105", "y <= z + 1"]
