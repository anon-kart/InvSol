from __future__ import annotations

from typing import Dict, List, Mapping


def call_success_postconditions(outcomes: Mapping[str, Mapping[int, List[bool]]]) -> Dict[str, List[str]]:
    """
    Postconditions saying that a discarded low-level call succeeded.

    The probe logs the success flag of every call, send or delegatecall whose
    result the function ignores. Once a run has seen such a call succeed,
    succeeded(offset) is proposed as a postcondition of its function. Failed
    runs do not withdraw it: the fuzzer often aims these calls at accounts that
    reject them, and whether a failure can go unnoticed is the question the
    auditor answers. It refutes the postcondition whenever the call can fail
    while the function still returns, which is the case exactly when nothing
    checks the result.
    """
    out: Dict[str, List[str]] = {}
    for function, sites in sorted(outcomes.items()):
        for offset, values in sorted(sites.items()):
            if any(values):
                out.setdefault(function, []).append(f"succeeded({int(offset)})")
    return out
