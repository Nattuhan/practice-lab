"""Compare the two phases of an established fast pulse using separated parts."""

from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d
from scipy.signal import resample_poly

from .timing import bars_from_sections


def _stem_onsets(path: Path) -> tuple[np.ndarray, np.ndarray]:
    import librosa

    audio, source_rate = sf.read(path, dtype="float32", always_2d=True)
    rate = source_rate // 2
    audio = resample_poly(audio.mean(axis=1), 1, 2)
    hop = round(.005 * rate)
    envelope = librosa.onset.onset_strength(y=audio, sr=rate, hop_length=hop, n_fft=1024)
    # A shared window tolerates the different attacks of a picked bass note
    # and a drum hit while keeping the two pulse phases distinguishable.
    radius = round(.035 * rate / hop)
    strength = maximum_filter1d(envelope, size=2 * radius + 1)
    return np.arange(len(strength)) * hop / rate, strength


def _agreed_spans(votes: np.ndarray) -> list[tuple[int, int]]:
    """Require repeated agreement and stop when either part supports the current phase."""
    compatible = np.all(votes >= -.10, axis=1)
    transitions = np.diff(np.r_[False, compatible, False].astype(int))
    spans = []
    for start, stop in zip(np.flatnonzero(transitions > 0), np.flatnonzero(transitions < 0)):
        evidence = votes[start:stop]
        jointly_supported = np.all(evidence >= .08, axis=1)
        if (len(evidence) >= 4 and np.count_nonzero(jointly_supported) >= 3
                and np.all(np.median(evidence, axis=0) >= .08)):
            spans.append((int(start), int(stop)))
    return spans


def resolve_subdivision_phase(data: dict, stems: Path) -> dict:
    """Use bass and drums to decide which phase of a promoted pulse is musical."""
    spans = data.get("localTempoOctaveResolution") or []
    if data.get("tempoMode") != "variable" or not spans:
        return data
    paths = [stems / name for name in ("drums.wav", "bass.wav")]
    if not all(path.is_file() for path in paths):
        return data
    beats = np.asarray(data["beats"], dtype=float)
    heads = np.asarray(data["downbeats"], dtype=float)
    positions = np.searchsorted(beats, heads)
    if np.any(positions >= len(beats)) or not np.array_equal(beats[positions], heads):
        return data
    stem_onsets = [_stem_onsets(path) for path in paths]
    refined = beats.copy()
    repairs = []
    for span in spans:
        bars = positions[(heads >= span["start"]) & (heads <= span["end"])]
        if len(bars) < 5:
            continue
        votes = np.full((max(0, len(bars) - 1), len(stem_onsets)), -np.inf)
        for index, (left, right) in enumerate(zip(bars, bars[1:])):
            current = beats[left:right]
            gaps = np.diff(beats[left:right + 1])
            if len(current) < 3 or np.any(abs(gaps / np.median(gaps) - 1) > .20):
                continue
            alternative = current + gaps / 2
            for column, (times, strength) in enumerate(stem_onsets):
                local = strength[(times >= beats[left]) & (times < beats[right])]
                if not len(local):
                    continue
                scale = float(np.percentile(local, 90))
                if scale < 1e-4:
                    continue
                on = np.minimum(np.interp(current, times, strength) / scale, 2)
                off = np.minimum(np.interp(alternative, times, strength) / scale, 2)
                votes[index, column] = float(np.mean(off - on))
        boundaries = {0, len(bars) - 1}
        for section in data.get("sections", [])[1:]:
            start = float(section["start_time"])
            nearest = int(np.argmin(abs(beats[bars] - start)))
            position = bars[nearest]
            if 0 < nearest < len(bars) - 1 and abs(beats[position] - start) <= .15 * (
                    beats[position + 1] - beats[position]):
                boundaries.add(nearest)
        cuts = sorted(boundaries)
        # A phrase can begin on a different rhythmic pattern. When two
        # detectors agree on a boundary, evaluate each side independently.
        for a, b in zip(cuts, cuts[1:]):
            for first, last in _agreed_spans(votes[a:b]):
                left, right = bars[[a + first, a + last]]
                refined[left:right] = np.round((beats[left:right] + beats[left + 1:right + 1]) / 2, 3)
                repairs.append({"start": float(beats[left]), "end": float(beats[right])})
    if not repairs:
        return data
    changed_heads = refined[positions].tolist()
    result = {**data, "beats": refined.tolist(), "downbeats": changed_heads,
              "subdivisionPhaseResolution": repairs}
    for field in ("sections", "automaticSections"):
        if field in result:
            result[field] = bars_from_sections(result[field], changed_heads)
    return result
