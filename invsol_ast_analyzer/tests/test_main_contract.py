from invsol_ast.pipeline import _drop_overridden, _restrict_to_main, _state_access


def contract(cid, name, bases, nodes=(), kind="contract"):
    return {"id": cid, "name": name, "contractKind": kind, "linearizedBaseContracts": bases, "nodes": list(nodes)}


def var(name, visibility="internal"):
    return {"nodeType": "VariableDeclaration", "stateVariable": True, "name": name, "visibility": visibility}


def norm():
    return {
        "source": "Token.sol",
        "contracts": [
            contract(1, "IERC20", [1], kind="interface"),
            contract(2, "SafeMath", [2], kind="library"),
            contract(3, "ERC20", [3, 1], [var("_balances", "private"), var("_name")]),
            contract(4, "Token", [4, 3, 1], [var("maxWallet", "public")]),
            contract(5, "Helper", [5]),
        ],
    }


class TestMainContract:
    def test_only_the_main_contract_and_its_bases_remain(self):
        n = norm()
        order = _restrict_to_main(n, "Token")
        assert order == ["Token", "ERC20"]
        assert [c["name"] for c in n["contracts"]] == ["Token", "ERC20"]

    def test_overridden_definitions_are_marked_not_removed(self):
        funcs = [
            {"contract": "ERC20", "name": "transfer", "params": [{"type": "address"}, {"type": "uint256"}]},
            {"contract": "Token", "name": "transfer", "params": [{"type": "address"}, {"type": "uint256"}]},
            {"contract": "Token", "name": "transfer", "params": [{"type": "address"}, {"type": "uint256"}, {"type": "bytes"}]},
        ]
        marked = _drop_overridden(funcs, ["Token", "ERC20"])
        assert [(f["contract"], len(f["params"]), f["overridden"]) for f in marked] == [
            ("ERC20", 2, True),
            ("Token", 2, False),
            ("Token", 3, False),
        ]

    def test_base_functions_cannot_see_derived_or_private_state(self):
        n = norm()
        by_id = {c["id"]: c for c in n["contracts"]}
        access = _state_access([by_id[4], by_id[3]], by_id)
        assert access["ERC20"] == ["_balances", "_name"]
        assert access["Token"] == ["maxWallet", "_name"]
