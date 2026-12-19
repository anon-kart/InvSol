import re

from testcrafter.instrument.combined import instrument
from testcrafter.instrument.legacy_solidity import (
    LEGACY_IMPORT_LINE,
    function_scoped_locals,
    legacy_console_source,
    needs_legacy_console,
)
from testcrafter.synthesis.bridge import canonical_type, helpers_from_ast


class TestPragmas:
    def test_contracts_that_forge_std_console_cannot_serve(self):
        assert needs_legacy_console("pragma solidity ^0.4.24;")
        assert needs_legacy_console("pragma solidity 0.8.12;")
        assert needs_legacy_console("pragma solidity >=0.5.0 <0.7.0;")
        assert not needs_legacy_console("pragma solidity ^0.8.13;")
        assert not needs_legacy_console("pragma solidity >=0.6.0 <0.9.0;")
        assert not needs_legacy_console("contract C {}")

    def test_function_scoped_locals_before_0_5(self):
        assert function_scoped_locals("pragma solidity ^0.4.19;")
        assert function_scoped_locals("pragma solidity 0.4.25;")
        assert not function_scoped_locals("pragma solidity ^0.5.0;")
        assert not function_scoped_locals("pragma solidity >=0.4.22 <0.9.0;")


class TestConsole:
    def test_the_library_matches_forge_std_overloads(self):
        source = legacy_console_source()
        assert "pragma solidity >=0.4.22 <0.8.13;" in source
        assert 'abi.encodeWithSignature("log(string,uint256)", p0, p1)' in source
        assert 'abi.encodeWithSignature("log(string,address,uint256)", p0, p1, p2)' in source
        assert 'abi.encodeWithSignature("log(string,int256)", p0, p1)' in source
        assert len(re.findall(r"function log\(", source)) == 5 + 16 + 1 + 64

    def test_probes_in_an_old_contract_import_the_local_library_and_share_one_counter(self):
        source = (
            "pragma solidity ^0.4.24;\n"
            "contract C {\n"
            "    uint[] a;\n"
            "    uint[] b;\n"
            "    function f() public {\n"
            "        a.push(1);\n"
            "    }\n"
            "}\n"
        )
        start = source.index("function f()")
        body = source.index("{", start)
        end = source.index("}", body) + 1
        ir = {
            "contract": {
                "name": "C",
                "functions": [
                    {"name": "f", "visibility": "public", "mutability": "nonpayable", "params": [],
                     "body_src": f"{body}:{end - body}:0", "return_srcs": []}
                ],
                "state": {"variables": [{"name": "a", "type": "uint256[]"}, {"name": "b", "type": "uint256[]"}]},
            }
        }
        out, _ = instrument(source, ir, loops=False)
        assert LEGACY_IMPORT_LINE in out
        assert out.count("uint256 __invsol_p;") == 1
        assert out.count("for (__invsol_p = 0;") == 4
        assert "for (uint256 _p" not in out


class TestHelpers:
    def unit(self):
        log = {"nodeType": "ContractDefinition", "id": 1, "name": "Log", "contractKind": "contract",
               "linearizedBaseContracts": [1], "nodes": []}
        other = {"nodeType": "ContractDefinition", "id": 2, "name": "Attacker", "contractKind": "contract",
                 "linearizedBaseContracts": [2], "nodes": []}
        bank = {
            "nodeType": "ContractDefinition", "id": 3, "name": "Bank", "contractKind": "contract",
            "linearizedBaseContracts": [3],
            "nodes": [
                {"nodeType": "VariableDeclaration", "name": "TransferLog",
                 "typeDescriptions": {"typeString": "contract Log"}},
            ],
        }
        return [{"nodeType": "SourceUnit", "nodes": [log, other, bank]}]

    def test_only_contracts_the_target_refers_to_are_helpers(self):
        helpers = helpers_from_ast(self.unit(), "Bank", "Bank.sol")
        assert [(h.name, h.artifact) for h in helpers] == [("Log", "Bank.sol:Log")]

    def test_canonical_types(self):
        assert canonical_type("contract Log") == "address"
        assert canonical_type("enum Bank.Stage") == "uint8"
        assert canonical_type("address payable") == "address"
        assert canonical_type("uint256[] memory") == "uint256[]"
        assert canonical_type("struct Bank.Holder") is None
