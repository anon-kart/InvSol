#!/usr/bin/env python3
"""Recalculate InvSol scenario recall from RQ5_Plain_Property_List.xlsx.

The source records each property's total detections and misses across 30
evaluations. A property may be included in more than one scenario. Results
are calculated separately per scenario, not by summing unique contracts.
This workbook contains aggregate per-property counts, not individual
run outcomes or Trace2Inv results. No analysis tools are executed.
"""
import argparse
import csv
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from openpyxl import load_workbook

HEADERS = (
    "Contract ID", "Contract name", "Scenario", "Property ID",
    "Scope / location", "Property", "Predicate", "Detections / 30",
    "Misses / 30", "Status",
)
RUNS = 30


def count(value, location):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{location}: expected an integer count")
    if not 0 <= value <= RUNS or value != int(value):
        raise ValueError(f"{location}: count must be an integer from 0 to {RUNS}")
    return int(value)


def calculate(path):
    book = load_workbook(path, read_only=True, data_only=False)
    groups = defaultdict(list)
    keys = set()
    contracts = set()
    property_ids = set()
    scenario_names = {}
    try:
        sheet = book["Property list"]
        rows = iter(sheet.values)
        next(rows)  # title
        if tuple(next(rows)) != HEADERS:
            raise ValueError("Unexpected property list headers")
        for line, row in enumerate(rows, 3):
            if all(x is None for x in row):
                continue
            if len(row) != len(HEADERS):
                raise ValueError(f"Row {line}: unexpected column count")
            cid, name, scenario, pid, scope, description, pred, hits, misses, status = row
            if any(not isinstance(x, str) or not x.strip() for x in (cid, name, scenario, pid)):
                raise ValueError(f"Row {line}: missing contract, scenario or property ID")
            number, sep, title = scenario.partition(" - ")
            if not sep or not number.isdigit() or not title:
                raise ValueError(f"Row {line}: invalid scenario")
            sid = int(number)
            if sid in scenario_names and scenario_names[sid] != title:
                raise ValueError(f"Row {line}: conflicting scenario name")
            scenario_names[sid] = title
            key = (sid, cid, pid)
            if key in keys:
                raise ValueError(f"Row {line}: duplicate scenario/contract/property: {key}")
            keys.add(key)
            h = count(hits, f"Row {line}, detections")
            m = count(misses, f"Row {line}, misses")
            if h + m != RUNS:
                raise ValueError(f"Row {line}: detections + misses must equal {RUNS}")
            expected_status = ("status: all detected" if h == RUNS else
                               "status: all missed" if h == 0 else
                               "status: partial detection")
            if status != expected_status:
                raise ValueError(f"Row {line}: status disagrees with counts")
            contracts.add(cid)
            property_ids.add((cid, pid))
            groups[sid].append((cid, h, m))
    finally:
        book.close()
    if set(groups) != set(range(1, 16)):
        raise ValueError("Expected all 15 scenarios")
    if len(contracts) != 44:
        raise ValueError(f"Expected 44 distinct contracts; found {len(contracts)}")
    fields = []
    for sid, group in sorted(groups.items()):
        n = len(group)
        hits = sum(x[1] for x in group)
        misses = sum(x[2] for x in group)
        denom = n * RUNS
        percent = (Decimal(hits) * 100 / Decimal(denom)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)
        fields.append({
            "scenario_id": sid,
            "scenario": scenario_names[sid],
            "contracts_in_scenario": len({x[0] for x in group}),
            "reference_property_instances": n,
            "invsol_detections": hits,
            "invsol_misses": misses,
            "property_evaluations": denom,
            "invsol_recall_percent": str(percent),
        })
    return fields, len(contracts), len(property_ids), len(keys)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path, nargs="?",
                        default=Path(__file__).resolve().with_name("RQ5_Plain_Property_List.xlsx"))
    parser.add_argument("--csv", type=Path, help="Optional output CSV")
    args = parser.parse_args()
    results, n_contracts, n_properties, n_instances = calculate(args.workbook)
    print(f"Distinct contracts: {n_contracts}; distinct contract/property IDs: "
          f"{n_properties}; scenario property instances: {n_instances}")
    print(f"{'Scenario':<53} {'M_s':>5} {'InvSol successes/evaluations (%)':>34}")
    for row in results:
        fraction = (f"{row['invsol_detections']}/{row['property_evaluations']}"
                    f" ({row['invsol_recall_percent']}%)")
        print(f"{row['scenario']:<53} {row['reference_property_instances']:>5} {fraction:>34}")
    print("InvSol only: calculated from recorded per-property detection totals.")
    if args.csv:
        with args.csv.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(results[0]))
            writer.writeheader()
            writer.writerows(results)


if __name__ == "__main__":
    main()
