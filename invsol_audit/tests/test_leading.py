from pathlib import Path

import pytest

pytest.importorskip("z3")
solcx = pytest.importorskip("solcx")

from invsol_audit import verify
from invsol_audit.auditor import VERDICT_VERIFIED
from invsol_audit.solast import Program, units_from
from invsol_audit.symexec import Unsupported
from invsol_audit.verify import SourceVerifier

SOURCE = Path(__file__).parent / "fixtures" / "leading" / "Leading.sol"
VERSION = "0.8.19"
LEADING = {"status != 2", "!paused()", "block.timestamp <= deadline", "msg.sender == owner", "dx > 0", "minDy <= dx"}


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
            "sources": {"Leading.sol": {"content": SOURCE.read_text()}},
            "settings": {"outputSelection": {"*": {"": ["ast"]}}},
        },
        solc_version=VERSION,
    )
    return Program(units_from(out))


def checker(program, contract="Leading"):
    return SourceVerifier(program, contract, checked=True, timeout_ms=10000, arithmetic="int")


def cannot_run(self, st, fn):
    raise Unsupported("not supported in this test")


def test_checks_made_before_anything_they_read_changes_are_reported_when_the_function_cannot_run(program, monkeypatch):
    monkeypatch.setattr(verify.Engine, "run_entry", cannot_run)
    found = {v.invariant: v for v in checker(program).verify_entry_requires(SOURCE.read_bytes())}
    assert set(found) == LEADING
    assert all(v.status == VERDICT_VERIFIED and "start of every call" in v.detail for v in found.values())


def test_a_function_that_runs_is_checked_by_the_solver_as_before(program):
    found = {v.invariant: v for v in checker(program).verify_entry_requires(SOURCE.read_bytes())}
    assert found["dx > 0"].status == VERDICT_VERIFIED
    assert "start of every call" not in found["dx > 0"].detail
    assert "total <= 1000" in found


def test_copies_helpers_and_struct_arguments_are_followed(program, monkeypatch):
    monkeypatch.setattr(verify.Engine, "run_entry", cannot_run)
    found = {}
    for v in checker(program, "Pool").verify_entry_requires(SOURCE.read_bytes()):
        found.setdefault(v.loop_id.split("::")[0], set()).add(v.invariant)
    assert found["mint"] == {"slot.open", "slot.price > 0", "lo < hi", "lo >= -100"}
    assert found["burn"] == {"slot.open"}
    assert found["start"] == {"_fresh() || !started"}
    assert "reprice" not in found
