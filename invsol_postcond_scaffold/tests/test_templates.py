import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "testcrafter-mini"))

from invsol_postcond.templates import bounded_work, explore, tally
from testcrafter.instrument.state_trace import parse_text

TRACE = """
  [INVSOL] STATE_ENTER deposit
  [INVSOL] VAR deposit total 0
  [INVSOL] VAR deposit holders_length 0
  [INVSOL] KEY deposit balances 0xAAA 0
  [INVSOL] STATE_EXIT deposit
  [INVSOL] VAR deposit total 100
  [INVSOL] VAR deposit holders_length 1
  [INVSOL] ELEM deposit holders 0 0xAAA
  [INVSOL] KEY deposit balances 0xAAA 100
  [INVSOL] STATE_ENTER deposit
  [INVSOL] VAR deposit total 100
  [INVSOL] VAR deposit holders_length 1
  [INVSOL] ELEM deposit holders 0 0xAAA
  [INVSOL] KEY deposit balances 0xBBB 0
  [INVSOL] STATE_EXIT deposit
  [INVSOL] VAR deposit total 250
  [INVSOL] VAR deposit holders_length 2
  [INVSOL] ELEM deposit holders 0 0xAAA
  [INVSOL] ELEM deposit holders 1 0xBBB
  [INVSOL] KEY deposit balances 0xAAA 100
  [INVSOL] KEY deposit balances 0xBBB 150
  [INVSOL] STATE_ENTER payout
  [INVSOL] VAR payout total 250
  [INVSOL] VAR payout holders_length 2
  [INVSOL] ELEM payout holders 0 0xAAA
  [INVSOL] ELEM payout holders 1 0xBBB
  [INVSOL] KEY payout balances 0xAAA 100
  [INVSOL] STATE_EXIT payout
  [INVSOL] VAR payout total 250
  [INVSOL] VAR payout holders_length 2
  [INVSOL] ELEM payout holders 0 0xAAA
  [INVSOL] ELEM payout holders 1 0xBBB
  [INVSOL] KEY payout balances 0xAAA 40
  [INVSOL] STATE_ENTER payout
  [INVSOL] VAR payout total 250
  [INVSOL] VAR payout holders_length 2
  [INVSOL] ELEM payout holders 0 0xAAA
  [INVSOL] ELEM payout holders 1 0xBBB
  [INVSOL] KEY payout balances 0xBBB 150
  [INVSOL] STATE_EXIT payout
  [INVSOL] VAR payout total 250
  [INVSOL] VAR payout holders_length 2
  [INVSOL] ELEM payout holders 0 0xAAA
  [INVSOL] ELEM payout holders 1 0xBBB
  [INVSOL] KEY payout balances 0xBBB 90
"""

IR = {
    "contract": {
        "name": "Bank",
        "state": {
            "variables": [
                {"name": "total", "type": "uint256"},
                {"name": "holders", "type": "address[]"},
                {"name": "balances", "type": "mapping(address => uint256)"},
            ],
            "mappings": [
                {"name": "balances", "key": "address", "value": "uint256"}
            ],
        },
        "functions": [
            {"name": "deposit", "external_calls": []},
            {"name": "payout", "external_calls": ["transfer"]},
        ],
    }
}


def calls():
    return parse_text(TRACE)


def expressions(template):
    return [i.expr for i in explore(calls(), IR) if i.template == template]


class TestParsing:
    def test_every_call_yields_a_pre_and_post_pair(self):
        observed = calls()
        assert [c.function for c in observed] == ["deposit", "deposit", "payout", "payout"]

    def test_values_arrays_and_mapping_entries_are_read(self):
        first = calls()[0]
        assert first.pre.values["total"] == 0
        assert first.post.values["holders_length"] == 1
        assert first.post.elements["holders"][0] == "0xaaa"
        assert first.post.mappings["balances"]["0xaaa"] == 100

    def test_forge_echoes_are_not_counted_twice(self):
        echoed = TRACE + '\n  console::log("[INVSOL] STATE_ENTER deposit")\n'
        assert len(parse_text(echoed)) == len(calls())

    def test_a_call_without_an_exit_is_not_observed(self):
        partial = "[INVSOL] STATE_ENTER deposit\n[INVSOL] VAR deposit total 5\n"
        assert parse_text(partial) == []


class TestTemplates:
    def test_monotonic_counter_finds_the_growing_total(self):
        assert "total >= old(total)" in expressions("MonotonicCounter")
        assert "holders_length >= old(holders_length)" in expressions("MonotonicCounter")

    def test_allowance_non_negativity_needs_an_observed_decrease(self):
        # balances[0xAAA] drops from 100 to 40 in payout without going negative.
        assert expressions("AllowanceNonNegativity")

    def test_distinct_addresses_are_reported(self):
        assert "forall j, k (j != k): holders[j] != holders[k]" in expressions(
            "DistinctAddressPrecondition"
        )

    def test_a_repeated_address_suppresses_the_claim(self):
        repeated = TRACE.replace("ELEM deposit holders 1 0xBBB", "ELEM deposit holders 1 0xAAA")
        found = explore(parse_text(repeated), IR)
        assert not [i for i in found if i.template == "DistinctAddressPrecondition"]

    def test_sum_mapping_bound_finds_the_scalar_that_dominates(self):
        assert "sum(observed(balances)) <= total" in expressions("SumMappingBound")

    def test_reentrancy_guarded_state_is_scoped_to_the_calling_function(self):
        found = [i for i in explore(calls(), IR) if i.template == "ReentrancyGuardedState"]
        assert found
        assert all(i.function == "payout" for i in found)

    def test_valid_sender_constraint_links_keys_to_the_recorded_array(self):
        assert "forall k in observed(balances): k in holders" in expressions(
            "ValidSenderConstraint"
        )

    def test_a_key_outside_the_array_suppresses_the_claim(self):
        stray = TRACE.replace("KEY payout balances 0xAAA 40", "KEY payout balances 0xCCC 40")
        found = explore(parse_text(stray), IR)
        assert not [i for i in found if i.template == "ValidSenderConstraint"]

    def test_every_template_is_reported_even_when_empty(self):
        counts = tally(explore(calls(), IR))
        assert set(counts) == {
            "MonotonicCounter",
            "AllowanceNonNegativity",
            "DistinctAddressPrecondition",
            "SumMappingBound",
            "ReentrancyGuardedState",
            "ValidSenderConstraint",
            "FixedState",
            "BoundedWork",
        }

    def test_a_single_observation_is_not_enough(self):
        one = "\n".join(TRACE.splitlines()[1:9])
        assert explore(parse_text(one), IR) == []


WITHDRAW = """
  [INVSOL] STATE_ENTER withdraw
  [INVSOL] ARG withdraw msg_sender 0xAAA
  [INVSOL] KEY withdraw balances 0xAAA 100
  [INVSOL] FIELD withdraw Acc_balance 0xAAA 9
  [INVSOL] STATE_EXIT withdraw
  [INVSOL] KEY withdraw balances 0xAAA 60
  [INVSOL] FIELD withdraw Acc_balance 0xAAA 5
  [INVSOL] STATE_ENTER withdraw
  [INVSOL] ARG withdraw msg_sender 0xBBB
  [INVSOL] KEY withdraw balances 0xBBB 30
  [INVSOL] FIELD withdraw Acc_balance 0xBBB 5
  [INVSOL] STATE_EXIT withdraw
  [INVSOL] KEY withdraw balances 0xBBB 30
  [INVSOL] FIELD withdraw Acc_balance 0xBBB 1
"""

WITHDRAW_IR = {
    "contract": {
        "name": "Vault",
        "state": {"variables": [
            {"name": "balances", "type": "mapping(address => uint256)"},
            {"name": "Acc", "type": "mapping(address => struct Vault.Holder)"},
        ]},
        "functions": [{"name": "withdraw", "external_calls": ["call"]}],
    }
}


class TestOneWayAcrossACall:
    def found(self, trace=WITHDRAW):
        return [i.expr for i in explore(parse_text(trace), WITHDRAW_IR) if i.template == "ReentrancyGuardedState"]

    def test_an_entry_of_the_sender_that_only_falls_gives_an_upper_bound(self):
        assert "balances[msg.sender] <= old(balances[msg.sender])" in self.found()

    def test_a_struct_field_is_named_through_its_mapping(self):
        assert "Acc[msg.sender].balance <= old(Acc[msg.sender].balance)" in self.found()

    def test_an_entry_that_moved_both_ways_gives_nothing(self):
        mixed = WITHDRAW.replace("KEY withdraw balances 0xBBB 30\n  [INVSOL] FIELD withdraw Acc_balance 0xBBB 1",
                                 "KEY withdraw balances 0xBBB 31\n  [INVSOL] FIELD withdraw Acc_balance 0xBBB 1")
        assert mixed != WITHDRAW
        assert not any(e.startswith("balances[") for e in self.found(mixed))


ROLE_TRACE = """
  [INVSOL] STATE_ENTER withdraw
  [INVSOL] ARG withdraw msg_sender 0x00000000000000000000000000000000000000aa
  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000aa
  [INVSOL] STATE_EXIT withdraw
  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000aa
  [INVSOL] STATE_ENTER withdraw
  [INVSOL] ARG withdraw msg_sender 0x00000000000000000000000000000000000000aa
  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000aa
  [INVSOL] STATE_EXIT withdraw
  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000aa
"""

ROLE_IR = {
    "contract": {
        "name": "Wallet",
        "state": {"variables": [{"name": "owner", "type": "address"}, {"name": "pending", "type": "address"}]},
        "functions": [
            {"name": "withdraw", "requires": ["(msg.sender == owner)"]},
            {"name": "offer", "requires": ["(msg.sender == owner)"], "storage_writes": [{"var": "pending", "key": None}]},
        ],
        "modifier_requires": {},
    }
}


class TestSenderRoles:
    def found(self, ir=ROLE_IR):
        return {(i.scope, i.function, i.expr) for i in explore(parse_text(ROLE_TRACE), ir)
                if i.template == "ValidSenderConstraint"}

    def test_a_role_changes_only_by_its_holder_or_a_holder_approved_address(self):
        expr = "owner != old(owner) ==> (msg.sender == old(owner) || msg.sender == old(pending))"
        assert ("contract", "", expr) in {(s, f or "", e) for s, f, e in self.found()}

    def test_a_guarded_function_called_only_by_the_holder_keeps_that_as_a_postcondition(self):
        assert ("function", "withdraw", "msg.sender == old(owner)") in self.found()

    def test_a_check_only_in_an_unused_modifier_still_marks_the_role(self):
        ir = {"contract": dict(ROLE_IR["contract"], functions=[{"name": "withdraw"}],
                                modifier_requires={"onlyowner": ["(msg.sender == owner)"]})}
        assert ("contract", "", "owner != old(owner) ==> msg.sender == old(owner)") in {
            (s, f or "", e) for s, f, e in self.found(ir)}

    def test_a_guarded_function_never_seen_succeeding_still_gets_the_postcondition(self):
        ir = {"contract": dict(ROLE_IR["contract"], functions=ROLE_IR["contract"]["functions"]
                                + [{"name": "sendTo", "requires": ["(tx.origin == owner)"]}])}
        assert ("function", "sendTo", "msg.sender == old(owner)") in self.found(ir)

    def test_a_modifier_that_skips_the_body_marks_the_role_but_gives_no_postcondition(self):
        ir = {"contract": {
            "name": "Rubixi",
            "state": {"variables": [{"name": "owner", "type": "address"}]},
            "functions": [
                {"name": "DynamicPyramid", "storage_writes": [{"var": "owner", "key": None}]},
                {"name": "collectAllFees", "modifiers": ["onlyowner"]},
            ],
            "modifier_requires": {},
            "modifier_guards": {"onlyowner": ["(msg.sender == owner)"]},
        }}
        found = self.found(ir)
        assert ("contract", "", "owner != old(owner) ==> msg.sender == old(owner)") in found
        assert not any(f == "collectAllFees" for _, f, _ in found)

    def test_a_pending_holder_set_behind_a_skipping_modifier_may_take_over(self):
        ir = {"contract": dict(ROLE_IR["contract"], functions=[
            {"name": "withdraw", "requires": ["(msg.sender == owner)"]},
            {"name": "offer", "modifiers": ["onlyOwner"], "storage_writes": [{"var": "pending", "key": None}]},
        ], modifier_guards={"onlyOwner": ["(owner == msg.sender)"]})}
        expr = "owner != old(owner) ==> (msg.sender == old(owner) || msg.sender == old(pending))"
        assert ("contract", "", expr) in self.found(ir)

    def test_the_holder_of_a_role_that_guards_the_setter_may_change_another_role(self):
        ir = {"contract": {
            "name": "Access",
            "state": {"variables": [{"name": "owner", "type": "address"}, {"name": "cfo", "type": "address"}]},
            "functions": [
                {"name": "setCFO", "requires": ["(msg.sender == owner)"], "storage_writes": [{"var": "cfo", "key": None}]},
                {"name": "pay", "requires": ["(msg.sender == cfo)"]},
            ],
            "modifier_requires": {},
        }}
        trace = ROLE_TRACE.replace("VAR withdraw owner", "VAR withdraw cfo") + ROLE_TRACE
        found = {(i.scope, i.function, i.expr) for i in explore(parse_text(trace), ir) if i.template == "ValidSenderConstraint"}
        assert ("contract", "", "cfo != old(cfo) ==> (msg.sender == old(cfo) || msg.sender == old(owner))") in found

    def test_a_role_never_observed_still_gives_the_guarded_postcondition(self):
        ir = {"contract": {
            "name": "MyContract",
            "state": {"variables": [{"name": "owner", "type": "address"}]},
            "functions": [{"name": "sendTo", "requires": ["(tx.origin == owner)"]}],
            "modifier_requires": {},
        }}
        found = {(i.scope, i.function, i.expr) for i in explore([], ir) if i.template == "ValidSenderConstraint"}
        assert found == {("function", "sendTo", "msg.sender == old(owner)")}

    def test_writers_of_a_membership_mapping_must_be_members(self):
        ir = {"contract": {
            "name": "Multi",
            "state": {"variables": [{"name": "owners", "type": "mapping(address => address)"}]},
            "functions": [
                {"name": "constructor", "storage_writes": [{"var": "owners", "key": "root"}]},
                {"name": "newOwner", "storage_writes": [{"var": "owners", "key": "_owner"}]},
                {"name": "withdraw", "requires": ["(owners[msg.sender] != 0)"]},
            ],
            "modifier_requires": {},
        }}
        found = self.found(ir)
        assert ("function", "newOwner", "old(owners[msg.sender]) != 0") in found
        assert not any(f == "constructor" for _, f, _ in found)

    def test_a_check_that_also_admits_another_sender_gives_no_postcondition(self):
        ir = {"contract": dict(ROLE_IR["contract"], functions=ROLE_IR["contract"]["functions"]
                                + [{"name": "pause", "requires": ["((msg.sender == owner) || (msg.sender == pending))"]}])}
        assert not any(f == "pause" for _, f, _ in self.found(ir))

    def test_a_sign_up_that_writes_only_the_sender_entry_is_left_out(self):
        ir = {"contract": {
            "name": "Club",
            "state": {"variables": [{"name": "members", "type": "mapping(address => bool)"}]},
            "functions": [
                {"name": "join", "storage_writes": [{"var": "members", "key": "msg.sender"}]},
                {"name": "invite", "storage_writes": [{"var": "members", "key": "who"}]},
                {"name": "vote", "requires": ["members[msg.sender]"]},
            ],
            "modifier_requires": {},
        }}
        found = self.found(ir)
        assert ("function", "invite", "old(members[msg.sender])") in found
        assert not any(f == "join" for _, f, _ in found)

    def test_a_balance_check_does_not_make_a_role(self):
        ir = {"contract": {
            "name": "Bank",
            "state": {"variables": [{"name": "balances", "type": "mapping(address => uint256)"}]},
            "functions": [
                {"name": "deposit", "storage_writes": [{"var": "balances", "key": "msg.sender"}]},
                {"name": "withdraw", "requires": ["(balances[msg.sender] != 0)"]},
            ],
            "modifier_requires": {},
        }}
        assert not any(f == "deposit" for _, f, _ in self.found(ir))


FIXED_IR = {
    "contract": {
        "name": "Proxy",
        "state": {"variables": [
            {"name": "owner", "type": "address"},
            {"name": "count", "type": "uint256"},
            {"name": "sig", "type": "bytes4"},
            {"name": "name", "type": "string"},
            {"name": "items", "type": "uint256[]"},
        ]},
        "functions": [
            {"name": "constructor", "storage_writes": [{"var": "owner", "key": None}]},
            {"name": "forward", "storage_writes": [{"var": "count", "key": None}]},
        ],
        "fixed_by_code": ["sig"],
        "modifier_requires": {},
    }
}


class TestFixedState:
    def found(self, trace="", ir=FIXED_IR):
        return {i.expr for i in explore(parse_text(trace), ir) if i.template == "FixedState"}

    def test_a_value_only_the_constructor_sets_stays_fixed(self):
        assert self.found() == {"owner == old(owner)"}

    def test_a_value_a_recorded_call_changed_is_left_out(self):
        trace = ROLE_TRACE.replace(
            "STATE_EXIT withdraw\n  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000aa",
            "STATE_EXIT withdraw\n  [INVSOL] VAR withdraw owner 0x00000000000000000000000000000000000000bb",
            1,
        )
        assert self.found(trace) == set()


class TestDestruction:
    def found(self, ir):
        return {i.expr for i in explore(parse_text(""), ir) if "destroyed()" in i.expr}

    def test_a_contract_without_sender_checks_may_not_be_destroyed(self):
        ir = {"contract": {"name": "Doomed", "state": {"variables": []},
                           "functions": [{"name": "end", "internal_calls": ["selfdestruct"]}], "modifier_requires": {}}}
        assert self.found(ir) == {"destroyed() == false"}

    def test_the_address_a_destroying_function_compares_with_the_sender_may(self):
        ir = {"contract": {"name": "Guarded", "state": {"variables": [{"name": "owner", "type": "address"}]},
                           "functions": [{"name": "end", "internal_calls": ["selfdestruct"]}],
                           "branch_conditions": {"end": ["(msg.sender == owner)"]}, "modifier_requires": {}}}
        assert self.found(ir) == {"destroyed() ==> msg.sender == old(owner)"}

    def test_no_candidate_without_selfdestruct(self):
        assert self.found(ROLE_IR) == set()


class TestBoundedWork:
    def found(self, functions, constructor_writes=()):
        ir = {"contract": {"name": "Pool", "state": {"variables": [{"name": "payees", "type": "address[]"},
                                                                    {"name": "total", "type": "uint256"}]},
                           "functions": [{"name": "constructor", "is_constructor": True,
                                          "storage_writes": list(constructor_writes)}] + functions,
                           "modifier_requires": {}}}
        return {i.expr for i in explore(parse_text(""), ir) if i.template == "BoundedWork"}

    def test_an_array_a_loop_goes_through_and_a_function_grows_is_bounded(self):
        functions = [{"name": "join", "storage_writes": [{"var": "payees", "key": None, "kind": "push"}]},
                     {"name": "payAll", "loops": [{"guard": "(i < payees.length)"}]}]
        assert self.found(functions) == {"payees.length <= 1600"}

    def test_an_array_replaced_as_a_whole_is_bounded(self):
        functions = [{"name": "join", "storage_writes": [{"var": "payees", "key": None, "kind": "push"}]},
                     {"name": "reset", "storage_writes": [{"var": "payees", "key": None, "kind": "assign"}]}]
        assert self.found(functions) == {"payees.length <= 1600"}

    def test_an_array_only_the_constructor_fills_gives_no_candidate(self):
        functions = [{"name": "payAll", "loops": [{"guard": "(i < payees.length)"}]}]
        writes = [{"var": "payees", "key": None, "kind": "push"}]
        assert self.found(functions, writes) == set()

    def test_an_array_no_call_goes_through_gives_no_candidate(self):
        functions = [{"name": "join", "storage_writes": [{"var": "payees", "key": None, "kind": "push"}]}]
        assert self.found(functions) == set()

    def test_an_array_seen_past_the_bound_is_still_checked(self):
        functions = [{"name": "join", "storage_writes": [{"var": "payees", "key": None, "kind": "push"}]},
                     {"name": "reset", "storage_writes": [{"var": "payees", "key": None, "kind": "assign"}]}]
        ir = {"contract": {"name": "Pool", "state": {"variables": [{"name": "payees", "type": "address[]"}]},
                           "functions": functions, "modifier_requires": {}}}
        state = SimpleNamespace(values={"payees_length": 1750}, addresses={})
        call = SimpleNamespace(function="join", sender="0x1", pre=state, post=state)
        found = {i.expr for i in bounded_work([call], ir, {"payees": "address[]"})}
        assert found == {"payees.length <= 1600"}
