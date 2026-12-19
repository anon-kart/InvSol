import time

from invsol_postcond.logs_parser import parse_foundry_logs


def test_long_hex_lines_do_not_slow_the_parser_down():
    blob = "    │   └─ ← [Return] 0x" + "0" * 40000
    data = "    │   ├─ [0] console::log(\"x\", 0x" + "ab" * 20000 + ") [staticcall]"
    text = "\n".join(["  [123] RubixiTest::test_x(1)", "    ├─ [2345] Rubixi::addPayout(3)", data, blob] * 5)
    started = time.time()
    found = parse_foundry_logs(text)
    assert time.time() - started < 2
    assert "Rubixi::addPayout" in found
