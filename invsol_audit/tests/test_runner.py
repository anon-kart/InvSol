import importlib.util
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[2] / "scripts" / "run_rq5.py"


def runner():
    spec = importlib.util.spec_from_file_location("run_rq5", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_forge_failures_keep_the_head_and_the_failure_lines(tmp_path):
    trace = tmp_path / "foundry_traces.txt"
    body = [f"Compiling {i}" for i in range(50)]
    body += ["Ran 2 tests for test/Demo.t.sol:DemoTest", "  [Return] 1", "[FAIL: setUp() failed: EvmError: Revert] setUp() (gas: 0)"]
    body += ["    ├─ [0] Demo::constructor() ← [Revert] EvmError: Revert", "Suite result: FAILED. 0 passed; 2 failed"]
    trace.write_text("\n".join(body) + "\n")
    target = tmp_path / "forge_failures.txt"
    runner().keep_forge_failures(trace, target)
    kept = target.read_text().splitlines()
    assert kept[0] == "Compiling 0" and kept[39] == "Compiling 39" and kept[40] == "..."
    assert "[FAIL: setUp() failed: EvmError: Revert] setUp() (gas: 0)" in kept
    assert "Suite result: FAILED. 0 passed; 2 failed" in kept
    assert "  [Return] 1" not in kept and "Compiling 45" not in kept


def test_no_trace_writes_nothing(tmp_path):
    target = tmp_path / "forge_failures.txt"
    runner().keep_forge_failures(tmp_path / "missing.txt", target)
    assert not target.exists()


def test_redact_replaces_the_rpc_url_in_kept_files(tmp_path):
    secret = "https://mainnet.example.io/v3/0123456789abcdef"
    (tmp_path / "run.log").write_text(f"[FX] command forge test --fork-url {secret}\nok\n")
    (tmp_path / "audit.json").write_text('{"url": "%s"}' % secret)
    (tmp_path / "trace.bin").write_bytes(secret.encode())
    runner().redact(tmp_path, secret)
    assert secret not in (tmp_path / "run.log").read_text()
    assert "<ETH_RPC_URL>" in (tmp_path / "run.log").read_text()
    assert secret not in (tmp_path / "audit.json").read_text()
    assert (tmp_path / "trace.bin").read_bytes() == secret.encode()


def test_redact_ignores_an_empty_secret(tmp_path):
    (tmp_path / "run.log").write_text("ok\n")
    runner().redact(tmp_path, "")
    assert (tmp_path / "run.log").read_text() == "ok\n"
