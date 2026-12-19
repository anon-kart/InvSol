from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_UNKNOWN, VERDICT_VERIFIED
from invsol_audit.solast import Program, units_from
from invsol_audit.verify import SourceVerifier

SOURCE = Path(__file__).parent / "fixtures" / "casts" / "Casts.sol"
VERSION = "0.5.16"


@pytest.fixture(scope="module")
def program():
    try:
        solcx.install_solc(VERSION)
    except Exception:
        pass
    if VERSION not in [str(v) for v in solcx.get_installed_solc_versions()]:
        pytest.skip("solc 0.5.16 is not available")
    out = solcx.compile_standard(
        {
            "language": "Solidity",
            "sources": {"Casts.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def statuses(program, posts):
    checker = SourceVerifier(program, "Pair", checked=False, timeout_ms=10000, arithmetic="int")
    return {v.invariant: v for v in checker.verify_function_conditions({}, posts)}


def test_a_negative_constant_converted_to_an_unsigned_type_wraps(program):
    found = statuses(program, {"update": ["reserve0 == balance0", "reserve0 == 7"]})
    assert found["reserve0 == balance0"].status == VERDICT_VERIFIED
    assert found["reserve0 == 7"].status == VERDICT_REFUTED


def test_a_function_with_no_possible_return_is_not_verified(program):
    found = statuses(program, {"stuck": ["locked == 7"]})
    assert found["locked == 7"].status == VERDICT_UNKNOWN
