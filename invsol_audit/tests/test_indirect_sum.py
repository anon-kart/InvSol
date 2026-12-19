from invsol_audit.auditor import check_invariant
from invsol_audit.encode import build_loop_model


def loop(source, base, container, index=None):
    fact_source = {"expr": source, "base": base, "container": container}
    if index is not None:
        fact_source["index"] = index
    return {
        "loop_id": "C.f#loop0",
        "bounds": {"index": "i", "lower": "0", "upper": "n"},
        "body_summary": {
            "indices": ["i"],
            "accumulator_facts": [{"var": "s", "op": "+=", "kind": "sum", "source": fact_source}],
        },
    }


class TestPartialSums:
    def test_direct_traversal_bounds_the_partial_sum(self):
        model = build_loop_model(loop("values[i]", "values", "array", "i"))
        assert check_invariant(model, "s <= sum(values)").status == "verified"

    def test_index_is_read_from_the_expression_when_missing(self):
        model = build_loop_model(loop("values[i]", "values", "array"))
        assert check_invariant(model, "s <= sum(values)").status == "verified"

    def test_lookup_through_a_key_array_is_not_verified(self):
        # deposits[depositors[i]] visits one entry twice when the key array
        # repeats an address, so the partial sum can exceed the total.
        model = build_loop_model(loop("deposits[depositors[i]]", "deposits", "mapping", "depositors[i]"))
        assert check_invariant(model, "s <= sum(deposits)").status != "verified"
