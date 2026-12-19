from invsol_postcond.call_outcomes import call_success_postconditions


def test_a_call_seen_succeeding_gives_a_postcondition():
    found = call_success_postconditions({"pay": {12: [True, False]}, "drain": {40: [True]}})
    assert found == {"drain": ["succeeded(40)"], "pay": ["succeeded(12)"]}


def test_a_call_never_seen_succeeding_gives_none():
    assert call_success_postconditions({"pay": {12: [False, False]}, "idle": {}}) == {}
