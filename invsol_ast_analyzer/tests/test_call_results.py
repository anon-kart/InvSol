from invsol_ast.ast.call_results import discarded_low_level_calls


def member(name, base_type, src="10:20:0"):
    return {"nodeType": "MemberAccess", "memberName": name, "src": src,
            "expression": {"nodeType": "Identifier", "name": "to", "typeDescriptions": {"typeString": base_type}},
            "typeDescriptions": {"typeString": "function () payable returns (bool)"}}


def statement(call, src="10:25:0"):
    return {"nodeType": "ExpressionStatement", "src": src, "expression": call}


def test_legacy_value_option_is_seen_through():
    value = {"nodeType": "MemberAccess", "memberName": "value", "expression": member("call", "address"),
             "typeDescriptions": {"typeString": "function (uint256) returns (function () payable returns (bool))"}}
    inner = {"nodeType": "FunctionCall", "expression": value, "arguments": [],
             "typeDescriptions": {"typeString": "function () payable returns (bool)"}}
    outer = {"nodeType": "FunctionCall", "expression": inner, "arguments": [], "src": "10:24:0",
             "typeDescriptions": {"typeString": "bool"}}
    found = discarded_low_level_calls({"nodeType": "Block", "statements": [statement(outer)]})
    assert found == [{"src": "10:25:0", "call_src": "10:24:0", "kind": "call", "result": "bool"}]


def test_send_on_a_contract_receiver_or_a_transfer_is_ignored():
    transfer = {"nodeType": "FunctionCall", "expression": member("transfer", "address"), "src": "1:2:0",
                "typeDescriptions": {"typeString": "tuple()"}}
    token = {"nodeType": "FunctionCall", "expression": member("send", "contract Token"), "src": "3:2:0",
             "typeDescriptions": {"typeString": "bool"}}
    found = discarded_low_level_calls({"nodeType": "Block", "statements": [statement(transfer), statement(token)]})
    assert found == []
