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


def test_reported_song_can_fail_a_local_pulse_check_without_a_reference(tmp_path):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"input audio")
    window = {"start": 0, "end": 4, "minBpm": 190, "maxBpm": 210}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [{"name": "known half-tempo error", "audio": audio.name,
                                               "tempoMode": "variable", "pulseWindows": [window]}]}),
                        encoding="utf-8")
    analyzer = tmp_path / "half_tempo_analyzer.py"
    analyzer.write_text('print(\'{"bpm":100,"beats":[0,0.6,1.2,1.8,2.4,3,3.6],"downbeats":[0]}\')',
                        encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, str(RUNNER), str(manifest), "--script", str(analyzer)],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 1
    case, = json.loads(completed.stdout)["cases"]
    check, = case["attempts"][0]["pulseWindows"]
    assert check == {**window, "intervals": 6, "coverage": 0, "passed": False}
    assert case["referenceSha256"] is None


def test_phase_anchors_gate_rejects_wrong_bar_phase_at_the_right_tempo(tmp_path):
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"input audio")
    window = {"start": 0, "end": 3, "minBpm": 190, "maxBpm": 210}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [{
        "name": "wrong start of bar", "audio": audio.name, "tempoMode": "variable",
        "pulseWindows": [window], "phaseAnchors": [
            {"field": "beats", "time": 1.2}, {"field": "downbeats", "time": 1.2}
        ],
    }]}), encoding="utf-8")
    analyzer = tmp_path / "analyzer.py"
    result = {"bpm": 200, "beats": [n * .3 for n in range(11)], "downbeats": [.3, 1.5, 2.7]}
    analyzer.write_text(f"print({json.dumps(result)!r})", encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, str(RUNNER), str(manifest), "--script", str(analyzer)],
        capture_output=True, text=True, check=False,
    )

    assert completed.returncode == 1
    attempt, = json.loads(completed.stdout)["cases"][0]["attempts"]
    assert attempt["pulseWindows"][0]["passed"]
    assert [anchor["passed"] for anchor in attempt["phaseAnchors"]] == [True, False]
    assert attempt["phaseAnchors"][1]["errorMs"] == 300
