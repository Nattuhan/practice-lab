import collections
import collections.abc
import argparse
import contextlib
import json
import os
import random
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PracticeLab music structure analyzer")
    parser.add_argument("audio_path")
    parser.add_argument("--device", choices=("auto", "cuda", "mps", "cpu"), default="auto")
    parser.add_argument("--tempo-mode", choices=("constant", "variable"), default="constant")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="practice-lab-analyze-") as work:
        return analyze_file(args, Path(work))


def analyze_file(args, work: Path) -> int:
    mp3_path = Path(args.audio_path).resolve()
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

    beats = sorted(round(float(beat), 3) for beat in (result.beats or []))
    downbeats = sorted(round(float(downbeat), 3) for downbeat in (result.downbeats or []))

    def time_to_bar(value: float) -> int:
        for index, downbeat in enumerate(downbeats):
            if downbeat >= value - 0.1:
                return index + 1
        return len(downbeats)

    sections = []
    segments = result.segments or []
    duration = float(result.path and (beats[-1] if beats else 0.0))
    if segments:
        last_end = float(getattr(segments[-1], "end", 0.0) or 0.0)
        duration = max(duration, last_end)
    if downbeats:
        duration = max(duration, downbeats[-1])

    for index, segment in enumerate(segments):
        start = float(segment.start)
        if index + 1 < len(segments):
            end_time = float(segments[index + 1].start)
        else:
            end_time = float(getattr(segment, "end", duration) or duration)
            duration = max(duration, end_time)
        start_bar = time_to_bar(start)
        end_bar = max(start_bar, time_to_bar(end_time) - 1)
        sections.append(
            {
                "label": segment.label,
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
        "bpm": round(float(result.bpm), 1) if result.bpm is not None else 0.0,
        "total_bars": len(downbeats),
        "duration": round(duration, 2),
        "sections": sections,
        "beats": beats,
        "downbeats": downbeats,
    }
    if jpop_changes:
        data["jpopLabeling"] = {"version": 1, "changes": jpop_changes}
    activations = getattr(result, "activations", None)
    fps = 100
    if activations is not None:
        from allin1fix.config import Config
        fps = Config().fps
    data = resolve_analysis_tempo(data, mp3_path, activations, fps)
    data = resolve_subdivision_phase(data, work / "demix" / "htdemucs" / mp3_path.stem)
    data = merge_clipped_duplicate_section(data)
    phase_conflicts = find_beat_phase_conflicts(data, mp3_path, activations, fps)
    if phase_conflicts:
        data["beatPhaseConflicts"] = phase_conflicts
    print(json.dumps(data, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
