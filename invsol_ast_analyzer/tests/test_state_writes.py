from invsol_ast.ast.extractor_effects import extract_function_effects
from invsol_ast.ast.extractor_require import extract_branch_conditions
from invsol_ast.ast.extractor_state import fixed_by_code


def ident(name):
    return {"nodeType": "Identifier", "name": name}


def program(functions, variables=()):
    nodes = [dict(v, nodeType="VariableDeclaration", stateVariable=True) for v in variables] + list(functions)
    return {"contracts": [{"name": "Wallet", "nodeType": "ContractDefinition", "nodes": nodes}]}


def function(name, *statements):
    return {"nodeType": "FunctionDefinition", "name": name, "kind": "function",
            "body": {"nodeType": "Block", "statements": list(statements)}}


def test_an_increment_and_a_delete_are_state_writes():
    body = [
        {"nodeType": "ExpressionStatement", "expression": {"nodeType": "UnaryOperation", "operator": "++", "subExpression": ident("count")}},
        {"nodeType": "ExpressionStatement", "expression": {"nodeType": "UnaryOperation", "operator": "delete", "subExpression": ident("owner")}},
    ]
    effects = extract_function_effects(program([function("bump", *body)]), {"count": "uint256", "owner": "address"})
    written = {w["var"] for w in effects[("Wallet", "bump")]["storage_writes"]}
    assert written == {"count", "owner"}


def test_if_conditions_are_listed_by_function():
    check = {"nodeType": "BinaryOperation", "operator": "==",
             "leftExpression": {"nodeType": "MemberAccess", "memberName": "sender", "expression": ident("msg")},
             "rightExpression": ident("owner")}
    end = function("end", {"nodeType": "IfStatement", "condition": check, "trueBody": {"nodeType": "Block", "statements": []}})
    assert extract_branch_conditions(program([end])) == {"end": ["(msg.sender == owner)"]}


def test_constant_and_immutable_state_is_fixed_by_the_code():
    variables = [{"name": "sig", "constant": True}, {"name": "limit", "mutability": "immutable"}, {"name": "owner"}]
    assert fixed_by_code(program([], variables)) == ["sig", "limit"]
