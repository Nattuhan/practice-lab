import hashlib
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/check_timing_regressions.py"


def test_checks_entire_corpus_and_blocks_offbeat_shift_at_same_bpm(tmp_path):
    baseline = {"tempoMode": "variable", "bpm": 200, "beats": [0, .3, .6, .9],
                "downbeats": [0], "total_bars": 1, "sections": []}
    cases = []
    for name, result in (
        ("unchanged", {**baseline, "title": "Ignored library metadata"}),
        ("offbeat", {**baseline, "beats": [.15, .45, .75, 1.05], "downbeats": [.15]}),
    ):
        audio, reference = tmp_path / f"{name}.wav", tmp_path / f"{name}.json"
        audio.write_text(json.dumps(result), encoding="utf-8")
        reference.write_text(json.dumps(baseline), encoding="utf-8")
        cases.append({"name": name, "audio": audio.name, "reference": reference.name})

    analyzer = tmp_path / "fake_analyzer.py"
    analyzer.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "assert len(sys.argv) == 6 and sys.argv[2:] == ['--device', 'cpu', '--tempo-mode', 'variable']\n"
        "Path('working-cache').touch(exist_ok=False)\n"
        "print(Path(sys.argv[1]).read_text())\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": cases}), encoding="utf-8")
    original = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    completed = subprocess.run(
        [sys.executable, str(RUNNER), str(manifest), "--script", str(analyzer), "--repeat", "2",
         "--candidate-dir", str(tmp_path / "candidates")],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 1
    report = json.loads(completed.stdout)
    unchanged, offbeat = report["cases"]
    assert unchanged["passed"] and len(unchanged["attempts"]) == 2
    assert not offbeat["passed"] and len(offbeat["attempts"]) == 2
    difference = offbeat["attempts"][0]["differences"]
    assert set(difference) == {"beats", "downbeats"}
    assert difference["beats"]["referenceCount"] == difference["beats"]["candidateCount"] == 4
    assert difference["beats"]["maxPairedDeltaMs"] == 150
    assert offbeat["attempts"][1]["repeatDifferences"] == {}
    assert json.loads(Path(offbeat["attempts"][0]["candidateResult"]).read_bytes())["beats"][0] == .15
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == original


def test_modified_reference_stops_gate_before_analyzer_runs(tmp_path):
    audio, reference = tmp_path / "clip.wav", tmp_path / "reference.json"
    audio.write_bytes(b"input audio")
    reference.write_text('{"beats":[0,1],"downbeats":[0]}', encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [{"audio": audio.name, "reference": reference.name,
                                               "name": "changed reference",
                                               "referenceSha256": hashlib.sha256(b"original").hexdigest()}]}),
                        encoding="utf-8")
    analyzer = tmp_path / "must_not_run.py"
    analyzer.write_text("raise AssertionError('analyzer should not run')", encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(RUNNER), str(manifest), "--script", str(analyzer)],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 1
    assert json.loads(completed.stdout)["cases"][0]["error"] == "reference changed after it was registered"
