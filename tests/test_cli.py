"""Check the JSON boundary used to prepare, apply and inspect a change."""

import json

from eplan_direct import read_project, source_revision
from eplan_direct.cli import main


def test_revision_edit_and_read_back(database, tmp_path, capsys):
    src = str(database)
    assert main(["revision", src]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan == {"revision": source_revision(database), "changes": []}
    plan["changes"].append(
        {"table": "Function", "id": 42, "key": 20027, "index": 0, "old": None, "new": "蓝灯"}
    )
    file = tmp_path / "plan.json"
    file.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "copy.edb"
    cmd = ["edit", src, str(output), "--plan", str(file)]
    assert main(cmd) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changes"] == 1 and report["output_revision"] == source_revision(output)
    assert report["revision"] == source_revision(database)
    assert read_project(database).functions[42].value(20027) is None
    assert read_project(output).functions[42].value(20027) == "蓝灯"
    assert main(cmd) == 2
    captured = capsys.readouterr()
    assert not captured.out and "already exists" in captured.err


def test_cli_render_selection_and_overlays(database, tmp_path, capsys, monkeypatch):
    # The Cairo backend is covered separately by the PDF integration test.
    def write(_destination, pages, _images, *, fit, check_text):
        assert not fit and check_text
        for report, _ in pages:
            report["text_overlaps"] = []

    monkeypatch.setattr("eplan_direct.render._write_pdf", write)
    cmd = ["render", str(database), str(tmp_path / "preview.pdf"), "--page", "07"]
    options = ["--page-id", "91", "--page-id", "92", "--strike", "42", "--strike", "74"]
    assert main(cmd + options + ["--frame", "150", "100", "--check-text"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["frame_source"] == "explicit"
    assert [(p["page_id"], p["strike"]) for p in result["pages"]] == [(92, [74]), (91, [42])]
    assert all(p["text_overlaps"] == [] for p in result["pages"])
    assert main(cmd + options + ["--group", "LAB"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "unselected page" in captured.err


def test_revision_rejects_non_project_directory(tmp_path, capsys):
    assert main(["revision", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "Missing root tables" in captured.err
