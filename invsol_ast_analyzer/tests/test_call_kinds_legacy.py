from invsol_ast.ast.call_kinds import classify_call


def sender():
    return {"nodeType": "MemberAccess", "memberName": "sender",
            "expression": {"nodeType": "Identifier", "name": "msg"},
            "typeDescriptions": {"typeString": "address"}}


def member(name, base, type_string):
    return {"nodeType": "MemberAccess", "memberName": name, "expression": base,
            "typeDescriptions": {"typeString": type_string}}


def test_a_legacy_call_with_value_on_the_sender_hands_over_control():
    call = member("call", sender(), "function () payable returns (bool)")
    value = {"nodeType": "FunctionCall", "expression": member("value", call, "function (uint256) returns (function () payable returns (bool))"),
             "arguments": [], "typeDescriptions": {"typeString": "function () payable returns (bool)"}}
    outer = {"nodeType": "FunctionCall", "expression": value, "arguments": [], "typeDescriptions": {"typeString": "bool"}}
    info = classify_call(outer)
    assert (info["kind"], info["external"]) == ("low_level", True)


def test_a_transfer_to_the_sender_is_external_but_msg_members_are_not():
    transfer = {"nodeType": "FunctionCall", "expression": member("transfer", sender(), "function (uint256)"),
                "arguments": [], "typeDescriptions": {"typeString": "tuple()"}}
    assert classify_call(transfer)["kind"] == "transfer"
    encode = {"nodeType": "FunctionCall",
              "expression": member("encode", {"nodeType": "Identifier", "name": "abi"}, "function () pure returns (bytes memory)"),
              "arguments": [], "typeDescriptions": {"typeString": "bytes memory"}}
    assert classify_call(encode)["external"] is False


def test_call_options_are_looked_through():
    call = member("call", sender(), "function (bytes memory) payable returns (bool,bytes memory)")
    options = {"nodeType": "FunctionCallOptions", "expression": call, "names": ["value"], "options": []}
    outer = {"nodeType": "FunctionCall", "expression": options, "arguments": [], "typeDescriptions": {"typeString": "tuple(bool,bytes memory)"}}
    assert classify_call(outer)["kind"] == "low_level"
