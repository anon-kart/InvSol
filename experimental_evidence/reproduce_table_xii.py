#!/usr/bin/env python3
"""Recalculate RQ5 Table XII from the supplied Excel workbook.

Usage:
    python reproduce_table_xii.py rq5_run_matrix.xlsx

Dependency: openpyxl (python -m pip install openpyxl).

InvSol percentages are calculated from the recorded outcomes
across 30 experimental runs in the RUNS matrix. Trace2Inv percentages
are calculated from the corresponding aggregate experimental counts
in the Table XII sheet. This script recalculates the reported
percentages from the supplied experimental records.
"""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from openpyxl import load_workbook


def integer(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field}: expected an integer, got {value!r}")
    if value != int(value):
        raise ValueError(f"{field}: expected an integer, got {value!r}")
    return int(value)


def percent(hits, evaluations):
    return (Decimal(100) * Decimal(hits) / Decimal(evaluations)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", nargs="?", type=Path,
                        default=Path("rq5_run_matrix.xlsx"))
    args = parser.parse_args()
    workbook = load_workbook(args.workbook, read_only=True, data_only=False)

    counts = Counter()
    successes = defaultdict(lambda: [0] * 30)
    property_ids = set()
    contracts = set()
    run_sheet = workbook["RUNS"]
    headers = next(run_sheet.iter_rows(min_row=6, max_row=6, values_only=True))
    if list(headers[9:39]) != [f"RUN {i:02}" for i in range(1, 31)]:
        raise ValueError("Expected exactly 30 run columns (RUN 01 through RUN 30).")
    for row_number, row in enumerate(
        run_sheet.iter_rows(min_row=7, max_col=39, values_only=True), start=7
    ):
        if not row[3]:
            continue
        scenario = integer(row[1], f"RUNS row {row_number}: scenario")
        property_id = row[3]
        if property_id in property_ids:
            raise ValueError(f"Duplicate property ID: {property_id}")
        property_ids.add(property_id)
        contracts.add(row[2])
        runs = [integer(v, f"{property_id}: run {i}")
                for i, v in enumerate(row[9:39], start=1)]
        if len(runs) != 30 or any(v not in (0, 1) for v in runs):
            raise ValueError(f"{property_id}: expected 30 binary outcomes")
        counts[scenario] += 1
        for i, value in enumerate(runs):
            successes[scenario][i] += value

    # Read only the reported aggregates, not Excel's cached formulas.
    # InvSol's displayed numerator is calculated independently above.
    reported = {}
    for row in workbook["Table XII"].iter_rows(min_row=6, max_row=20,
                                               values_only=True):
        scenario = integer(row[1], "Table XII scenario ID")
        if scenario in reported:
            raise ValueError(f"Duplicate scenario: {scenario}")
        reported[scenario] = (
            row[2],
            integer(row[3], "Reported reference property count"),
            integer(row[4], "Reported InvSol successes"),
            integer(row[5], "Reported evaluations"),
            integer(row[7], "Reported Trace2Inv successes"),
        )
    workbook.close()
    if set(counts) != set(reported):
        raise ValueError("Scenario IDs in RUNS and Table XII do not match.")

    print(f"Contracts: {len(contracts)}; reference properties: {len(property_ids)}")
    print(f"{'Scenario':<52} {'M_s':>4} {'Trace2Inv (aggregate)':>25} {'InvSol (matrix)':>24}")
    print("-" * 111)
    for scenario in sorted(reported):
        name, reported_m, reported_hits, reported_denom, trace_hits = reported[scenario]
        m = counts[scenario]
        denom = m * 30
        invsol_hits = sum(successes[scenario])
        if (m, invsol_hits, denom) != (reported_m, reported_hits, reported_denom):
            raise ValueError(f"Scenario {scenario}: matrix and reported totals differ.")
        if not 0 <= trace_hits <= denom:
            raise ValueError(f"Scenario {scenario}: invalid Trace2Inv aggregate.")
        trace = f"{trace_hits}/{denom} ({percent(trace_hits, denom)}%)"
        invsol = f"{invsol_hits}/{denom} ({percent(invsol_hits, denom)}%)"
        print(f"{name:<52} {m:>4} {trace:>25} {invsol:>24}")

    print(f"\nAll {len(reported)} scenario totals reconcile with the workbook.")
    print("InvSol: calculated from supplied matrix; Trace2Inv: aggregate counts only.")
    print("This script checks the numerical consistency of the supplied experimental records and aggregate counts.")


if __name__ == "__main__":
    main()
