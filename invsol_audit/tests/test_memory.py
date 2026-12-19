import os
from pathlib import Path
from types import SimpleNamespace

import pytest

z3 = pytest.importorskip("z3")

from invsol_audit import symexec, verify

SOURCE = Path(__file__).parent / "fixtures" / "memory" / "Heads.sol"
VERSION = "0.8.19"


def bare_checker(timeout_ms=3000):
    checker = verify.SourceVerifier.__new__(verify.SourceVerifier)
    checker.timeout_ms = timeout_ms
    checker.slicing = False
    checker._quantified_cache = {}
    checker._consistent = {}
    return checker


def large_query():
    values = [z3.BitVec(f"m{i}", 256) for i in range(16)]
    total = values[0]
    for v in values[1:]:
        total = z3.UDiv(total * v, v | 1)
    return total != 12345


def test_a_query_past_the_memory_left_is_unknown_and_the_solver_still_decides_the_next_queries():
    if not hasattr(os, "fork"):
        pytest.skip("forking is not available here")
    checker = bare_checker(timeout_ms=20000)
    query = large_query()
    x = z3.BitVec("x", 256)
    y = z3.Int("y")
    try:
        symexec.set_memory_limit(int(symexec.resident_mb()) + 64)
        before = dict(verify.SOLVER_STATS)
        assert checker._check(query)[0] == z3.unknown
        assert verify.SOLVER_STATS["memout"] == before["memout"] + 1
        assert checker._check(x + 0 == x)[0] == z3.unsat
        result, model = checker._check(y < 5)
        assert result == z3.sat and model.eval(y).as_long() >= 5
    finally:
        symexec.set_memory_limit(None)
    assert checker._check(x + 0 == x)[0] == z3.unsat
    assert z3.get_param("memory_max_size") == "0"


def test_a_goal_that_is_already_a_premise_is_proved_without_the_solver(monkeypatch):
    checker = bare_checker()
    asked = []
    monkeypatch.setattr(checker, "_check", lambda condition: asked.append(condition) or (z3.unknown, None))
    engine = SimpleNamespace(defs=[], layout_facts={}, bitvector_definitions=set(), restated_definitions=set())
    a, b = z3.Ints("a b")
    first, second = a <= b, b >= 0
    assert checker.prove(engine, [first, second], first)[0] == verify.VERDICT_VERIFIED
    assert checker.prove(engine, iter([first, second]), z3.And(first, second))[0] == verify.VERDICT_VERIFIED
    assert asked == []
    assert checker.prove(engine, [first], second)[0] == verify.VERDICT_UNKNOWN
    assert len(asked) == 1


@pytest.fixture(scope="module")
def program():
    solcx = pytest.importorskip("solcx")
    from invsol_audit.solast import Program, units_from

    try:
        solcx.install_solc(VERSION)
    except Exception:
        pass
    if VERSION not in [str(v) for v in solcx.get_installed_solc_versions()]:
        pytest.skip("solc 0.8.19 is not available")
    out = solcx.compile_standard(
        {
            "language": "Solidity",
            "sources": {"Heads.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


@pytest.mark.parametrize("contract", ["LoopBeforeWrite", "LoopAfterWrite"])
def test_an_invariant_kept_at_a_loop_head_is_verified_with_and_without_the_solver(program, contract):
    checker = verify.SourceVerifier(program, contract, checked=True, timeout_ms=10000, arithmetic="int")
    found = checker.verify_contract_invariants(["total <= cap"])
    assert found[0].status == verify.VERDICT_VERIFIED
