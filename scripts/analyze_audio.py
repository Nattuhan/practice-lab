import collections
import collections.abc
import argparse
import contextlib
import json
import os
import random
import shutil
import sys
import tempfile
import warnings
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# The optional frozen runtime imports practice_lab before executing this file.
# sys.path alone cannot redirect an already-loaded package: use the app's
# current post-processing modules, while keeping heavyweight model dependencies
# in the installed runtime. Otherwise app updates silently run old beat repair.
import practice_lab
practice_lab.__path__.insert(0, str(REPO_ROOT / "practice_lab"))
for module_name in ("compute_device", "jpop_sections", "timing", "audio_timing", "metrical_tempo",
                    "constant_meter", "constant_tempo", "variable_meter", "pulse_phase"):
    sys.modules.pop(f"practice_lab.{module_name}", None)

import numpy as np

for name in ("MutableSequence", "MutableMapping", "Sequence", "Mapping"):
    if not hasattr(collections, name):
        setattr(collections, name, getattr(collections.abc, name))

for name, value in (("float", float), ("int", int), ("complex", complex)):
    if not hasattr(np, name):
        setattr(np, name, value)

warnings.filterwarnings("ignore", message="NATTEN was not built with")

import allin1fix
import torch

from practice_lab.compute_device import is_acceleration_compatibility_error, select_torch_device
from practice_lab.jpop_sections import merge_clipped_duplicate_section, refine_jpop_section_labels
from practice_lab.timing import normalize_tempo_grid
from practice_lab.audio_timing import refine_timing_from_audio
from practice_lab.metrical_tempo import find_beat_phase_conflicts, resolve_local_half_time, resolve_tempo_octave
from practice_lab.pulse_phase import resolve_subdivision_phase
from practice_lab.constant_meter import ConstantBarAlignmentError
from practice_lab.constant_tempo import ConstantTempoFitError, constant_tempo_conflict, enforce_constant_tempo
from practice_lab.variable_meter import resolve_variable_meter


def resolve_analysis_tempo(data: dict, audio_path: Path, activations: dict | None, fps: float) -> dict:
    def measured(mode: str) -> dict:
        source = normalize_tempo_grid({**data, "tempoMode": mode})
        return resolve_tempo_octave(refine_timing_from_audio(source, audio_path), audio_path)

    fallback = None
    if data["tempoMode"] == "constant":
        detected = measured("constant")
        try:
            fixed = enforce_constant_tempo(detected, audio_path=audio_path, detected_downbeats=data["downbeats"],
                                           activations=activations, activation_fps=fps)
        except (ConstantTempoFitError, ConstantBarAlignmentError):
            fallback = {"reason": "no_constant_grid"}
        else:
            fallback = constant_tempo_conflict(detected, fixed, activations, fps)
            if fallback is None:
                return fixed

    # Reuse inference but recompute from its original timestamps. The
    # constant pass can already have inserted beats or normalized an alias.
    variable = resolve_variable_meter(measured("variable"), activations, fps, audio_path)
    variable = resolve_local_half_time(variable, audio_path, activations, fps)
    if fallback is not None:
        beats = np.asarray(variable["beats"], dtype=float)
        if len(beats) < 2 or not np.all(np.isfinite(beats)) or np.any(np.diff(beats) <= 0):
            raise ConstantTempoFitError("音源から再生に使える拍を検出できませんでした")
        variable = {**variable, "requestedTempoMode": "constant", "tempoFallback": fallback}
    return variable


def fmt(seconds: float) -> str:
    return f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"


def _audio_signature(audio_path: Path) -> dict:
    stat = audio_path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _load_cached_inference(cache_dir: Path | None, audio_path: Path):
    if cache_dir is None:
        return None
    meta_file = cache_dir / "raw_analysis.json"
    act_file = cache_dir / "activations.npz"
    if not meta_file.is_file():
        return None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if meta.get("audioSignature") != _audio_signature(audio_path):
            return None
        activations = None
        if act_file.is_file():
            with np.load(act_file) as loaded:
                activations = {key: loaded[key] for key in loaded.files}
        return meta, activations
    except Exception:
        return None


def _save_cached_inference(cache_dir: Path | None, audio_path: Path, meta: dict, activations: dict | None) -> None:
    if cache_dir is None:
        return
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {**meta, "audioSignature": _audio_signature(audio_path)}
        (cache_dir / "raw_analysis.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if activations:
            arrays = {key: np.asarray(value) for key, value in activations.items() if value is not None}
            if arrays:
                np.savez_compressed(cache_dir / "activations.npz", **arrays)
    except Exception as exc:
        print(f"[WARN] Failed to save analysis cache: {exc}", file=sys.stderr, flush=True)


def _export_demix_stems(demix_dir: Path, destination: Path | None) -> None:
    if destination is None or not demix_dir.is_dir():
        return
    stem_names = ("vocals", "drums", "bass", "other")
    if not all((demix_dir / f"{stem}.wav").is_file() for stem in stem_names):
        return
    destination.mkdir(parents=True, exist_ok=True)
    for stem in stem_names:
        shutil.move(str(demix_dir / f"{stem}.wav"), str(destination / f"{stem}.wav"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PracticeLab music structure analyzer")
    parser.add_argument("audio_path")
    parser.add_argument("--device", choices=("auto", "cuda", "mps", "cpu"), default="auto")
    parser.add_argument("--tempo-mode", choices=("constant", "variable"), default="constant")
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--save-stems-dir", default=None)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="practice-lab-analyze-") as work:
        return analyze_file(args, Path(work))


def analyze_file(args, work: Path) -> int:
    mp3_path = Path(args.audio_path).resolve()
    cache_dir = Path(args.cache_dir).resolve() if getattr(args, "cache_dir", None) else None
    save_stems_dir = Path(args.save_stems_dir).resolve() if getattr(args, "save_stems_dir", None) else None
    cached = _load_cached_inference(cache_dir, mp3_path)

    demix_stem_dir = work / "demix" / "htdemucs" / mp3_path.stem
    if cached is not None:
        meta, activations = cached
        print("[INFO] Reusing cached all-in-one-fix activations.", file=sys.stderr, flush=True)
        device = str(meta.get("device") or "cache")
        bpm = float(meta.get("bpm") or 0.0)
        beats = list(meta.get("beats") or [])
        downbeats = list(meta.get("downbeats") or [])
        raw_segments = list(meta.get("segments") or [])
        fps = float(meta.get("fps") or 100)
    else:
        device = select_torch_device(args.device, torch)

        def analyze(selected_device: str):
            print(f"[INFO] Starting all-in-one-fix analysis on {selected_device}.", file=sys.stderr, flush=True)
            # HTDemucs uses Python's RNG to shift the mix before separation.
            # Keep the model input reproducible, including after a device fallback.
            random.seed(0)
            # This entry analyzes exactly one track. A spectrogram worker pool
            # cannot parallelize that input, and each frozen macOS worker imports
            # plotting/font discovery before doing useful work. Keep preparation
            # in this process; the model's inference and outputs are unchanged.
            return allin1fix.analyze(str(mp3_path), device=selected_device,
                                    include_activations=True,
                                    demix_dir=work / "demix", spec_dir=work / "spec",
                                    keep_byproducts=True,
                                    multiprocess=False)

        with contextlib.redirect_stdout(sys.stderr):
            try:
                result = analyze(device)
            except RuntimeError as exc:
                if args.device != "auto" or device != "mps" or not is_acceleration_compatibility_error(exc):
                    raise
                print(f"[INFO] MPS backend is unavailable for this model; retrying on CPU: {exc}", file=sys.stderr, flush=True)
                device = "cpu"
                result = analyze(device)
            print(f"[INFO] Finished all-in-one-fix analysis on {device}.", file=sys.stderr, flush=True)

        bpm = round(float(result.bpm), 1) if result.bpm is not None else 0.0
        beats = sorted(round(float(beat), 3) for beat in (result.beats or []))
        downbeats = sorted(round(float(downbeat), 3) for downbeat in (result.downbeats or []))
        raw_segments = [
            {
                "label": str(segment.label),
                "start": float(segment.start),
                "end": float(getattr(segment, "end", 0.0) or 0.0),
            }
            for segment in (result.segments or [])
        ]
        activations = getattr(result, "activations", None)
        fps = 100
        if activations is not None:
            from allin1fix.config import Config
            fps = Config().fps
        _save_cached_inference(
            cache_dir,
            mp3_path,
            {
                "device": device,
                "bpm": bpm,
                "beats": beats,
                "downbeats": downbeats,
                "segments": raw_segments,
                "fps": fps,
            },
            activations,
        )

    def time_to_bar(value: float) -> int:
        for index, downbeat in enumerate(downbeats):
            if downbeat >= value - 0.1:
                return index + 1
        return len(downbeats)

    sections = []
    duration = float(beats[-1] if beats else 0.0)
    if raw_segments:
        duration = max(duration, float(raw_segments[-1].get("end") or 0.0))
    if downbeats:
        duration = max(duration, downbeats[-1])

    for index, segment in enumerate(raw_segments):
        start = float(segment["start"])
        if index + 1 < len(raw_segments):
            end_time = float(raw_segments[index + 1]["start"])
        else:
            end_time = float(segment.get("end") or duration)
            duration = max(duration, end_time)
        start_bar = time_to_bar(start)
        end_bar = max(start_bar, time_to_bar(end_time) - 1)
        sections.append(
            {
                "label": segment["label"],
                "start_bar": start_bar,
                "end_bar": end_bar,
                "bar_count": end_bar - start_bar + 1,
                "start_time": round(start, 2),
                "end_time": round(end_time, 2),
                "start_time_str": fmt(start),
            }
        )

    sections, jpop_changes = refine_jpop_section_labels(sections)

    data = {
        "tempoMode": args.tempo_mode,
        "device": device,
        "bpm": bpm,
        "total_bars": len(downbeats),
        "duration": round(duration, 2),
        "sections": sections,
        "beats": beats,
        "downbeats": downbeats,
    }
    if jpop_changes:
        data["jpopLabeling"] = {"version": 1, "changes": jpop_changes}
    data = resolve_analysis_tempo(data, mp3_path, activations, fps)
    data = resolve_subdivision_phase(data, demix_stem_dir)
    data = merge_clipped_duplicate_section(data)
    phase_conflicts = find_beat_phase_conflicts(data, mp3_path, activations, fps)
    if phase_conflicts:
        data["beatPhaseConflicts"] = phase_conflicts
    _export_demix_stems(demix_stem_dir, save_stems_dir)
    print(json.dumps(data, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
