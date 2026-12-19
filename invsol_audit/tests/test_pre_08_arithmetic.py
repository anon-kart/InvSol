from invsol_audit.auditor import audit_contract_invariants, checked_arithmetic
from invsol_audit.encode import build_conditions, build_loop_model


LOOP = {
    "loop_id": "C.f#loop0",
    "bounds": {"index": "i", "lower": "0", "upper": "n"},
    "body_summary": {
        "indices": ["i"],
        "has_unchecked": False,
        "accumulator_facts": [
            {"var": "s", "op": "+=", "container": "scalar", "source": {"expr": "1"}}
        ],
    },
}


class TestCompilerVersion:
    def test_versions_before_0_8_wrap(self):
        assert checked_arithmetic("0.7.6") is False
        assert checked_arithmetic("^0.7.0") is False

    def test_0_8_and_later_revert_on_overflow(self):
        assert checked_arithmetic("0.8.0") is True
        assert checked_arithmetic("0.8.19+commit.7dd6d404") is True

    def test_an_unknown_version_keeps_the_checked_model(self):
        assert checked_arithmetic(None) is True
        assert checked_arithmetic("") is True


class TestWrappingModel:
    def test_pre_08_loop_uses_bit_vectors_without_unchecked(self):
        model = build_loop_model(LOOP, checked=False)
        assert model.wraps is True
        condition = build_conditions(model, "s >= 0")[0]
        assert "(set-logic QF_BV)" in condition.smt

    def test_08_loop_keeps_integer_arithmetic(self):
        model = build_loop_model(LOOP)
        assert model.wraps is False


class TestFunctionLevelArithmetic:
    def test_arithmetic_invariant_is_not_claimed_for_pre_08_contracts(self):
        ir = {"contract": {"functions": [{"name": "f", "mutability": "nonpayable", "writes": []}]}}
        verdicts = audit_contract_invariants(ir, ["a + b >= a"], checked=False)
        assert [v.status for v in verdicts] == ["unknown"]
