"""Resolve a half-time estimate using repeated bass/backbeat alternation.

Onset density alone cannot distinguish quarter notes from hi-hat subdivisions.
Compare the *timbre* of alternating attacks at the detected and doubled pulse;
keep the model's estimate when the recording does not resolve that ambiguity.
"""
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.ndimage import median_filter
from scipy.signal import resample_poly, stft

from .timing import bars_from_sections


def _sample_accents(audio: sf.SoundFile, pulse: np.ndarray, period: float) -> np.ndarray:
    times, features = _accent_features(audio, pulse[0] - period, pulse[-1] + period)
    accents = []
    for beat in pulse:
        nearby = (times >= beat - .035 * period) & (times <= beat + .05 * period)
        accents.append(features[:, nearby].max(axis=1) if nearby.any() else np.zeros(3))
    return np.asarray(accents)


def _accent_features(audio: sf.SoundFile, start: float, end: float) -> tuple[np.ndarray, np.ndarray]:
    rate = audio.samplerate
    first = max(0, int(start * rate))
    audio.seek(first)
    samples = audio.read(max(0, int(end * rate) - first), always_2d=True, dtype="float32")
    size = 2 ** int(np.ceil(np.log2(rate * .04)))
    hop = max(1, round(rate * .005))
    if len(samples) < size:
        return np.empty(0), np.empty((3, 0))
    frequencies, times, spectrum = stft(samples.T, fs=rate, nperseg=size, noverlap=size - hop)
    # Channel magnitudes avoid cancellation of opposite-phase stereo signals.
    magnitude = np.mean(abs(spectrum), axis=0)
    features = []
    # Bass attack, drum body, and mid-band attack. Exclude cymbal-dominated
    # treble: a busy hi-hat alone is not evidence for doubling the musical beat.
    for low, high in ((35, 130), (130, 400), (400, 2000)):
        energy = np.sqrt(np.sum(magnitude[(frequencies >= low) & (frequencies < high)] ** 2, axis=0))
        features.append(np.maximum(0, energy - np.r_[energy[:2], energy[:-2]]))
    return times + first / rate, np.asarray(features)


def _alternation(accents: np.ndarray) -> tuple[float, int]:
    difference = np.mean(accents[::2], axis=0) - np.mean(accents[1::2], axis=0)
    # Pool the body bands so a drum's tuning does not have to place its
    # resonance on a particular side of the band boundary. Simultaneous
    # broadband accents, or hats between identical kicks, are not a backbeat.
    body_difference = float(np.mean(difference[1:]))
    scores = [min(difference[0], -body_difference),
              min(-difference[0], body_difference)]
    parity = int(np.argmax(scores))
    return float(scores[parity]), parity


def _harmonic_subdivision_ratio(audio: sf.SoundFile, beats: np.ndarray) -> float:
    """Compare pitched attacks at detected beats and their intervening pulse.

    A half-time drum groove may lack kick/snare alternation at the faster
    quarter note. Separate sustained harmonic content from drum transients so
    repeated guitar or keyboard attacks can support that pulse independently.
    """
    period = float(np.median(np.diff(beats)))
    rate = audio.samplerate
    first = max(0, int((beats[0] - period) * rate))
    audio.seek(first)
    samples = audio.read(max(0, int((beats[-1] + period) * rate) - first),
                         always_2d=True, dtype="float32")
    if len(samples) < 2048:
        return 0.0
    factor = max(1, round(rate / 11025))
    # Retain a real channel when an opposite-phase stereo mix would cancel.
    mono = samples.mean(axis=1)
    if np.mean(mono ** 2) < .25 * np.mean(samples ** 2):
        mono = samples[:, 0]
    mono = resample_poly(mono, 1, factor)
    sample_rate = rate / factor
    size = min(2048, 2 ** int(np.floor(np.log2(len(mono)))))
    hop = max(1, round(sample_rate * .0116))
    frequencies, times, spectrum = stft(mono, fs=sample_rate, nperseg=size,
                                        noverlap=size - min(hop, size - 1))
    magnitude = abs(spectrum)
    harmonic = median_filter(magnitude, size=(1, 31))
    percussive = median_filter(magnitude, size=(31, 1))
    harmonic_magnitude = magnitude * harmonic ** 2 / (harmonic ** 2 + percussive ** 2 + 1e-12)
    band = harmonic_magnitude[(frequencies >= 130) & (frequencies < min(2500, sample_rate / 2))]
    if not len(band):
        return 0.0
    onset = np.r_[0, np.maximum(0, np.diff(band, axis=1)).sum(axis=0)]
    times += first / rate

    def strengths(positions: np.ndarray) -> np.ndarray:
        values = []
        for position in positions:
            nearby = (times >= position - .025) & (times <= position + .05)
            values.append(float(onset[nearby].max()) if nearby.any() else 0.0)
        return np.asarray(values)

    onbeat = strengths(beats[:-1])
    between = strengths((beats[:-1] + beats[1:]) / 2)
    baseline = float(np.median(onbeat))
    return float(np.median(between) / baseline) if baseline > 1e-7 else 0.0


def resolve_tempo_octave(data: dict, audio_path: Path) -> dict:
    """Promote only when several independent passages support the faster beat."""
    beats = np.asarray(data.get("beats") or [], dtype=float)
    downbeats = np.asarray(data.get("downbeats") or [], dtype=float)
    bpm = float(data.get("bpm") or 0)
    if bpm <= 0 or len(beats) < 33 or not len(downbeats) or np.any(np.diff(beats) <= 0):
        return data
    # A BPM change must describe the existing pulse, not repair a mismatched
    # numeric label; timing repair is a separate, earlier step in the pipeline.
    if abs(np.median(np.diff(beats)) * bpm / 60 - 1) > .1:
        return data
    bar_positions = np.argmin(abs(downbeats[:, None] - beats[None, :]), axis=1)
    if np.any(np.diff(bar_positions) != 4):
        return data
    if data.get("tempoMode") == "constant":
        from .constant_tempo import fit_constant_grid

        # Evaluate the user's constant-clock hypothesis against the audio.
        # Local tracker drift can otherwise move the intervening attacks out
        # of the sampling windows, hiding the very pulse we need to compare.
        # Keep the original data when that hypothesis lacks source support.
        beats, _ = fit_constant_grid(data)
    votes = []
    eligible = 0
    subdivision_candidates = []
    # Short excerpts still need four independent passages. Two detected bars
    # contain four bars at the proposed faster pulse, enough to compare repeated
    # accents without requiring a minute of audio before considering an octave.
    window_intervals = 16 if len(beats) >= 65 else 8

    def distributed(indexes: list[int]) -> bool:
        # Measure the supported passage, including its final window. Comparing
        # only window starts discards most of the coverage in a short excerpt.
        return bool(indexes) and indexes[-1] + window_intervals - indexes[0] >= (len(beats) - 1) / 2

    with sf.SoundFile(audio_path) as audio:
        # Each vote covers two or four detected bars; process bounded windows instead
        # of retaining a full-song multichannel spectrogram in memory.
        for index in range(0, len(beats) - window_intervals, window_intervals):
            window = beats[index:index + window_intervals + 1]
            period = float(np.median(np.diff(window)))
            if np.max(abs(np.diff(window) / period - 1)) > .12:
                continue
            eligible += 1
            fast = np.sort(np.r_[window[:-1], (window[:-1] + window[1:]) / 2])
            accents = _sample_accents(audio, fast, period)
            # Require a pitched bass pulse as well as the harmonic evidence
            # checked below; dense hats or guitar eighths alone are ambiguous.
            low_onbeat = float(np.median(accents[::2, 0]))
            if low_onbeat > 1e-7 and np.median(accents[1::2, 0]) >= .65 * low_onbeat:
                subdivision_candidates.append((index, window.copy()))
            scale = np.percentile(accents, 90, axis=0)
            if np.min(scale) < 1e-7:
                continue
            # Both hypotheses use the SAME normalization; normalizing each
            # separately would amplify tiny leakage at unsupported beat times.
            accents = np.minimum(accents / scale, 2)
            slow, _ = _alternation(accents[::2])
            double, parity = _alternation(accents)
            if double > .15 and double - slow > .1:
                votes.append((index, 2, parity))
            elif slow > .15 and slow - double > .1:
                votes.append((index, 1, parity))
    faster = [vote for vote in votes if vote[1] == 2]
    # Demand repeated, distributed evidence, and a strong majority among
    # decisive passages. Fills and breakdowns may be ambiguous, but one riff
    # must not set the tempo of an otherwise unresolved recording.
    # Real songs can keep the same quarter-note tempo while several breakdowns
    # use a half-time backbeat. A two-thirds majority still requires broad,
    # repeated evidence while allowing those slower-feel passages to coexist.
    alternating_support = (len(faster) >= 4 and len(faster) >= eligible / 3
                           and len(faster) >= (2 / 3) * len(votes)
                           and distributed([vote[0] for vote in faster]))
    kick_parity = None
    supported = []
    if alternating_support:
        parity_counts = np.bincount([vote[2] for vote in faster], minlength=2)
        kick_parity = int(np.argmax(parity_counts))
        alternating_support = parity_counts[kick_parity] >= .8 * len(faster)
        if not alternating_support:
            kick_parity = None
    if not alternating_support:
        # Two-thirds of independent windows must carry both pitched
        # and bass attacks on the faster grid, with no dominant slow backbeat.
        # This is a musical-pulse choice, not a way to fill missing onsets.
        slow_votes = sum(vote[1] == 1 for vote in votes)
        if (eligible < 4 or bpm * 2 > 240
                or len(subdivision_candidates) < (2 / 3) * eligible
                or slow_votes >= eligible / 2):
            return data
        with sf.SoundFile(audio_path) as audio:
            supported = [index for index, window in subdivision_candidates
                         if _harmonic_subdivision_ratio(audio, window) >= .75]
        if (len(supported) < (2 / 3) * eligible
                or not distributed(supported)):
            return data
    expanded = np.sort(np.r_[beats, (beats[:-1] + beats[1:]) / 2])
    first_bar = int(np.argmin(abs(expanded - downbeats[0])))
    # Retain the detector's bar anchor; if it followed the snare, use the
    # preceding bass-beat position supported by the consistent accent phase.
    if kick_parity is not None and first_bar % 2 != kick_parity:
        first_bar -= 1
    first_bar = max(first_bar, kick_parity or 0)
    new_beats = np.round(expanded, 3).tolist()
    # A repaired half-time span can contain an odd number of slow beats:
    # after promotion its remainder is a two-beat bar, not a tempo change.
    # Timing repair may have recounted slow bars globally to restore missed
    # beats. Recover its measured right-hand bar anchor at the final meter
    # resolution instead of carrying that recount through every later bar.
    anchors = {first_bar}
    for span in data.get("audioTimingRepair", {}).get("spans", []):
        if not span.get("rebuild_downbeats") or span.get("intervals", 0) % 2 != 1:
            continue
        position = int(np.argmin(abs(expanded - span["end"])))
        if (position > first_bar and (position - first_bar) % 2 == 0
                and abs(expanded[position] - span["end"]) < .01):
            anchors.add(position)
    boundaries = sorted(anchors) + [len(new_beats)]
    new_downbeats = [new_beats[index]
                     for left, right in zip(boundaries[:-1], boundaries[1:])
                     for index in range(left, right, 4)]
    adjusted = {**data, "bpm": round(bpm * 2, 1), "beats": new_beats,
                "downbeats": new_downbeats, "total_bars": len(new_downbeats)}
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], new_downbeats)
    adjusted["tempoOctaveResolution"] = {
        "version": 5 if window_intervals == 8 else 3 if alternating_support else 4,
        "method": "alternating_backbeat" if alternating_support else "bass_and_harmonic_subdivision",
        "factor": 2, "fromBpm": bpm, "toBpm": adjusted["bpm"],
        "eligibleWindows": eligible, "windowIntervals": window_intervals, "fasterVotes": len(faster),
        "subdivisionVotes": len(supported),
        "originalVotes": len(votes) - len(faster), "kickParity": kick_parity,
        "preservedBarAnchors": [new_beats[index] for index in sorted(anchors) if index != first_bar],
    }
    return adjusted


def resolve_local_half_time(data: dict, audio_path: Path, activations: dict | None = None,
                            fps: float = 100) -> dict:
    """Restore a missed octave only where the faster backbeat repeats locally."""
    if data.get("tempoOctaveResolution") or data.get("localTempoOctaveResolution"):
        return data
    beats = np.asarray(data.get("beats") or [], dtype=float)
    heads = np.asarray(data.get("downbeats") or [], dtype=float)
    bars = np.searchsorted(beats, heads)
    if len(bars) < 13 or np.any(bars >= len(beats)) or not np.array_equal(beats[bars], heads):
        return data

    votes = []
    with sf.SoundFile(audio_path) as audio:
        for left, middle, right in zip(bars[::2], bars[1::2], bars[2::2]):
            meter = middle - left
            if meter < 2 or right - middle != meter:
                votes.append((left, right, 0, None))
                continue
            gaps = np.diff(beats[left:right + 1])
            period = float(np.median(gaps))
            if period <= 0 or np.max(abs(gaps / period - 1)) > .12:
                votes.append((left, right, period, None))
                continue
            measured = beats[left:right + 1]
            midpoints = (measured[:-1] + measured[1:]) / 2
            pulse = np.sort(np.r_[measured[:-1], midpoints])
            accents = _sample_accents(audio, pulse, period)
            scale = np.percentile(accents, 90, axis=0)
            if np.min(scale) < 1e-7:
                votes.append((left, right, period, None))
                continue
            accents = np.minimum(accents / scale, 2)
            original, _ = _alternation(accents[::2])
            double, parity = _alternation(accents)
            # An established slower backbeat ends the run. One neutral window
            # may bridge agreeing passages, for example across a short fill.
            if original > .15 and original - double > .1:
                parity = None
            elif double <= .25 or double - original <= .1:
                parity = -1
            votes.append((left, right, period, parity))

    spans = []
    for index, (left, right, period, parity) in enumerate(votes):
        if parity not in (0, 1):
            continue
        if spans and left < spans[-1][1]:
            continue
        support = 1
        for next_left, next_right, next_period, next_parity in votes[index + 1:]:
            if next_parity not in (parity, -1) or abs(next_period / period - 1) > .1:
                break
            if next_left - right > next_right - next_left:
                break
            if next_parity == parity:
                right = next_right
                support += 1
        # Demand the same bass/snare phase across at least twelve bars of
        # observations before treating the tracked speed as a local alias.
        if support >= 6:
            spans.append((left, right))
    if not spans:
        return data

    # Backbeat alternation establishes the octave, but changing the pattern
    # (for example to four on the floor) does not necessarily change tempo.
    # Extend through bars supported by attacks on the same subdivided clock.
    with sf.SoundFile(audio_path) as audio:
        checked = [_extend_local_pulse(audio, beats, bars, left, right) for left, right in spans]
    spans = []
    for left, right in checked:
        if spans and left <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], right))
        else:
            spans.append((left, right))

    added_beats = []
    added_heads = []
    for left, right in spans:
        added_beats.extend(np.round((beats[left:right] + beats[left + 1:right + 1]) / 2, 3))
        # Keep confirmed boundaries. Each affected bar spans twice as many
        # pulses, so split it into two bars of the original meter.
        first, last = np.searchsorted(bars, [left, right])
        for start, end in zip(bars[first:last], bars[first + 1:last + 1]):
            middle = (start + end) / 2
            before, after = int(np.floor(middle)), int(np.ceil(middle))
            added_heads.append(round(float((beats[before] + beats[after]) / 2), 3))
    new_beats = sorted([*beats.tolist(), *map(float, added_beats)])
    new_heads = sorted([*heads.tolist(), *added_heads])
    phase_anchors = []
    if activations is not None:
        with sf.SoundFile(audio_path) as audio:
            for left, right in spans:
                phase_anchors.extend(_restore_local_phase(
                    audio, new_beats, new_heads, heads[(beats[left] <= heads) & (heads <= beats[right])],
                    activations, fps))
    adjusted = {**data, "beats": new_beats,
                "downbeats": new_heads, "total_bars": len(new_heads),
                "localTempoOctaveResolution": [{"start": float(beats[left]), "end": float(beats[right])}
                                               for left, right in spans]}
    if phase_anchors:
        adjusted["localTempoPhaseAnchors"] = phase_anchors
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], new_heads)
    return adjusted


def _extend_local_pulse(audio: sf.SoundFile, beats: np.ndarray, bars: np.ndarray,
                        left: int, right: int) -> tuple[int, int]:
    reference = float(np.median(np.diff(beats[left:right + 1])))
    first, last = np.searchsorted(bars, [left, right])
    boundaries = [left, right]
    for side, direction, position in ((0, -1, first), (1, 1, last)):
        sparse = False
        while 0 <= position + direction < len(bars):
            neighbor = position + direction
            start, end = sorted((bars[position], bars[neighbor]))
            grid = beats[start:end + 1]
            gaps = np.diff(grid)
            if len(gaps) < 2:
                break
            period = float(np.median(gaps))
            drift = abs(gaps / reference - 1)
            # Keep the established speed through a single played fill, but
            # stop at an independently tracked change of tempo.
            if abs(period / reference - 1) > .1 or np.count_nonzero(drift > .12) > 1 or max(drift) > .25:
                break
            pulse = np.sort(np.r_[grid[:-1], (grid[:-1] + grid[1:]) / 2])
            accents = _sample_accents(audio, pulse, period)
            scale = np.percentile(accents, 90, axis=0)
            normalized = np.minimum(accents / np.maximum(scale, 1e-7), 2)
            slow, _ = _alternation(normalized[::2])
            fast, _ = _alternation(normalized)
            if slow > .15 and slow - fast > .1:
                break
            on = np.median(normalized[::2], axis=0)
            between = np.median(normalized[1::2], axis=0)
            if np.count_nonzero((between >= .6 * on) & (between >= .2)) >= 2:
                boundaries[side] = int(bars[neighbor])
                sparse = False
            elif sparse:
                break
            else:
                # A single rest can lie between supported bars. Never grow
                # the correction to the far end of an unsupported rest.
                sparse = True
            position = neighbor
    return boundaries[0], boundaries[1]


def _restore_local_phase(audio: sf.SoundFile, beats: list[float], heads: list[float],
                         source_heads: np.ndarray, activations: dict, fps: float) -> list[dict]:
    """Refit bars where the model and recording agree on a displaced downbeat."""
    positions = np.searchsorted(beats, source_heads)
    head_positions = np.searchsorted(heads, source_heads)
    period = float(np.median(np.diff(beats[positions[0]:positions[-1] + 1])))
    model_heads = np.asarray(activations["downbeat"])
    candidates = []
    for time in source_heads:
        center = round(time * fps)
        radius = round(.65 * period * fps)
        start, stop = max(0, center - radius), min(len(model_heads), center + radius + 1)
        if start >= stop or model_heads[start:stop].max() < .2:
            candidates.append(None)
            continue
        candidate = (start + int(np.argmax(model_heads[start:stop]))) / fps
        times, features = _accent_features(audio, time - period, time + period)
        nearby = abs(times - candidate) <= .15 * period
        previous = abs(times - time) <= .15 * period
        if not nearby.any() or not previous.any():
            candidates.append(None)
            continue
        foreground = features[:, nearby].max(axis=1)
        scale = np.percentile(features, 95, axis=1)
        original = features[:, previous].max(axis=1)
        moved = abs(candidate - time) >= .25 * period
        audible = (foreground >= np.maximum(scale, 1e-6)).any()
        if not audible or (moved and not (foreground > 2 * original).any()):
            candidates.append(None)
        else:
            candidates.append(candidate)

    rebuilt = []
    index = 0
    while index < len(candidates):
        candidate = candidates[index]
        if candidate is None or abs(candidate - source_heads[index]) < .25 * period:
            index += 1
            continue
        first = index
        direction = np.sign(candidate - source_heads[index])
        while index < len(candidates) and candidates[index] is not None:
            if (candidates[index] - source_heads[index]) * direction < .25 * period:
                break
            index += 1
        if index - first < 3 or first == 0 or index >= len(candidates):
            continue
        left, right = first - 1, index
        anchors = candidates[left:right + 1]
        if any(value is None for value in anchors):
            continue
        if (abs(anchors[0] - source_heads[left]) >= .25 * period
                or abs(anchors[-1] - source_heads[right]) >= .25 * period):
            continue
        # Retain the boundary beats. Interior anchors represent repeated
        # downbeat attacks and determine timing without altering the meter.
        anchors[0], anchors[-1] = source_heads[left], source_heads[right]
        if np.max(abs(np.diff(anchors) / np.diff(positions[left:right + 1]) / period - 1)) > .12:
            continue
        for i, (start, end) in enumerate(zip(anchors, anchors[1:]), start=left):
            a, b = positions[i:i + 2]
            beats[a:b] = np.round(np.linspace(start, end, b - a, endpoint=False), 3).tolist()
        for i in range(left + 1, right + 1):
            a, b = positions[i - 1:i + 1]
            first_head = head_positions[i - 1]
            heads[first_head:first_head + 2] = [beats[a], beats[(a + b) // 2]]
        rebuilt.append({"start": float(anchors[0]), "end": float(anchors[-1]), "downbeats": anchors[1:-1]})
    return rebuilt
