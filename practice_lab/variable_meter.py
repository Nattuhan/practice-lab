"""Track bar position on the measured pulse, allowing meter changes at bar heads.

The upstream decoder chooses one 3- or 4-beat HMM for the entire recording.
Decode the model's beat-synchronous head evidence jointly instead: tempo is
already represented by beat timestamps and must not be refitted here.
"""
from math import log
from pathlib import Path

import numpy as np

from .constant_meter import _pulse_evidence
from .timing import bars_from_sections


def _bar_texture(audio, beats: np.ndarray) -> np.ndarray:
    """Compare timbre at beat subdivisions, including unaccented bar heads."""
    from scipy.signal import stft
    rate = audio.samplerate
    first = max(0, int(beats[0] * rate))
    audio.seek(first)
    samples = audio.read(max(0, int(beats[-1] * rate) - first), always_2d=True, dtype='float32')
    size = 2 ** int(np.ceil(np.log2(rate * .04)))
    if len(samples) < size:
        return np.empty((0, 0))
    frequencies, times, spectrum = stft(samples.T, fs=rate, nperseg=size, noverlap=size - max(1, round(rate * .01)))
    magnitude = np.mean(abs(spectrum), axis=0)
    times += first / rate
    edges = np.geomspace(80, min(8000, rate / 2), 21)
    bands = [np.log1p(100 * magnitude[(frequencies >= low) & (frequencies < high)].mean(axis=0))
             for low, high in zip(edges[:-1], edges[1:]) if np.any((frequencies >= low) & (frequencies < high))]
    if not bands:
        return np.empty((0, 0))
    bands = np.asarray(bands)
    texture = []
    for start, end in zip(beats[:-1], beats[1:]):
        cells = []
        for left, right in zip(np.linspace(start, end, 5)[:-1], np.linspace(start, end, 5)[1:]):
            frames = (times >= left) & (times < right)
            cells.append(bands[:, frames].mean(axis=1) if frames.any() else bands[:, np.argmin(abs(times - (left + right) / 2))])
        texture.append(np.concatenate(cells))
    texture = np.asarray(texture)
    # Normalize timbre bands together over this local window. Stereo magnitude
    # avoids cancellation; four within-beat cells retain syncopated riff shape.
    return (texture - texture.mean(axis=0)) / np.maximum(texture.std(axis=0), .01)


def _refine_changes(beats, selected, head, audio_path):
    """Refine established meter changes using the audio's bar recurrence.

    Missing head attacks can delay the model's switch by whole common cycles.
    Only compare phase-compatible boundaries near an already proven change;
    this does not invent a new meter from a loud fill or a section marker.
    """
    if audio_path is None:
        return selected, []
    import soundfile as sf
    original = selected.copy()
    intervals = np.diff(original)
    changes = np.flatnonzero(intervals[1:] != intervals[:-1]) + 1
    adjustments = []
    with sf.SoundFile(audio_path) as audio:
        for position in changes:
            before, after = int(intervals[position - 1]), int(intervals[position])
            left_position, right_position = max(0, position - 12), min(len(original) - 1, position + 12)
            if (np.any(intervals[left_position:position] != before)
                    or np.any(intervals[position:right_position] != after)):
                continue
            left, boundary, right = original[[left_position, position, right_position]]
            candidates = [i for i in range(left + 4 * before, right - 4 * after + 1)
                          if (i - boundary) % before == 0 and (i - boundary) % after == 0 and head[i] >= .5]
            if boundary not in candidates or len(candidates) < 2:
                continue
            texture = _bar_texture(audio, beats[left:right + 1])
            if len(texture) < 8 or np.max(abs(texture)) < 1e-6:
                continue
            errors = {meter: np.r_[np.zeros(meter), np.mean((texture[meter:] - texture[:-meter]) ** 2, axis=1)]
                      for meter in (before, after)}
            def cost(index):
                k = index - left
                return float(errors[before][before:k].sum() + errors[after][k + after:].sum())
            best = min(candidates, key=cost)
            # Each beat's correlated spectral bands count as one observation.
            # Estimate residual variance locally, rather than tuning a gain to
            # a song. Require 4:1 Gaussian evidence over the current boundary.
            k = best - left
            residual = np.r_[errors[before][before:k], errors[after][k + after:]]
            variance = max(float(residual.mean()), 1e-6)
            gain = (cost(boundary) - cost(best)) / (2 * variance)
            margin = max(before, after)
            before_gain = float((errors[after][margin:k] - errors[before][margin:k]).sum()) / (2 * variance)
            after_gain = float((errors[before][k + margin:] - errors[after][k + margin:]).sum()) / (2 * variance)
            # A timbre/volume change alone is not a meter change: both sides
            # must favor their respective bar recurrence over the alternative.
            if best == boundary or min(gain, before_gain, after_gain) <= log(4):
                continue
            replacement = np.r_[np.arange(left, best, before), np.arange(best, right, after)]
            selected = np.unique(np.r_[selected[selected < left], replacement, selected[selected >= right]])
            adjustments.append({'from': float(beats[boundary]), 'to': float(beats[best]),
                                'evidenceGain': round(gain, 3)})
    return selected, adjustments


def _restore_opening_phase(data: dict, activations: dict, fps: float, audio_path: Path | None) -> dict:
    """Recover a bass opening whose subdivision was mistaken for the beat."""
    intro = (data.get("audioTimingRepair") or {}).get("intro") or {}
    if audio_path is None or intro.get("method") != "local_bass_pulse":
        return data
    from soundfile import SoundFile
    from .audio_timing import _attacks, sparse_bass_onset

    beats = np.asarray(data["beats"])
    heads = np.asarray(data["downbeats"])
    first, period, meter = intro["start"], intro["period"], intro["meter"]
    onset = sparse_bass_onset(audio_path, first, period)
    if onset is None:
        return data
    # Eighth-note agreement alone cannot tell which subdivision is the beat.
    # Require the first two attacks to support the opposite phase both in the
    # recording and in the classifier, including a plausible opening bar head.
    start = first + (round((onset - first) / period - .5) + .5) * period
    if start < 0 or abs(start - onset) > .16 * period or start + period >= first:
        return data
    pair = start + np.arange(2) * period
    new_pulse, new_head = _pulse_evidence(pair, activations, fps)
    old_pulse, _ = _pulse_evidence(start + (np.arange(3) - .5) * period, activations, fps)
    if (new_head[0] < .2 or np.min(new_pulse) < .14
            or np.any(new_pulse < 1.5 * np.maximum(old_pulse[:-1], old_pulse[1:]) + .04)):
        return data

    with SoundFile(audio_path) as audio:
        attacks = _attacks(audio, start - period / 3, start + 1.4 * period, .15, period)
        if not attacks or np.any(np.min(abs(np.asarray(attacks)[:, 0, None] - pair), axis=0) > .12 * period):
            return data

        # Refit the leading period from the measured run, while keeping the
        # newly established phase at the first note. The initial completion
        # picked a period from a few sparse eighth-note attacks; rounding one
        # interval there can accumulate over the much longer bridge.
        first_index = np.searchsorted(beats, first)
        leading = beats[first_index:first_index + 9]
        if len(leading) != 9 or leading[0] != first:
            return data
        period = float(np.polyfit(np.arange(9), leading, 1)[0])

        # End at the first repeatedly supported bar phase. Fit a whole number
        # of bars between the two anchors, without carrying the intro period
        # through an accelerando or using a loud fill as a new phase anchor.
        pulse, head = _pulse_evidence(beats, activations, fps)
        measured = np.searchsorted(beats, heads)
        if np.any(measured >= len(beats)) or not np.array_equal(beats[measured], heads):
            return data
        for i, (left, middle, right) in enumerate(zip(measured, measured[1:], measured[2:])):
            boundary = beats[left]
            if (boundary - start) / period > 64:
                break
            if i and left - measured[i - 1] != meter:
                break  # Never bridge across an already detected meter change.
            if left + meter != middle or middle + meter != right or beats[left] <= first:
                continue
            if np.min(pulse[[left, middle, right]]) < .27 or np.min(head[[left, middle, right]]) < .34:
                continue
            following = beats[left:right + 1] - boundary
            beat_numbers = np.arange(len(following))
            # The boundary is already measured. Fit the slope through it
            # across both bars so rounded gaps don't move the bridge phase.
            tail_period = float((following @ beat_numbers) / (beat_numbers @ beat_numbers))
            if abs(tail_period / period - 1) > .15 or np.max(abs(np.diff(following) / tail_period - 1)) > .12:
                continue
            elapsed = boundary - start
            low, high = sorted((period, tail_period))
            counts = [count for count in range(4 * meter, 65, meter)
                      if count * low <= elapsed <= count * high]
            if len(counts) != 1:
                continue
            count = counts[0]
            indexes = np.arange(count + 1)
            early = start + indexes * period
            late = boundary - (count - indexes) * tail_period
            joined = np.minimum(early, late) if period > tail_period else np.maximum(early, late)
            on_early = abs(joined - early) < .001
            if np.count_nonzero(on_early) < 2 * meter or np.count_nonzero(~on_early) < meter:
                continue
            # Strongly conflicting subdivisions would indicate an independent
            # tempo or meter inside the proposed bridge. Keep that timing.
            attacks = _attacks(audio, start - period / 6, boundary, .16, period)
            if not attacks:
                continue
            times, weights = np.asarray(attacks).T

            def subdivision_error(pulse_times):
                grid = np.sort(np.r_[pulse_times, (pulse_times[:-1] + pulse_times[1:]) / 2])
                return np.average(np.min(abs(times[:, None] - grid), axis=1), weights=weights)
            previous = beats[(beats >= start - period) & (beats <= boundary)]
            error = subdivision_error(joined)
            if error > .125 * period or error > subdivision_error(previous) + .04 * period:
                continue
            prefix = np.round(joined[:-1], 3).tolist()
            new_heads = prefix[::meter] + heads[heads >= boundary].tolist()
            adjusted = {**data, "beats": prefix + beats[left:].tolist(), "downbeats": new_heads,
                        "total_bars": len(new_heads),
                        "variableOpeningPhase": {"start": prefix[0], "end": float(boundary), "meter": meter,
                                                 "intervals": count, "leadingPeriod": period, "followingPeriod": tail_period}}
            for key in ("sections", "automaticSections"):
                if key in data:
                    adjusted[key] = bars_from_sections(data[key], new_heads)
            return adjusted
    return data


def resolve_variable_meter(data: dict, activations: dict | None, fps: float = 100,
                           audio_path: Path | None = None) -> dict:
    beats = np.asarray(data.get("beats") or [], dtype=float)
    heads = np.asarray(data.get("downbeats") or [], dtype=float)
    if activations is None or len(beats) < 12 or not len(heads) or np.any(np.diff(beats) <= 0):
        return data
    # Map each measured head to its nearest actual beat, not a global BPM clock.
    source = np.unique(np.argmin(abs(beats[:, None] - heads), axis=0))
    meters = sorted({3, 4, *(int(n) for n in np.diff(source) if 2 <= n <= 12)})
    states = [(meter, position) for meter in meters for position in range(meter)]
    pulse, head = _pulse_evidence(beats, activations, fps)
    reliability = pulse / (pulse + .05)
    probability = np.clip(head, .01, .99)
    emissions = np.column_stack((np.log(probability), np.log1p(-probability))) * reliability[:, None]
    # Match the conservative metrical switch prior in madmom's beat-synchronous
    # bar decoder. A change needs repeated model evidence, not one loud accent.
    change_probability = 1e-7
    switch = log(change_probability / (len(meters) - 1))
    stay = log(1 - change_probability)
    scores = np.full(len(states), -log(len(states)))
    parents = []
    for index in range(len(beats)):
        next_scores = np.full(len(states), -np.inf)
        parent = np.zeros(len(states), dtype=int)
        for target, (meter, position) in enumerate(states):
            observation = emissions[index, 0 if position == 0 else 1]
            if index == 0:
                next_scores[target] = scores[target] + observation
                continue
            if position:
                candidates = [(states.index((meter, position - 1)), 0)]
            else:
                candidates = [(states.index((previous, previous - 1)), stay if previous == meter else switch)
                              for previous in meters]
            previous, transition = max(candidates, key=lambda item: scores[item[0]] + item[1])
            next_scores[target] = scores[previous] + transition + observation
            parent[target] = previous
        parents.append(parent)
        scores = next_scores
    state = int(np.argmax(scores))
    selected = []
    for index in range(len(beats) - 1, -1, -1):
        if states[state][1] == 0:
            selected.append(index)
        state = int(parents[index][state])
    selected = np.asarray(selected[::-1], dtype=int)
    old_mask = np.zeros(len(beats), dtype=bool)
    old_mask[source] = True
    old_score = float(np.sum(np.where(old_mask, emissions[:, 0], emissions[:, 1]))) - log(len(states))
    gain = float(scores.max() - old_score)
    # Uninformative/silent passages retain the detected boundaries. Record the
    # evidence only when it overcomes the switch prior and improves the old path.
    if gain <= log(4) or np.array_equal(selected, source):
        return _restore_opening_phase(data, activations, fps, audio_path)
    selected, boundaries = _refine_changes(beats, selected, head, audio_path)
    new_heads = beats[selected].tolist()
    adjusted = {**data, "downbeats": new_heads, "total_bars": len(new_heads),
                "variableMeter": {"version": 2, "evidenceGain": round(gain, 3),
                                  "meters": np.diff(selected).tolist()}}
    if boundaries:
        adjusted['variableMeter']['boundaries'] = boundaries
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], new_heads)
    return _restore_opening_phase(adjusted, activations, fps, audio_path)
