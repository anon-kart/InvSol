from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit.auditor import VERDICT_VERIFIED
from invsol_audit.solast import Program, units_from
from invsol_audit.verify import SourceVerifier

SOURCE = Path(__file__).parent / "fixtures" / "frame" / "Frame.sol"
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
            "sources": {"Frame.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def verifier(program, contract):
    return SourceVerifier(program, contract, checked=True, timeout_ms=10000, arithmetic="int")


def state_id(check, name):
    return check.state_scope()[name][1]


def test_a_write_through_a_local_storage_pointer_counts_as_a_write_of_its_mapping(program):
    check = verifier(program, "Pointers")
    roots = check.writable_roots()
    assert roots is not None
    assert state_id(check, "positions") in roots
    assert state_id(check, "owner") not in roots


def test_a_function_that_cannot_be_executed_keeps_invariants_over_state_it_never_writes(program):
    found = verifier(program, "Frame").verify_contract_invariants(["total <= cap"])
    assert found[0].status == VERDICT_VERIFIED


def test_a_function_that_cannot_be_executed_drops_invariants_over_state_it_writes(program):
    found = verifier(program, "FrameWrites").verify_contract_invariants(["total <= cap"])
    assert found[0].status != VERDICT_VERIFIED
