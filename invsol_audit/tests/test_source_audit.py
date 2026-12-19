from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_VERIFIED
from invsol_audit.solast import Program, load_units
from invsol_audit.source_audit import SourceAudit
from invsol_audit.verify import SourceVerifier

FIXTURES = Path(__file__).parent / "fixtures" / "paper"


def program(name):
    return Program(load_units(str(FIXTURES / f"ast_{name}.json")))


def source(name):
    return (FIXTURES / f"{name}.sol").read_bytes()


def preconditions(name):
    found = SourceVerifier(program(name), name).verify_entry_requires(source(name))
    return {(v.loop_id, v.invariant): v.status for v in found}


def test_owner_check_is_reported_in_source_form():
    found = preconditions("Fig2AssetTransfer")
    assert found == {("transferOwnership::pre", "msg.sender == owner"): VERDICT_VERIFIED}


def test_every_entry_check_of_add_payee_holds_at_entry():
    found = preconditions("Fig1Distribute")
    assert found[("addPayee::pre", "payee != address(0)")] == VERDICT_VERIFIED
    assert found[("addPayee::pre", "shares[payee] == 0")] == VERDICT_VERIFIED
    assert found[("addPayee::pre", "share > 0")] == VERDICT_VERIFIED
    assert found[("addPayee::pre", "totalShares + share <= 100")] == VERDICT_VERIFIED


def test_check_on_a_local_inside_the_loop_is_not_a_precondition():
    found = preconditions("CaseDRarePathPayout")
    assert found[("distribute::pre", "active")] == VERDICT_VERIFIED
    assert ("distribute::pre", "total <= bal0") not in found


def test_full_run_reports_loop_contract_and_exit_results_with_origins():
    name = "CaseDRarePathPayout"
    audit = SourceAudit(program(name), name, source(name))
    loops = {
        "distribute": [
            {"expr": "total <= bal0", "scope": "loop", "origin": "loopsynth:variable_substitution"},
            {"expr": "i <= payees.length", "scope": "loop", "origin": "inference"},
            {"expr": "total <= bal0", "scope": "post", "origin": "inference"},
        ]
    }
    outcome = audit.run({}, loops, [], {})
    by_key = {(v.scope, v.invariant): v for v in outcome["loops"]}
    assert by_key[("loop", "total <= bal0")].status == VERDICT_VERIFIED
    assert by_key[("loop", "total <= bal0")].origin == "loopsynth:variable_substitution"
    assert by_key[("post", "total <= bal0")].status == VERDICT_VERIFIED
    assert any(v.invariant == "active" and v.status == VERDICT_VERIFIED for v in outcome["pre"])


def test_contract_invariants_feed_the_second_loop_pass():
    name = "Fig1Distribute"
    audit = SourceAudit(program(name), name, source(name))
    outcome = audit.run({}, {"distribute": [{"expr": "i <= payees.length", "scope": "loop"}]},
                        ["totalShares <= 100", "sum(shares) == totalShares"], {})
    assert {v.invariant for v in outcome["contract"] if v.status == VERDICT_VERIFIED} == {
        "totalShares <= 100",
        "sum(shares) == totalShares",
    }
    assert [v.status for v in outcome["loops"]] == [VERDICT_VERIFIED]


def test_registry_invariants_hold_for_add_payee():
    name = "Fig1Distribute"
    distinct = (
        "\\forall j : uint ; \\forall k : uint ; "
        "j < payees.length && k < payees.length && j != k ==> payees[j] != payees[k]"
    )
    filled = "\\forall j : uint ; j < payees.length ==> shares[payees[j]] > 0"
    found = {v.invariant: v.status for v in SourceVerifier(program(name), name).verify_contract_invariants([distinct, filled])}
    assert found == {distinct: VERDICT_VERIFIED, filled: VERDICT_VERIFIED}


def test_distinct_payees_bound_the_running_share_total():
    name = "Fig1Distribute"
    audit = SourceAudit(program(name), name, source(name))
    contract = sorted(audit.mined().contract)
    outcome = audit.run({}, {"distribute": [{"expr": "sumShares <= sum(shares)", "scope": "loop"}]}, contract, {})
    assert [v.status for v in outcome["loops"]] == [VERDICT_VERIFIED]


def test_mined_postconditions_are_verified_with_their_origin():
    name = "Fig2AssetTransfer"
    audit = SourceAudit(program(name), name, source(name))
    posts = {fn: list(d) for fn, d in audit.mined().post.items()}
    origins = {(fn, e): o for fn, d in audit.mined().post.items() for e, o in d.items()}
    outcome = audit.run({}, {}, [], posts, origins)
    assert [(v.invariant, v.status, v.origin) for v in outcome["post"]] == [
        ("owner == newOwner", VERDICT_VERIFIED, "fact:assignment")
    ]
