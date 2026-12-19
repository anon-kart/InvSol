import re

from testcrafter.synthesis.sequence_harness import (
    clean_type,
    generate_sequence_harness,
    helpers_at_lines,
)


def model(functions, state=None):
    return {"contract": {"name": "Tok", "functions": functions, "state": state or {}}}


def fn(name, params, mutability="nonpayable", visibility="external"):
    return {
        "name": name,
        "visibility": visibility,
        "mutability": mutability,
        "params": [{"name": n, "type": t} for n, t in params],
        "loops": [],
    }


def harness(functions, **kwargs):
    source, mapping = generate_sequence_harness(
        model(functions),
        contract_name="Tok",
        import_path="src/Tok.sol",
        pragma="0.8.19",
        **kwargs,
    )
    return source, mapping


class TestTypes:
    def test_data_location_is_removed(self):
        assert clean_type("uint256[] calldata") == "uint256[]"
        assert clean_type("string memory") == "string"
        assert clean_type("address payable") == "address payable"


class TestHarness:
    def test_every_state_changing_function_gets_a_helper(self):
        source, mapping = harness([fn("mint", [("to", "address"), ("amount", "uint256")]), fn("burn", [("a", "uint256")])])
        assert sorted(mapping.values()) == ["burn", "mint"]
        assert "uut.mint(_someone(_draw(seed, 0)), _amount(_draw(seed, 1)))" in source

    def test_views_and_internal_functions_are_not_called(self):
        _, mapping = harness([fn("peek", [], "view"), fn("_hidden", [], visibility="internal")])
        assert mapping == {}

    def test_struct_parameters_leave_the_function_out(self):
        _, mapping = harness([fn("setFee", [("f", "struct Tok.Fee calldata")])])
        assert mapping == {}

    def test_enum_and_contract_types_are_qualified_through_the_import(self):
        source, _ = harness([fn("setPhase", [("p", "enum Tok.Phase")]), fn("setToken", [("t", "contract IERC20")])])
        assert "M.Tok.Phase(0)" in source
        assert "M.IERC20(payable(_someone(_draw(seed, 0))))" in source

    def test_payable_function_sends_value(self):
        source, _ = harness([fn("buy", [], "payable")])
        assert "uut.buy{value: _draw(seed, 99) % 1 ether}()" in source

    def test_recorded_constructor_arguments_deploy_from_creation_code(self):
        source, _ = harness([], deploy_args="00ff")
        assert 'abi.encodePacked(type(M.Tok).creationCode, hex"00ff")' in source

    def test_empty_recorded_arguments_fall_back_to_literal_arguments(self):
        source, _ = harness([], deploy_args="", constructor_args='"invsol", 10')
        assert 'uut = new M.Tok("invsol", 10);' in source
        assert "creationCode" not in source

    def test_arguments_without_literals_deploy_from_creation_code(self):
        source, _ = harness([], deploy_args="", constructor_args=None)
        assert 'abi.encodePacked(type(M.Tok).creationCode, hex"");' in source
        assert "new M.Tok(" not in source

    def test_skipped_helpers_are_omitted(self):
        source, mapping = harness([fn("a", []), fn("b", [])], skip={1})
        assert list(mapping.values()) == ["b"]
        assert "_call1(" not in source

    def test_error_lines_map_to_the_enclosing_helper(self):
        source, _ = harness([fn("a", []), fn("b", [])])
        line = next(i for i, text in enumerate(source.splitlines(), 1) if "uut.b(" in text)
        assert helpers_at_lines(source, [line]) == {2}

    def test_pre_08_harness_enables_the_abi_v2_coder(self):
        source, _ = harness([], checked=False)
        assert "pragma experimental ABIEncoderV2;" in source


class TestLegacyTarget:
    def target(self, **kwargs):
        from testcrafter.synthesis.bridge import Helper, LegacyTarget

        helpers = [Helper(name="Log", artifact="Bank.sol:Log")]
        constructor = kwargs.pop("constructor", {"params": [{"name": "_log", "type": "address"}], "mutability": "nonpayable"})
        return LegacyTarget(artifact="Bank.sol:Bank", constructor=constructor, helpers=helpers)

    def test_a_deposit_and_a_withdrawal_of_the_same_entry_run_as_one_caller(self):
        deposit = fn("deposit", [("lock", "uint256")], "payable")
        withdraw = fn("withdraw", [("amount", "uint256")])
        for f in (deposit, withdraw):
            f["storage_reads"] = [{"var": "balances", "key": "msg.sender", "kind": None}]
        source, _ = harness([deposit, withdraw], legacy=self.target())
        index = re.search(r"function test_dependent_calls\(\) public \{\s*_call(\d+)\(", source).group(1)
        helper = source[source.index(f"function _call{index}(uint256 seed)"):]
        helper = helper[: helper.index("\n    }")]
        assert '_send(10 ether, abi.encodeWithSignature("deposit(uint256)", uint256(0)));' in helper
        assert helper.count('_send(0, abi.encodeWithSignature("withdraw(uint256)", uint256(1)));') == 2
        assert helper.count("_as(who);") == 3

    def test_no_dependent_test_without_a_shared_sender_entry(self):
        source, _ = harness([fn("deposit", [], "payable"), fn("withdraw", [("amount", "uint256")])], legacy=self.target())
        assert "test_dependent_calls" not in source

    def test_harness_stays_0_8_and_does_not_import_the_contract(self):
        source, _ = harness([fn("deposit", [], "payable")], legacy=self.target())
        assert "pragma solidity >=0.8.13 <0.9.0;" in source
        assert "src/Tok.sol" not in source
        assert "address internal uut;" in source

    def test_helpers_are_deployed_and_passed_by_parameter_name(self):
        source, _ = harness([], legacy=self.target())
        assert 'helper0 = _deploy("Bank.sol:Log", abi.encode(), 0);' in source
        assert 'uut = _deploy("Bank.sol:Bank", abi.encode(helper0), 0);' in source
        assert "return helper0;" in source

    def test_a_setter_taking_the_helper_is_called_after_deployment(self):
        source, _ = harness([fn("SetLogFile", [("_log", "address")])], legacy=self.target())
        setup = source[source.index("function setUp"):source.index("function onERC721Received")]
        assert '_send(0, abi.encodeWithSignature("SetLogFile(address)", helper0));' in setup

    def test_empty_recorded_arguments_give_literal_arguments_to_the_bytecode(self):
        source, _ = harness([], legacy=self.target(), deploy_args="")
        assert 'uut = _deploy("Bank.sol:Bank", abi.encode(helper0), 0);' in source
        assert 'hex""' not in source

    def test_payable_constructor_is_funded(self):
        target = self.target(constructor={"params": [], "mutability": "payable"})
        source, _ = harness([], legacy=target)
        assert 'uut = _deploy("Bank.sol:Bank", bytes(""), 1 ether);' in source

    def test_calls_are_abi_encoded_with_canonical_types(self):
        source, _ = harness(
            [fn("put", [("who", "contract Log"), ("stage", "enum Bank.Stage"), ("amount", "uint")], "payable")],
            legacy=self.target(),
        )
        assert (
            '_send(_value(_draw(seed, 99)), abi.encodeWithSignature("put(address,uint8,uint256)", '
            "_someone(_draw(seed, 0)), uint8(0), _amount(_draw(seed, 2))));"
        ) in source

    def test_role_getter_is_read_through_a_static_call(self):
        model_ = {
            "contract": {
                "name": "Tok",
                "functions": [fn("sweep", []), {"name": "owner", "visibility": "public", "mutability": "view",
                                                "params": [], "returns": [{"type": "address"}],
                                                "synthetic": True, "loops": []}],
                "state": {"variables": [{"name": "owner", "type": "address", "visibility": "public"}]},
                "access_control": [{"function": "sweep", "modifier": "onlyOwner", "role": "owner"}],
            }
        }
        source, _ = generate_sequence_harness(
            model_, contract_name="Tok", import_path="src/Tok.sol", pragma="0.4.24", legacy=self.target()
        )
        assert "uut.owner()" not in source
        assert '_as(_addressAt("owner()"));' in source
        assert "vm.prank(who, who);" in source

    def test_a_literal_sender_check_is_met_with_that_account(self):
        sweep = fn("sweep", [])
        sweep["requires"] = ["msg.sender == 0x9797055B68C5DadDE6b3c7d5D80C9CFE2eecE6c9"]
        model_ = {"contract": {"name": "Tok", "functions": [sweep], "state": {"variables": []}}}
        source, _ = generate_sequence_harness(
            model_, contract_name="Tok", import_path="src/Tok.sol", pragma="0.4.24", legacy=self.target()
        )
        number = int("9797055B68C5DadDE6b3c7d5D80C9CFE2eecE6c9", 16)
        assert f"_as(address(uint160({number})));" in source

    def test_time_passes_between_rounds(self):
        source, _ = harness([fn("deposit", [], "payable")], legacy=self.target())
        assert "vm.warp(block.timestamp + 1 weeks);" in source

    def test_fallback_is_reached_with_empty_calldata(self):
        source, mapping = harness([fn("fallback", [], "payable", visibility="public")], legacy=self.target())
        assert "fallback" in mapping.values()
        assert '(bool done, ) = uut.call{value: _value(_draw(seed, 99))}("");' in source
