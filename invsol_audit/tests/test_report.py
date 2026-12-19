import json

from invsol_audit.report import final_report, read_loopsynth


LOOP = {
    "loop_id": "C.f#loop0",
    "src": "20:30:0",
    "bounds": {"index": "i", "lower": "0", "upper": "n"},
    "body_summary": {"indices": ["i"], "has_unchecked": False},
}

IR = {
    "contract": {
        "name": "C",
        "functions": [{"name": "f", "loops": [LOOP], "synthetic": False}],
    }
}

SOURCE = b"contract C {\n  function f(uint n) external {\n    for (uint i = 0; i < n; i++) {}\n  }\n}\n"


def write_strategies(tmp_path, mutations):
    folder = tmp_path / "loopsynth"
    folder.mkdir()
    (folder / "f.strategies.json").write_text(
        json.dumps({"method": "f", "strategies": {"boundary_adjustment": {"mutations": mutations}}})
    )
    return folder


class TestReport:
    def test_only_verified_candidates_are_reported(self, tmp_path):
        folder = write_strategies(tmp_path, ["i <= n", "i == n"])
        report = final_report(IR, {}, {}, folder, SOURCE, checked=True)
        exprs = [r["expr"] for r in report["reported"]]
        assert exprs == ["i <= n"]
        assert report["strategies"]["boundary_adjustment"] == {"candidates": 2, "verified": 1}

    def test_audited_relations_carry_function_and_line(self, tmp_path):
        audit = {"verdicts": [{"loop_id": "C.f#loop0", "invariant": "i <= n", "status": "verified"}]}
        report = final_report(IR, audit, {}, tmp_path / "none", SOURCE, checked=True)
        record = report["reported"][0]
        assert record["function"] == "f"
        assert record["line"] == 2

    def test_refuted_relations_are_left_out(self, tmp_path):
        audit = {"verdicts": [{"loop_id": "C.f#loop0", "invariant": "i == n", "status": "refuted"}]}
        report = final_report(IR, audit, {}, tmp_path / "none", SOURCE, checked=True)
        assert report["reported"] == []

    def test_duplicates_across_sources_are_reported_once(self, tmp_path):
        folder = write_strategies(tmp_path, ["i <= n"])
        audit = {"verdicts": [{"loop_id": "C.f#loop0", "invariant": "i <= n", "status": "verified"}]}
        report = final_report(IR, audit, {}, folder, SOURCE, checked=True)
        assert len(report["reported"]) == 1

    def test_ghost_counter_is_flagged(self, tmp_path):
        audit = {"verdicts": [{"loop_id": "C.f#loop0", "invariant": "i == iterations - 1", "status": "verified"}]}
        report = final_report(IR, audit, {}, tmp_path / "none", SOURCE, checked=True)
        assert report["reported"][0]["uses_ghost"] is True

    def test_missing_loopsynth_folder_reads_as_empty(self, tmp_path):
        assert read_loopsynth(tmp_path / "absent") == {}


class TestTypeImplied:
    def test_ranges_of_unsigned_types_are_trivial(self):
        from invsol_audit.report import type_implied

        assert type_implied("0 <= i")
        assert type_implied("-1 <= i")
        assert type_implied("(i >= 0) && (acc >= 0)")

    def test_relations_between_variables_are_not(self):
        from invsol_audit.report import type_implied

        assert not type_implied("i <= n")
        assert not type_implied("x == old(x)")

    def test_trivial_candidates_are_counted_not_reported(self, tmp_path):
        folder = write_strategies(tmp_path, ["0 <= i", "i <= n"])
        report = final_report(IR, {}, {}, folder, SOURCE, checked=True)
        assert [r["expr"] for r in report["reported"]] == ["i <= n"]
        assert report["counts"]["dropped_type_implied"] == 1
