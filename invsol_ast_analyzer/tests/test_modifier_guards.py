from invsol_ast.ast.extractor_require import extract_modifier_guards, extract_modifier_requires


def ident(name):
    return {"nodeType": "Identifier", "name": name}


def sender():
    return {"nodeType": "MemberAccess", "memberName": "sender", "expression": ident("msg")}


def compare(op, left, right):
    return {"nodeType": "BinaryOperation", "operator": op, "leftExpression": left, "rightExpression": right}


def placeholder():
    return {"nodeType": "PlaceholderStatement"}


def throw():
    return {"nodeType": "Throw"}


def modifier(name, *statements):
    return {"nodeType": "ModifierDefinition", "name": name, "body": {"nodeType": "Block", "statements": list(statements)}}


def program(*modifiers):
    return {"contracts": [{"name": "Wallet", "nodeType": "ContractDefinition", "nodes": list(modifiers)}]}


def test_a_modifier_that_skips_the_body_is_a_guard_not_a_require():
    ast = program(modifier("onlyowner", {"nodeType": "IfStatement", "condition": compare("==", sender(), ident("creator")),
                                         "trueBody": placeholder()}))
    assert extract_modifier_guards(ast) == {"onlyowner": ["(msg.sender == creator)"]}
    assert extract_modifier_requires(ast) == {}


def test_a_modifier_that_throws_requires_the_opposite_condition():
    ast = program(modifier("onlyOwner",
                           {"nodeType": "IfStatement", "condition": compare("!=", sender(), ident("owner")), "trueBody": throw()},
                           placeholder()))
    assert extract_modifier_requires(ast)["onlyOwner"] == ["(msg.sender == owner)"]
    assert extract_modifier_guards(ast) == {}


def test_an_else_branch_that_throws_makes_the_guard_a_require():
    ast = program(modifier("onlyOwner", {"nodeType": "IfStatement", "condition": compare("==", sender(), ident("owner")),
                                         "trueBody": {"nodeType": "Block", "statements": [placeholder()]},
                                         "falseBody": throw()}))
    assert extract_modifier_requires(ast)["onlyOwner"] == ["(msg.sender == owner)"]
    assert extract_modifier_guards(ast) == {}
