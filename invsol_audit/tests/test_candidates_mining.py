from pathlib import Path

from invsol_audit.candidates import checkable
from invsol_audit.mining import mine
from invsol_audit.solast import Program, load_units

FIXTURES = Path(__file__).parent / "fixtures" / "paper"


def mined(name):
    program = Program(load_units(str(FIXTURES / f"ast_{name}.json")))
    return mine(program, name, (FIXTURES / f"{name}.sol").read_bytes())


def test_template_notation_becomes_checkable():
    assert checkable("sum(observed(shares)) <= totalShares") == "sum(shares) <= totalShares"
    assert checkable("forall j, k (j != k): payees[j] != payees[k]") == (
        "\\forall j : uint ; \\forall k : uint ; "
        "j < payees.length && k < payees.length && j != k ==> payees[j] != payees[k]"
    )
    assert checkable("forall k in observed(m): m[k] >= 0") == "\\forall k : uint ; m[k] >= 0"
    assert checkable("x >= old(x)") == "x >= old(x)"


def test_membership_uses_an_existential():
    assert checkable("forall k in observed(shares): k in payees") == (
        "\\forall k : uint ; shares[k] != 0 ==> "
        "\\exists j : uint ; j < payees.length && payees[j] == k"
    )


def test_bounds_mirrors_and_registry_from_add_payee():
    found = mined("Fig1Distribute")
    assert found.contract["totalShares <= 100"] == "fact:require-bound"
    assert found.contract["sum(shares) == totalShares"] == "fact:mirror-sum"
    assert found.contract["sum(shares) <= 100"] == "fact:mirror-sum"
    assert any(e.startswith("\\forall j : uint ; \\forall k") for e in found.contract)
    assert "\\forall j : uint ; j < payees.length ==> shares[payees[j]] > 0" in found.contract
    assert "totalShares == old(totalShares) + share" in found.post["addPayee"]


def test_setter_and_increment_postconditions():
    assert "owner == newOwner" in mined("Fig2AssetTransfer").post["transferOwnership"]
    assert "balance == old(balance) + amount" in mined("CaseCStateConsistency").post["update"]


def test_contract_without_stored_state_yields_nothing():
    found = mined("CaseADuplicatePayout")
    assert not found.contract and not found.post
