from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit.auditor import VERDICT_REFUTED, VERDICT_UNKNOWN
from invsol_audit.solast import Program, load_units
from invsol_audit.verify import SourceVerifier

FIXTURE = Path(__file__).parent / "fixtures" / "roles" / "ast_Roles.json"
ROLE = "owner != old(owner) ==> msg.sender == old(owner)"


def verdict(contract):
    program = Program(load_units(str(FIXTURE)))
    verifier = SourceVerifier(program, contract, checked=False, timeout_ms=30000, arithmetic="int")
    return verifier.verify_contract_invariants([ROLE])[0]


def test_a_role_changed_only_through_an_external_call_is_left_unknown():
    found = verdict("Forwarder")
    assert found.status == VERDICT_UNKNOWN
    assert "external calls" in found.detail


def test_an_unguarded_setter_still_breaks_the_role():
    found = verdict("Claimable")
    assert found.status == VERDICT_REFUTED
    assert found.counterexample["function"] == "claim"
