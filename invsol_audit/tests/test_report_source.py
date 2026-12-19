from pathlib import Path

from invsol_audit.report import final_report


def test_source_verdicts_keep_their_origin_and_scope(tmp_path):
    ir = {
        "contract": {
            "name": "C",
            "functions": [
                {"name": "f", "visibility": "public", "src": "0:10:0",
                 "loops": [{"loop_id": "C.f#loop0", "src": "0:5:0"}]}
            ],
        }
    }
    audit = {
        "auditor": "source",
        "loopsynth_checked": True,
        "strategies": {"variable_substitution": {"candidates": 2, "verified": 1}},
        "verdicts": [
            {"loop_id": "C.f#loop0", "invariant": "total <= bal0", "status": "verified",
             "scope": "loop", "origin": "loopsynth:variable_substitution"},
            {"loop_id": "C.f#loop0", "invariant": "total == sum(xs)", "status": "verified",
             "scope": "post", "origin": "inference"},
        ],
        "function_pre": [
            {"loop_id": "f::pre", "invariant": "msg.sender == owner", "status": "verified", "origin": "require"},
            {"loop_id": "f::pre", "invariant": "x > 1", "status": "refuted", "origin": "require"},
        ],
    }
    relations = {"f": [{"expr": "total == sum(xs)", "scope": "post", "origin": "fact"},
                       {"expr": "total == 7", "scope": "post", "origin": "fact"}]}
    report = final_report(ir, audit, relations, tmp_path, b"x" * 20, True)
    rows = {(r["scope"], r["expr"]): r["source"] for r in report["reported"]}
    assert rows == {
        ("loop", "total <= bal0"): "loopsynth:variable_substitution",
        ("post", "total == sum(xs)"): "inference",
        ("pre", "msg.sender == owner"): "require",
    }
    assert report["strategies"]["variable_substitution"] == {"candidates": 2, "verified": 1}
    assert [u["expr"] for u in report["unchecked_postconditions"]] == ["total == 7"]


def test_implication_between_type_facts_is_type_implied():
    from invsol_audit.report import type_implied
    import pytest

    pytest.importorskip("z3")
    assert type_implied("(i >= 0) ==> (total >= 0)")
    assert not type_implied("(i >= 1) ==> (total >= 1)")


def test_invariant_classes_follow_table_vi():
    from invsol_audit.report import invariant_class

    assert invariant_class("msg.sender == owner") == "security"
    assert invariant_class("state == State.CREATED") == "security"
    assert invariant_class("owner == old(owner)") == "state"
    assert invariant_class("active ==> done") == "state"
    assert invariant_class("totalSupply == sum(balances)") == "arithmetic"
    assert invariant_class("balance == old(balance) + amount") == "arithmetic"
    assert invariant_class("tokensIssued <= maxTokens") == "boundary"
    assert invariant_class("\\forall j : uint ; j < n ==> a[j] > 0") == "boundary"


def test_reported_records_carry_class_and_loop_category(tmp_path):
    ir = {
        "contract": {
            "name": "C",
            "functions": [
                {"name": "f", "visibility": "public", "src": "0:10:0",
                 "loops": [{"loop_id": "C.f#loop0", "src": "0:5:0", "category": "dynamic"}]}
            ],
        }
    }
    audit = {
        "auditor": "source",
        "loopsynth_checked": True,
        "verdicts": [
            {"loop_id": "C.f#loop0", "invariant": "i <= n", "status": "verified", "scope": "loop", "origin": "inference"},
            {"loop_id": "C.f#loop0", "invariant": "total == sum(xs)", "status": "verified", "scope": "post", "origin": "inference"},
        ],
        "function_pre": [
            {"loop_id": "f::pre", "invariant": "msg.sender == owner", "status": "verified", "origin": "require"},
        ],
    }
    report = final_report(ir, audit, {}, tmp_path, b"x" * 20, True)
    rows = {r["expr"]: (r["class"], r.get("loop_category")) for r in report["reported"]}
    assert rows == {
        "i <= n": ("boundary", "dynamic"),
        "total == sum(xs)": ("arithmetic", "dynamic"),
        "msg.sender == owner": ("security", None),
    }
    assert report["counts"]["by_class"] == {"boundary": 1, "arithmetic": 1, "security": 1}
    assert report["counts"]["by_loop_category"] == {"dynamic": 2}


def test_trace_backed_refutations_are_reported_as_violations(tmp_path):
    distinct = "\\forall j : uint ; \\forall k : uint ; j < k && k < i ==> recipients[j] != recipients[k]"
    ir = {
        "contract": {
            "name": "C",
            "functions": [
                {"name": "distribute", "visibility": "public", "src": "0:10:0",
                 "loops": [{"loop_id": "C.distribute#loop0", "src": "0:5:0", "category": "dynamic"}]}
            ],
        }
    }
    audit = {
        "auditor": "source",
        "loopsynth_checked": True,
        "verdicts": [
            {"loop_id": "C.distribute#loop0", "invariant": distinct, "status": "refuted", "scope": "loop",
             "origin": "inference:trace", "detail": "failed preservation",
             "counterexample": {"i": "1", "failing_condition": "preservation"}},
            {"loop_id": "C.distribute#loop0", "invariant": "i == 0", "status": "refuted", "scope": "loop",
             "origin": "loopsynth:constraint_relaxation"},
        ],
        "function_post": [
            {"loop_id": "distribute::post", "invariant": "x == 3", "status": "refuted", "origin": "daikon"},
        ],
        "cross_function": [
            {"loop_id": "contract", "invariant": "msg.sender == owner", "status": "refuted",
             "origin": "template:access", "detail": "not preserved by f"},
        ],
    }
    report = final_report(ir, audit, {}, tmp_path, b"x" * 20, True)
    found = {(v["scope"], v["expr"]): v for v in report["violations"]}
    assert set(found) == {("loop", distinct), ("contract", "msg.sender == owner")}
    loop = found[("loop", distinct)]
    assert loop["failed"] == "preservation"
    assert loop["counterexample"] == {"i": "1"}
    assert loop["vulnerability"] == "logic flaw"
    assert found[("contract", "msg.sender == owner")]["vulnerability"] == "access control"
