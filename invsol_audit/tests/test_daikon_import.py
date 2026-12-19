from invsol_audit.daikon_import import holds_on, read_daikon, translate

IR = {
    "contract": {
        "state": {
            "variables": [
                {"name": "totalOwed", "type": "uint256"},
                {"name": "cap", "type": "uint256"},
                {"name": "beneficiaries", "type": "address[]"},
                {"name": "owed", "type": "mapping(address => uint256)"},
            ]
        }
    }
}

SCALARS, ARRAYS = {"totalOwed", "cap"}, {"beneficiaries"}

TEXT = """===========================================================================
Escrow.deposit():::ENTER
totalOwed <= cap
this_invocation_nonce > totalOwed
owed[0x000000000000000000000000000000000000a110] == 0
===========================================================================
Escrow.deposit():::EXIT1
cap == orig(cap)
totalOwed > orig(totalOwed)
beneficiaries_length - orig(beneficiaries_length) - 1 == 0
beneficiaries[0] != null
totalOwed one of { 0, 5 }
===========================================================================
Escrow.release():::ENTER
totalOwed <= cap
totalOwed == 7
"""


class TestTranslate:
    def test_old_and_lengths_are_renamed(self):
        assert translate("beneficiaries_length >= orig(beneficiaries_length)", SCALARS, ARRAYS) == (
            "beneficiaries.length >= old(beneficiaries.length)"
        )

    def test_run_specific_facts_are_dropped(self):
        for line in (
            "this_invocation_nonce > totalOwed",
            "owed[0x000000000000000000000000000000000000a110] == 0",
            "totalOwed one of { 0, 5 }",
            "beneficiaries[0] != null",
            "totalOwed != cap",
        ):
            assert translate(line, SCALARS, ARRAYS) == ""

    def test_unknown_names_are_dropped(self):
        assert translate("helper == 0", SCALARS, ARRAYS) == ""

    def test_long_suffix_is_removed(self):
        assert translate("cap <= 916232872068935069L", SCALARS, ARRAYS) == "cap <= 916232872068935069"


class TestRead:
    def test_two_state_exit_facts_become_postconditions(self):
        result = read_daikon(TEXT, IR, [])
        assert result["post"]["deposit"] == [
            "cap == old(cap)",
            "totalOwed > old(totalOwed)",
            "beneficiaries.length - old(beneficiaries.length) - 1 == 0",
        ]

    def test_contract_candidates_must_hold_in_every_recorded_state(self):
        calls = [
            {"function": "constructor", "pre": {"values": {}}, "post": {"values": {"totalOwed": 0, "cap": 10}}},
            {"function": "deposit", "pre": {"values": {"totalOwed": 0, "cap": 10}}, "post": {"values": {"totalOwed": 7, "cap": 10}}},
        ]
        result = read_daikon(TEXT, IR, calls)
        assert result["contract"] == ["totalOwed <= cap"]


class TestEvaluation:
    def test_a_violating_state_rejects_the_candidate(self):
        assert holds_on("totalOwed <= cap", [{"totalOwed": 1, "cap": 2}, {"totalOwed": 3, "cap": 2}]) is False

    def test_states_without_the_variables_are_skipped(self):
        assert holds_on("totalOwed <= cap", [{"other": 1}, {"totalOwed": 1, "cap": 2}]) is True

    def test_nothing_recorded_means_no_evidence(self):
        assert holds_on("totalOwed <= cap", [{"other": 1}]) is False


def test_relations_with_arguments_become_postconditions():
    ir = {
        "contract": {
            "state": {"variables": [{"name": "owner", "type": "address"}, {"name": "total", "type": "uint256"}]},
            "functions": [
                {"name": "transferOwnership", "params": [{"name": "newOwner", "type": "address"}]},
                {"name": "add", "params": [{"name": "amount", "type": "uint256"}]},
            ],
        }
    }
    text = "\n".join([
        "=" * 75,
        "C.transferOwnership():::EXIT1",
        "owner == orig(newOwner)",
        "msg_sender == orig(owner)",
        "=" * 75,
        "C.transferOwnership():::ENTER",
        "msg_sender == owner",
        "=" * 75,
        "C.add():::EXIT1",
        "total == orig(total) + amount",
    ])
    found = read_daikon(text, ir, [])
    assert found["post"] == {
        "transferOwnership": ["owner == newOwner", "msg.sender == old(owner)"],
        "add": ["total == old(total) + amount"],
    }
    assert found["contract"] == []


def test_an_argument_compared_with_its_entry_value_is_dropped():
    ir = {"contract": {"state": {"variables": [{"name": "total", "type": "uint256"}]},
                       "functions": [{"name": "add", "params": [{"name": "amount", "type": "uint256"}]}]}}
    text = "\n".join(["=" * 75, "C.add():::EXIT1", "amount == orig(amount)", "msg_sender == orig(msg_sender)",
                      "total >= orig(total)", "total == orig(total) + amount"])
    assert read_daikon(text, ir, [])["post"] == {"add": ["total >= old(total)", "total == old(total) + amount"]}
