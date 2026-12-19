from pathlib import Path

import pytest

pytest.importorskip("z3")

from invsol_audit import verify
from invsol_audit.solast import Program, load_units
from invsol_audit.source_audit import SourceAudit

FIXTURES = Path(__file__).parent / "fixtures" / "roles"
ROLE = "owner != old(owner) ==> msg.sender == old(owner)"


def audit():
    program = Program(load_units(str(FIXTURES / "ast_Roles.json")))
    return SourceAudit(program, "Claimable", (FIXTURES / "Roles.sol").read_bytes(), checked=False, arithmetic="int")


def summary(outcome):
    return [(v.loop_id, v.invariant, v.status) for key in ("contract", "post", "pre") for v in outcome[key]]


def test_a_second_round_with_the_same_candidates_reuses_the_verdicts(monkeypatch):
    checker = audit()
    post = {"transferOwner": ["msg.sender == old(owner)"]}
    first = checker.run({}, {}, [ROLE], post)
    calls = []
    original = verify.SourceVerifier.verify_function_conditions

    def counted(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(verify.SourceVerifier, "verify_function_conditions", counted)
    second = checker.run({}, {}, [ROLE], post)
    assert summary(second) == summary(first)
    assert calls == []
    third = checker.run({}, {}, [ROLE], {"transferOwner": ["owner == next"]})
    assert len(calls) == 1
    assert [v.status for v in third["post"] if v.invariant == "owner == next"]


def test_reused_verdicts_are_copies():
    checker = audit()
    first = checker.run({}, {}, [ROLE], {})
    first["contract"][0].origin = "changed"
    second = checker.run({}, {}, [ROLE], {})
    assert second["contract"][0].origin != "changed"
