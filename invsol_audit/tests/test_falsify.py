from invsol_audit.falsify import contradicted, drop_contradicted, loop_samples

SUMMARY = {
    "loops": [
        {
            "loop_id": "C.f#loop0",
            "samples": [
                {
                    "entry": {"total": "0"},
                    "iterations": [
                        {"index": 1, "values": {"i": "0", "total": "0", "payees.length": "2"}},
                        {"index": 2, "values": {"i": "1", "total": "5", "payees.length": "2"}},
                    ],
                    "exit": {"i": "2", "total": "9"},
                }
            ],
        }
    ]
}


def test_head_states_carry_the_iteration_counter():
    heads, exits = loop_samples(SUMMARY)["C.f#loop0"]
    assert [h["iterations"] for h in heads] == [1, 2]
    assert exits == [{"i": "2", "total": "9"}]


def test_a_recorded_state_refutes_a_false_bound():
    heads, _ = loop_samples(SUMMARY)["C.f#loop0"]
    assert contradicted("total <= 3", heads)
    assert not contradicted("i <= payees.length", heads)
    assert not contradicted("i == iterations - 1", heads)


def test_terms_the_trace_cannot_evaluate_are_kept():
    heads, _ = loop_samples(SUMMARY)["C.f#loop0"]
    assert not contradicted("total <= sum(shares)", heads)
    assert not contradicted("total <= bal0", heads)


def test_only_loopsynth_candidates_are_screened_and_each_loop_is_kept_apart():
    candidates = {
        "f": [
            {"expr": "total <= 3", "scope": "loop", "loop_id": "", "origin": "loopsynth:boundary_adjustment"},
            {"expr": "i <= payees.length", "scope": "loop", "loop_id": "", "origin": "loopsynth:constraint_relaxation"},
            {"expr": "total <= 3", "scope": "loop", "loop_id": "C.f#loop0", "origin": "inference:trace"},
            {"expr": "total <= 8", "scope": "post", "loop_id": "", "origin": "loopsynth:variable_substitution"},
        ]
    }
    kept, dropped = drop_contradicted(candidates, SUMMARY, {"f": ["C.f#loop0", "C.f#loop1"]})
    survivors = {(c["expr"], c["loop_id"], c["origin"]) for c in kept["f"]}
    assert ("total <= 3", "C.f#loop1", "loopsynth:boundary_adjustment") in survivors
    assert ("total <= 3", "C.f#loop0", "loopsynth:boundary_adjustment") not in survivors
    assert ("total <= 3", "C.f#loop0", "inference:trace") in survivors
    assert ("i <= payees.length", "C.f#loop0", "loopsynth:constraint_relaxation") in survivors
    assert {(d["expr"], d["loop_id"]) for d in dropped} == {("total <= 3", "C.f#loop0"), ("total <= 8", "C.f#loop0")}
