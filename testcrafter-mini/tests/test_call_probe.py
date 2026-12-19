from testcrafter.instrument.call_probe import build_edits
from testcrafter.instrument.combined import instrument
from testcrafter.instrument.loop_probe import Edit, apply_edits
from testcrafter.instrument.state_trace import call_outcomes, parse_lines

SOURCE = (
    "pragma solidity ^0.4.24;\n"
    "contract W {\n"
    "    function pay(address to) public {\n"
    "        to.call.value(1)();\n"
    "    }\n"
    "}\n"
)


def ir_for(source, result="bool"):
    call_start = source.index("to.call")
    call_end = source.index(";", call_start)
    body = source.index("{", source.index("function pay"))
    end = source.index("}", body) + 1
    site = {"src": f"{call_start}:{call_end - call_start}:0", "call_src": f"{call_start}:{call_end - call_start}:0",
            "kind": "call", "result": result}
    return {
        "contract": {
            "name": "W",
            "functions": [{"name": "pay", "visibility": "public", "mutability": "nonpayable", "params": [],
                           "body_src": f"{body}:{end - body}:0", "return_srcs": [], "unchecked_calls": [site]}],
            "state": {"variables": []},
        }
    }, call_start


def test_the_ignored_flag_is_logged_without_a_new_local():
    ir, offset = ir_for(SOURCE)
    out = apply_edits(SOURCE, build_edits(SOURCE, ir)[0])
    assert f'console.log("[INVSOL] CALLOK pay {offset}", to.call.value(1)());' in out
    assert "__invsol_ok_" not in out
    assert out.count("to.call.value(1)()") == 1


def test_a_pair_result_from_solidity_0_5_is_destructured():
    source = SOURCE.replace("^0.4.24", "^0.5.0").replace("to.call.value(1)()", 'to.call.value(1)("")')
    ir, offset = ir_for(source, result="tuple")
    out = apply_edits(source, build_edits(source, ir)[0])
    assert f'(bool __invsol_ok_{offset}, ) = to.call.value(1)("");' in out


def test_combined_instrumentation_reports_the_call_probe():
    ir, offset = ir_for(SOURCE)
    out, manifest = instrument(SOURCE, ir, loops=False, state=False)
    assert manifest["calls"] == [{"function": "pay", "offset": offset, "kind": "call"}]
    assert "InvSolConsole.sol" in out


def test_an_insertion_at_the_start_of_a_rewrite_goes_in_front_of_it():
    out = apply_edits("abcdef", [Edit(2, 2, "XY"), Edit(2, 0, "-")])
    assert out == "ab-XYef"


def test_outcomes_are_attached_to_the_completed_call():
    lines = [
        "[INVSOL] STATE_ENTER pay",
        "[INVSOL] CALLOK pay 77 true",
        "[INVSOL] STATE_EXIT pay",
        "[INVSOL] STATE_ENTER pay",
        "[INVSOL] CALLOK pay 77 false",
    ]
    calls = parse_lines(lines)
    assert len(calls) == 1
    assert calls[0].pre.outcomes == {77: [True]}


def test_outcomes_are_read_without_boundary_markers():
    lines = [
        "  console::log(\"[INVSOL] CALLOK pay 77\", true)",
        "[INVSOL] CALLOK pay 77 false",
        "[INVSOL] CALLOK refund 90 true",
    ]
    assert call_outcomes(lines) == {"pay": {77: [False]}, "refund": {90: [True]}}
