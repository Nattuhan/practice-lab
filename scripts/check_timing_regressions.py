"""Reanalyze a local audio corpus in isolation and compare timing to reviewed results."""

import argparse
from bisect import bisect_left
import hashlib
import json
import math
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
TIMING_FIELDS = ("bpm", "tempoMode", "total_bars", "duration",
                 "beats", "downbeats", "sections", "automaticSections")


def compare_timing(reference: dict, result: dict) -> dict:
    """Compare saved timing exactly, ignoring library metadata and diagnostics."""
    differences = {}
    for field in TIMING_FIELDS:
        before, after = reference.get(field), result.get(field)
        if before == after:
            continue
        if field in {"beats", "downbeats", "sections", "automaticSections"}:
            previous, current = before or [], after or []
            first = next((index for index, (a, b) in enumerate(zip(previous, current)) if a != b),
                         min(len(previous), len(current)))
            change = {
                "referenceCount": len(previous), "candidateCount": len(current),
                "firstDifferenceIndex": first,
                "referenceAtDifference": previous[first] if first < len(previous) else None,
                "candidateAtDifference": current[first] if first < len(current) else None,
            }
            if field in {"beats", "downbeats"} and len(previous) == len(current) and previous:
                change["maxPairedDeltaMs"] = round(1000 * max(abs(a - b) for a, b in zip(previous, current)), 3)
            differences[field] = change
        else:
            differences[field] = {"reference": before, "candidate": after}
    return differences


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def check_pulse_windows(result: dict, windows: list[dict]) -> list[dict]:
    """Check independently established local tempos without a saved reference."""
    beats = result.get("beats") or []
    if windows and (any(not math.isfinite(beat) for beat in beats)
                    or any(a >= b for a, b in zip(beats, beats[1:]))):
        raise ValueError("candidate has an invalid beat sequence")
    checks = []
    for window in windows:
        start, end = window["start"], window["end"]
        low, high = window["minBpm"], window["maxBpm"]
        required = window.get("minCoverage", .9)
        if not (0 <= start < end and 0 < low <= high and 0 < required <= 1):
            raise ValueError("invalid pulse window bounds")
        intervals = [b - a for a, b in zip(beats, beats[1:]) if start <= a < b <= end]
        coverage = sum(60 / high <= gap <= 60 / low for gap in intervals) / max(1, len(intervals))
        # A short cluster at the right BPM cannot validate a longer window.
        # Allow for partial intervals where the window cuts across the grid.
        minimum = max(4, math.floor((end - start) * low / 60) - 1)
        checks.append({**window, "intervals": len(intervals), "coverage": round(coverage, 4),
                       "passed": len(intervals) >= minimum and coverage >= required})
    return checks


def check_phase_anchors(result: dict, anchors: list[dict]) -> list[dict]:
    """Check independent beat and downbeat timestamps in addition to tempo."""
    checks = []
    tracks = {field: sorted(result.get(field) or []) for field in ("beats", "downbeats")}
    for anchor in anchors:
        field, time = anchor["field"], anchor["time"]
        tolerance = anchor.get("toleranceMs", 40)
        if field not in tracks or not math.isfinite(time) or time < 0 or not 0 < tolerance < math.inf:
            raise ValueError("invalid phase anchor")
        timestamps = tracks[field]
        position = bisect_left(timestamps, time)
        neighbors = timestamps[max(0, position - 1):position + 1]
        closest = min(neighbors, key=lambda value: abs(value - time), default=None)
        error = abs(closest - time) * 1000 if closest is not None else None
        checks.append({**anchor, "closestTime": closest,
                       "errorMs": round(error, 3) if error is not None else None,
                       "passed": error is not None and error <= tolerance})
    return checks


def run_case(case: dict, folder: Path, command: list[str], normalize_tempo_grid, device: str, repeat: int,
             candidate_folder: Path | None = None) -> dict:
    audio = (folder / case["audio"]).resolve(strict=True)
    reference_path = (folder / case["reference"]).resolve(strict=True) if "reference" in case else None
    reference = json.loads(reference_path.read_bytes()) if reference_path else None
    windows = case.get("pulseWindows", [])
    anchors = case.get("phaseAnchors", [])
    if reference is None and not windows and not anchors:
        raise ValueError("case requires a reviewed reference or independently measured pulse evidence")
    if reference is not None and (not reference.get("beats") or not reference.get("downbeats")):
        raise ValueError("reference must contain beats and downbeats")
    known = reference or {}
    mode = case.get("tempoMode") or known.get("requestedTempoMode") or known.get("tempoMode", "constant")
    if mode not in {"constant", "variable"}:
        raise ValueError("tempoMode must be constant or variable")
    audio_hash = _sha256(audio)
    reference_hash = _sha256(reference_path) if reference_path else None
    if case.get("audioSha256", audio_hash) != audio_hash:
        raise ValueError("audio hash does not match the reference input")
    if case.get("referenceSha256", reference_hash) != reference_hash:
        raise ValueError("reference changed after it was registered")

    attempts = []
    first = None
    for index in range(repeat):
        # Separate working folders keep analyzer caches out of the library
        # and prevent a repeat from reusing the first attempt's predictions.
        with tempfile.TemporaryDirectory(prefix="practice-lab-timing-") as work:
            completed = subprocess.run(
                [*command, str(audio), "--device", device, "--tempo-mode", mode],
                cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
        if completed.returncode:
            message = (completed.stderr or completed.stdout).splitlines()[-6:]
            raise RuntimeError(f"analyzer exited {completed.returncode}: " + "\n".join(message))
        lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
        if not lines:
            raise ValueError("analyzer produced no result")
        candidate = normalize_tempo_grid({"tempoMode": mode, **json.loads(lines[-1])})
        issues = candidate.get("beatPhaseConflicts") or []
        difference = compare_timing(reference, candidate) if reference is not None else {}
        repeat_difference = compare_timing(first, candidate) if first is not None else {}
        attempt = {"differences": difference, "repeatDifferences": repeat_difference,
                   "beatPhaseConflicts": issues, "pulseWindows": check_pulse_windows(candidate, windows),
                   "phaseAnchors": check_phase_anchors(candidate, anchors),
                   "device": candidate.get("device")}
        if candidate_folder is not None:
            destination = candidate_folder / f"attempt-{index + 1}.json"
            destination.write_text(json.dumps(candidate, ensure_ascii=False, indent=2), encoding="utf-8")
            attempt["candidateResult"] = str(destination)
        attempts.append(attempt)
        if first is None:
            first = candidate
    if _sha256(audio) != audio_hash or (reference_path and _sha256(reference_path) != reference_hash):
        raise ValueError("audio or reference changed during verification")
    return {"name": case["name"], "passed": not any(
                item["differences"] or item["repeatDifferences"] or item["beatPhaseConflicts"]
                or not all(check["passed"] for check in item["pulseWindows"] + item["phaseAnchors"])
                for item in attempts),
            "tempoMode": mode, "audioSha256": audio_hash, "referenceSha256": reference_hash,
            "attempts": attempts}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="local JSON manifest with a cases array")
    parser.add_argument("--python", type=Path, default=Path(sys.executable),
                        help="Python or the installed native analysis runtime executable")
    parser.add_argument("--script", type=Path, default=ROOT / "scripts/analyze_audio.py",
                        help="analyzer entry point, such as the one bundled in a Dev app")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda", "mps"), default="cpu")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--candidate-dir", type=Path, help="new directory for reviewable candidate JSON files")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    try:
        cases = json.loads(args.manifest.read_bytes())["cases"]
        if not isinstance(cases, list) or not cases:
            raise ValueError("manifest must contain a non-empty cases array")
        python_path = args.python.expanduser().absolute()
        if not python_path.exists():
            raise FileNotFoundError(python_path)
        command = [str(python_path), str(args.script.resolve(strict=True))]
        # A packaged analyzer must be compared with its own backend
        # normalization, which may differ from the current checkout.
        timing_module = Path(command[1]).parent.parent / "practice_lab/timing.py"
        if not timing_module.is_file():
            timing_module = ROOT / "practice_lab/timing.py"
        normalize_tempo_grid = runpy.run_path(str(timing_module))["normalize_tempo_grid"]
        candidate_dir = args.candidate_dir.resolve() if args.candidate_dir else None
        if candidate_dir is not None:
            candidate_dir.mkdir()
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    results = []
    for index, case in enumerate(cases):
        name = case.get("name", "") if isinstance(case, dict) else ""
        print(f"Verifying {name or '(unnamed case)'}", file=sys.stderr, flush=True)
        try:
            folder = None
            if candidate_dir is not None:
                folder = candidate_dir / f"case-{index + 1}"
                folder.mkdir()
            results.append(run_case(case, args.manifest.resolve().parent, command, normalize_tempo_grid,
                                    args.device, args.repeat, folder))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            results.append({"name": name, "passed": False, "error": str(exc)})
    passed = all(result["passed"] for result in results)
    print(json.dumps({"passed": passed, "analyzer": command, "timingModule": str(timing_module),
                      "cases": results}, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
