import time

import pytest

z3 = pytest.importorskip("z3")

from invsol_audit import verify


def test_queries_after_the_deadline_are_unknown_without_solving():
    checker = verify.SourceVerifier.__new__(verify.SourceVerifier)
    checker.timeout_ms = 3000
    x = z3.Int("x")
    try:
        verify.set_deadline(time.time() - 1)
        before = verify.SOLVER_STATS["skipped"]
        assert checker._check(x * x >= 0)[0] == z3.unknown
        assert verify.SOLVER_STATS["skipped"] == before + 1
        verify.set_deadline(time.time() + 60)
        assert checker._check(x * x >= 0)[0] == z3.unsat
    finally:
        verify.set_deadline(None)


def test_queries_over_the_memory_limit_are_unknown_without_solving():
    from invsol_audit import symexec

    checker = verify.SourceVerifier.__new__(verify.SourceVerifier)
    checker.timeout_ms = 3000
    x = z3.Int("x")
    assert symexec.resident_mb() > 1
    try:
        symexec.set_memory_limit(1)
        assert checker._check(x * x >= 0)[0] == z3.unknown
    finally:
        symexec.set_memory_limit(None)
    assert checker._check(x * x >= 0)[0] == z3.unsat
