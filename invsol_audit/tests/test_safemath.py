from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit.auditor import VERDICT_VERIFIED
from invsol_audit.mining import mine
from invsol_audit.solast import Program, units_from
from invsol_audit.symexec import Engine
from invsol_audit.verify import SourceVerifier

SOURCE = Path(__file__).parent / "fixtures" / "safemath" / "Safe.sol"
VERSION = "0.8.19"


@pytest.fixture(scope="module")
def program():
    try:
        solcx.install_solc(VERSION)
    except Exception:
        pass
    if VERSION not in [str(v) for v in solcx.get_installed_solc_versions()]:
        pytest.skip("solc 0.8.19 is not available")
    out = solcx.compile_standard(
        {
            "language": "Solidity",
            "sources": {"Safe.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def test_the_standard_safe_math_forms_are_recognised(program):
    engine = Engine(program, program.contract("Staking"))
    library = program.contract("SafeMath")
    found = {}
    for fn in program.functions(library):
        params = (fn.get("parameters") or {}).get("parameters") or []
        found[(fn["name"], len(params))] = engine.safe_math_op(fn)
    assert found == {
        ("add", 2): "+",
        ("sub", 2): None,
        ("sub", 3): "-",
        ("mul", 2): "*",
        ("div", 2): "/",
        ("mod", 2): "%",
        ("loose", 2): None,
    }


@pytest.mark.parametrize("checked", [True, False])
def test_effects_through_safe_math_are_verified_with_and_without_checked_arithmetic(program, checked):
    candidates = {
        "stake": ["total == old(total) + amount", "balances[msg.sender] == old(balances[msg.sender]) + amount"],
        "unstake": ["total == old(total) - amount", "balances[msg.sender] == old(balances[msg.sender]) - amount"],
        "setRate": ["rate == reward * 1000000000000000000 / duration"],
    }
    checker = SourceVerifier(program, "Staking", checked=checked, timeout_ms=10000, arithmetic="int")
    found = {v.invariant: v.status for v in checker.verify_function_conditions({}, candidates)}
    assert found == {text: VERDICT_VERIFIED for texts in candidates.values() for text in texts}


def test_safe_math_updates_give_candidates_in_the_direction_the_code_moves(program):
    post = mine(program, "Staking", SOURCE.read_bytes()).post
    assert "total == old(total) + amount" in post["stake"]
    assert "total == old(total) - amount" not in post["stake"]
    assert "total == old(total) - amount" in post["unstake"]
    assert "rate == reward * 1000000000000000000 / duration" in post["setRate"]
