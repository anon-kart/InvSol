from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_VERIFIED
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "legacy" / "ast_Legacy.json"


def verdicts(post, arithmetic="bv"):
    program = Program(load_units(str(FIXTURE)))
    verifier = SourceVerifier(program, "Legacy", checked=False, timeout_ms=30000, arithmetic=arithmetic)
    return {(v.loop_id.split("::")[0], v.invariant): v for v in verifier.verify_function_conditions({}, post)}


def test_throw_ends_the_path():
    found = verdicts({"guarded": ["last != 0"]})
    assert found[("guarded", "last != 0")].status == VERDICT_VERIFIED


def test_var_declares_a_storage_pointer():
    found = verdicts({"remember": ["holders[msg.sender].amount == a"]})
    assert found[("remember", "holders[msg.sender].amount == a")].status == VERDICT_VERIFIED


def test_array_length_can_be_assigned_and_wraps_below_zero():
    found = verdicts({"clear": ["codes.length == 0"], "pop": ["codes.length < old(codes.length)"]})
    assert found[("clear", "codes.length == 0")].status == VERDICT_VERIFIED
    assert found[("pop", "codes.length < old(codes.length)")].status == VERDICT_REFUTED


def test_enum_member_read_through_its_type():
    found = verdicts({"close": ["stage == 1"]})
    assert found[("close", "stage == 1")].status == VERDICT_VERIFIED


def test_blockhash_of_a_block_older_than_256_is_zero():
    found = verdicts({"stale": ["oldHash == 0"]}, arithmetic="int")
    assert found[("stale", "oldHash == 0")].status == VERDICT_VERIFIED


@pytest.mark.parametrize("function", ["digest", "withdraw", "ping", "sweep", "gasLeft", "kill"])
def test_legacy_constructs_execute(function):
    found = verdicts({function: ["true"]})
    assert found[(function, "true")].status == VERDICT_VERIFIED


def test_assembly_that_writes_storage_may_change_any_state_variable():
    found = verdicts({"poke": ["owner == old(owner)"]})
    assert found[("poke", "owner == old(owner)")].status == VERDICT_REFUTED


def test_overflow_left_unknown_in_bit_vectors_is_settled_in_integers():
    from invsol_audit.source_audit import SourceAudit

    program = Program(load_units(str(FIXTURE)))
    audit = SourceAudit(program, "Legacy", (FIXTURE.parent / "Legacy.sol").read_bytes(), checked=False, timeout_ms=3000)
    outcome = audit.run({}, {}, [], {"bump": ["last >= old(last)"]})
    verdict = outcome["post"][0]
    assert verdict.status == VERDICT_REFUTED


def call_offset(function, member):
    program = Program(load_units(str(FIXTURE)))
    fn = next(f for f in program.functions(program.contract("Legacy")) if f.get("name") == function)
    from invsol_audit.solast import walk

    for node in walk(fn):
        if node.get("nodeType") == "MemberAccess" and node.get("memberName") == member:
            calls = [n for n in walk(fn) if n.get("nodeType") == "FunctionCall"]
            outer = max((c for c in calls if int(c["src"].split(":")[0]) <= int(node["src"].split(":")[0])),
                        key=lambda c: int(c["src"].split(":")[1]))
            return int(outer["src"].split(":")[0])
    raise AssertionError(member)


def test_an_ignored_call_result_can_be_false_when_the_function_returns():
    offset = call_offset("fire", "call")
    found = verdicts({"fire": [f"succeeded({offset})"]})
    assert found[("fire", f"succeeded({offset})")].status == VERDICT_REFUTED


def test_a_call_that_is_never_reached_counts_as_succeeded():
    offset = call_offset("fire", "call")
    found = verdicts({"guarded": [f"succeeded({offset})"]})
    assert found[("guarded", f"succeeded({offset})")].status == VERDICT_VERIFIED


def test_a_send_inside_a_loop_may_have_failed_after_the_loop():
    offset = call_offset("refundAll", "send")
    found = verdicts({"refundAll": [f"succeeded({offset})"]})
    assert found[("refundAll", f"succeeded({offset})")].status == VERDICT_REFUTED
