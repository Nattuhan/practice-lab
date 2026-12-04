"""Resolve a half-time estimate using repeated bass/backbeat alternation.

Onset density alone cannot distinguish quarter notes from hi-hat subdivisions.
Compare the *timbre* of alternating attacks at the detected and doubled pulse;
keep the model's estimate when the recording does not resolve that ambiguity.
"""
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d, median_filter, percentile_filter
from scipy.signal import correlate, find_peaks, resample_poly, stft

from .constant_meter import _pulse_evidence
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
    window_start = 0
    if data.get("tempoMode") == "variable":
        expected = 60 / bpm
        for position in bar_positions:
            gaps = np.diff(beats[position:position + 13])
            if len(gaps) == 12 and np.all(abs(gaps / expected - 1) <= .18):
                # Start the vote on the new clock only when a separate
                # preceding pulse is established, rather than at a pickup.
                preceding = np.diff(beats[:position + 1])
                if len(preceding) >= 8 and abs(np.median(preceding) / expected - 1) > .18:
                    window_start = int(position)
                break

    def distributed(indexes: list[int]) -> bool:
        # Measure the supported passage, including its final window. Comparing
        # only window starts discards most of the coverage in a short excerpt.
        return (bool(indexes)
                and indexes[-1] + window_intervals - indexes[0] >= (len(beats) - 1 - window_start) / 2)

    with sf.SoundFile(audio_path) as audio:
        # Each vote covers two or four detected bars; process bounded windows instead
        # of retaining a full-song multichannel spectrogram in memory.
        for index in range(window_start, len(beats) - window_intervals, window_intervals):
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
    if data.get("tempoMode") == "variable":
        supported_indexes = [vote[0] for vote in faster] if alternating_support else supported
        segments = _octave_segments(beats, bar_positions, 60 / bpm, supported_indexes, window_intervals)
        if segments is not None:
            if not segments:
                return data
            return _expand_octave_segments(data, beats, bar_positions, segments)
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


def _octave_segments(beats, bars, period, supported, window_intervals):
    """Keep an octave decision inside the tracked tempo run that earned it."""
    boundaries = np.unique(np.r_[0, bars, len(beats) - 1])
    compatible = np.asarray([
        abs(float(np.median(np.diff(beats[left:right + 1]))) / period - 1) <= .15
        for left, right in zip(boundaries, boundaries[1:])
    ])
    if np.all(compatible):
        return None  # The established single-tempo path can still run.
    # One bar can be uneven at a fill. Two neighboring different bars are
    # evidence of another tempo and cannot be covered by a later vote.
    compatible[1:-1] |= compatible[:-2] & compatible[2:]
    starts = np.flatnonzero(compatible & ~np.r_[False, compatible[:-1]])
    ends = np.flatnonzero(compatible & ~np.r_[compatible[1:], False]) + 1
    segments = []
    for first, last in zip(starts, ends):
        left, right = int(boundaries[first]), int(boundaries[last])
        if sum(left <= index and index + window_intervals <= right for index in supported) >= 2:
            segments.append((left, right))
    return segments


def _expand_octave_segments(data, beats, bars, segments):
    added_beats, added_heads = [], []
    spans = []
    for left, right in segments:
        added_beats.extend(np.round((beats[left:right] + beats[left + 1:right + 1]) / 2, 3).tolist())
        for head in bars[(bars >= left) & (bars + 4 <= right)]:
            added_heads.append(float(beats[head + 2]))
        spans.append({"start": float(beats[left]), "end": float(beats[right])})
    adjusted = {**data, "bpm": round(2 * float(data["bpm"]), 1),
                "beats": sorted(beats.tolist() + added_beats),
                "downbeats": sorted(data["downbeats"] + added_heads),
                "total_bars": len(bars) + len(added_heads),
                "tempoOctaveResolution": {"method": "tempo_segments", "factor": 2},
                "localTempoOctaveResolution": spans}
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], adjusted["downbeats"])
    return adjusted


def resolve_local_half_time(data: dict, audio_path: Path, activations: dict | None = None,
                            fps: float = 100) -> dict:
    """Restore a missed octave only where the faster backbeat repeats locally."""
    if data.get("tempoOctaveResolution", {}).get("method") == "tempo_segments":
        if activations is None:
            return data
        adjusted = _restore_harmonic_bridge(data, audio_path, activations, fps)
        beats = adjusted["beats"].copy()
        heads = adjusted["downbeats"].copy()
        source_heads = np.asarray(data["downbeats"])
        source_positions = np.searchsorted(data["beats"], source_heads)
        phase_anchors = []
        with sf.SoundFile(audio_path) as audio:
            for span in data["localTempoOctaveResolution"]:
                inside = (source_heads >= span["start"]) & (source_heads <= span["end"])
                # Recover the original detector's heads. Promoted halfway
                # heads share the grid but do not provide independent anchors.
                original_heads = source_heads[inside][::2]
                if (len(original_heads) >= 5
                        and np.all(np.diff(source_positions[inside]) == 4)):
                    phase_anchors.extend(_restore_local_phase(
                        audio, beats, heads, original_heads, activations, fps))
        if phase_anchors:
            adjusted = {**adjusted, "beats": beats, "downbeats": heads,
                        "localTempoPhaseAnchors": phase_anchors}
        adjusted = _track_promoted_pulse(adjusted, audio_path, activations, fps)
        if adjusted is not data:
            for key in ("sections", "automaticSections"):
                if key in data:
                    adjusted[key] = bars_from_sections(adjusted[key], adjusted["downbeats"])
        return adjusted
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
    if activations is not None:
        adjusted = _restore_harmonic_bridge(adjusted, audio_path, activations, fps)
        adjusted = _restore_interrupted_fast_pulse(adjusted, audio_path, activations, fps)
        new_heads = adjusted["downbeats"]
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], new_heads)
    return adjusted


def _decode_pulse(times: np.ndarray, period: np.ndarray, onset: np.ndarray) -> np.ndarray:
    """Find the best beat sequence between two anchors, including its count."""
    scores = np.full(len(times), -np.inf)
    scores[0] = 0
    previous = np.zeros(len(times), dtype=int)
    step = times[1] - times[0]
    for right in range(1, len(times)):
        expected = period[right]
        left = max(0, right - round(1.28 * expected / step))
        stop = right - round(.72 * expected / step) + 1
        if stop <= left:
            continue
        gaps = (times[right] - times[left:stop]) / expected
        choices = scores[left:stop] - 30 * np.log(gaps) ** 2
        best = int(np.argmax(choices))
        scores[right] = choices[best] + onset[right]
        previous[right] = left + best
    if not np.isfinite(scores[-1]):
        return np.empty(0)
    path = [len(times) - 1]
    while path[-1]:
        path.append(previous[path[-1]])
    return times[path[::-1]]


def _track_promoted_pulse(data: dict, audio_path: Path, activations: dict, fps: float) -> dict:
    """Decode timing from audio after deciding the metre's faster pulse level."""
    beats = np.asarray(data["beats"])
    heads = np.asarray(data["downbeats"])
    head_indexes = np.searchsorted(beats, heads)
    model_times = np.arange(len(activations["beat"])) / fps
    repairs = []
    with sf.SoundFile(audio_path) as audio:
        for span in data["localTempoOctaveResolution"]:
            left, right = np.searchsorted(beats, [span["start"], span["end"]])
            if right - left < 8 or right >= len(beats):
                continue
            current = beats[left:right + 1]
            # Reflect the available gaps so an anomalous terminal gap is not
            # repeated in the window and mistaken for an established tempo.
            periods = median_filter(np.diff(current), size=9)
            local_periods = np.r_[periods[0], periods]
            times, bands = _accent_features(audio, current[0] - periods[0], current[-1] + periods[-1])
            if len(times) < 2:
                continue
            hop = times[1] - times[0]
            # Compare against the local mix in each band, so one loud instrument
            # or a mastering-level change cannot set the entire pulse.
            scale = percentile_filter(bands, 90, size=(1, 2 * round(2 * np.median(periods) / hop) + 1))
            evidence = maximum_filter1d(np.minimum(bands / np.maximum(scale, 1e-6), 2),
                                        size=2 * round(.015 / hop) + 1, axis=1)
            mean_onset = evidence.mean(axis=0)
            indexes = head_indexes[(head_indexes >= left) & (head_indexes <= right)] - left
            head_prob = maximum_filter1d(activations["downbeat"], size=2 * round(.02 * fps) + 1)
            confidence = np.interp(current[indexes], model_times, head_prob)
            audible = np.max([np.interp(current[indexes], times, band) for band in evidence], axis=0)
            anchors = indexes[(confidence >= .15) & (audible >= 1)]
            boundaries = np.unique(np.r_[0, anchors, len(current) - 1])
            for first, last in zip(boundaries[:-1], boundaries[1:]):
                # Start at independent bar evidence. When the detector has
                # another such anchor, the decoded count must reach that bar.
                meter_steps = np.diff(indexes[(indexes >= first) & (indexes <= last)])
                if first not in anchors or last - first < 8 or not len(meter_steps):
                    continue
                meter = int(meter_steps[0])
                if not np.all(meter_steps == meter):
                    continue
                start, end = current[[first, last]]
                grid = np.linspace(start, end, max(2, round((end - start) / hop) + 1))
                audio_score = np.interp(grid, times, mean_onset)
                model_score = np.interp(grid, model_times, activations["beat"])
                # Subtract the expected gain of a beat node before comparing
                # paths of different lengths. Otherwise more nodes win by default.
                pulse_score = audio_score + .3 * model_score - .85
                decoded = _decode_pulse(grid, np.interp(grid, current, local_periods), pulse_score)
                if len(decoded) < 2:
                    continue
                # Preserve the metrical phase at the handoff to the next
                # anchor or tempo region. A terminal passage has no handoff.
                terminal = end == beats[-1]
                if not terminal and (len(decoded) - 1 - (last - first)) % meter:
                    continue
                prior = current[first:last + 1]
                following = np.clip(np.searchsorted(decoded, prior), 1, len(decoded) - 1)
                before, after = decoded[following - 1], decoded[following]
                nearest = np.where(prior - before <= after - prior, before, after)
                period = local_periods[first:last + 1]
                moved = abs(prior - nearest) >= .24 * period
                gained = np.interp(nearest, grid, audio_score) - np.interp(prior, grid, audio_score)
                recovered_pulse = np.count_nonzero(moved) >= 2 * meter and np.median(gained[moved]) >= .2
                # An equally spaced interpolation can have the right count
                # and still lead or lag the performance for consecutive
                # beats. Require a common direction and a stronger median
                # acoustic improvement than for a full pulse displacement.
                shift = (nearest - prior)[1:-1]
                interior_gain = gained[1:-1]
                direction = np.sign(np.median(shift))
                resolution = np.maximum(2 / fps, .06 * period[1:-1])
                fine_alignment = (len(decoded) == len(prior) and not moved.any()
                                  and np.count_nonzero((shift * direction >= resolution)
                                                       & (interior_gain > .35)) >= meter
                                  and np.median(interior_gain) >= .6)
                if not (recovered_pulse or fine_alignment):
                    continue
                repairs.append((float(start), float(end), decoded, meter))
    if not repairs:
        return data
    applied = []
    for start, end, decoded, meter in repairs:
        rebuilt = np.round(decoded[:-1], 3)
        beats = np.r_[beats[beats < start], rebuilt, beats[beats >= end]]
        tail = heads[heads >= end]
        if end == beats[-1]:
            tail = [end] if (len(decoded) - 1) % meter == 0 else []
        heads = np.r_[heads[heads < start], rebuilt[::meter], tail]
        applied.append({"start": start, "end": end})
    return {**data, "beats": beats.tolist(), "downbeats": heads.tolist(),
            "total_bars": len(heads), "audioPulseTracking": applied}


def _restore_interrupted_fast_pulse(data: dict, audio_path: Path, activations: dict, fps: float) -> dict:
    """Join two fast passages when audio and intervening bar lines support their pulse."""
    spans = data.get("localTempoOctaveResolution") or []
    if not spans or data.get("interruptedFastPulse"):
        return data
    beats, heads = np.asarray(data["beats"]), np.asarray(data["downbeats"])
    meter_positions = np.searchsorted(beats, heads)
    probability = np.asarray(activations["downbeat"])
    with sf.SoundFile(audio_path) as audio:
        for span in spans:
            left = int(np.searchsorted(heads, span["end"]))
            if left < 2 or left + 4 >= len(heads) or heads[left] != span["end"]:
                continue
            first = meter_positions[left]
            meter = int(first - meter_positions[left - 1])
            if meter < 2 or meter_positions[left - 1] - meter_positions[left - 2] != meter:
                continue
            reference = float(np.median(np.diff(beats[meter_positions[left - 2]:first + 1])))
            bar = reference * meter
            for right in range(left + 3, min(left + 18, len(heads) - 2)):
                last = meter_positions[right]
                rest = np.diff(beats[last:meter_positions[right + 2] + 1])
                if (meter_positions[right + 1] - last == meter
                        and len(rest) == 2 * meter and np.all(abs(rest / reference - 1) < .12)):
                    break
            else:
                continue
            if np.median(np.diff(beats[first:last + 1])) < 1.6 * reference:
                continue
            start, end = float(heads[left]), float(heads[right])
            times, accent = _accent_features(audio, start - reference, end + reference)
            peaks = find_peaks(probability, height=.18, distance=max(1, round(.55 * bar * fps)))[0] / fps
            candidates = [start]
            for peak in peaks[(peaks > start + .5 * bar) & (peaks < end - .5 * bar)]:
                neighboring = abs(times - peak) <= .15 * reference
                local = abs(times - peak) <= reference
                if neighboring.any() and np.any(accent[:, neighboring].max(axis=1)
                                                > np.maximum(np.percentile(accent[:, local], 90, axis=1), 1e-6)):
                    candidates.append(float(peak))
            candidates.append(end)
            counts = [round((b - a) / bar) * meter for a, b in zip(candidates, candidates[1:])]
            if len(counts) < 5 or any(n < meter or n > 3 * meter or abs((b - a) / n / reference - 1) > .12
                                     for a, b, n in zip(candidates, candidates[1:], counts)):
                continue
            grid = np.concatenate([np.linspace(a, b, n, endpoint=False)
                                   for a, b, n in zip(candidates, candidates[1:], counts)])
            pulse = np.sort(np.r_[grid, (grid + np.r_[grid[1:], end]) / 2])
            accents = _sample_accents(audio, pulse, reference * 1.7)
            # The classifier supplies bar lines. Sustained bass attacks must
            # also favor the reconstructed beat over its halfway phase.
            low = np.minimum(accents[:, 0] / max(np.percentile(accents[:, 0], 90), 1e-7), 2)
            if np.mean(low[::2]) < np.mean(low[1::2]) + .12:
                continue
            # Bar lines establish the count. Fit audible beats inside each
            # bar group as well, so local tempo changes cannot turn a long
            # interpolated interval into an apparent offbeat.
            tracked = [_follow_audible_pulse(a, b, n, times, accent, activations["beat"], fps)
                       for a, b, n in zip(candidates, candidates[1:], counts)]
            grid = np.concatenate([positions[:-1] for positions, _ in tracked])
            pulse_anchors = [time for _, knots in tracked for time in knots]
            grid = np.round(grid, 3)
            new_heads = np.r_[heads[:left], grid[::meter], heads[right:]].tolist()
            return {**data, "beats": np.r_[beats[:first], grid, beats[last:]].tolist(),
                    "downbeats": new_heads, "total_bars": len(new_heads),
                    "interruptedFastPulse": {"start": start, "end": end, "intervals": len(grid),
                                             "anchors": candidates, "pulseAnchors": pulse_anchors}}
    return data


def _follow_audible_pulse(start, end, count, times, accents, probability, fps):
    """Follow repeated, audible classifier peaks without moving bar lines."""
    grid = np.linspace(start, end, count + 1)
    if count < 10 or count % 2:
        return grid, []
    period = (end - start) / count
    indexes = np.arange(2, count, 2)
    peaks = find_peaks(probability, height=.18, distance=max(1, round(.5 * period * fps)))[0]
    candidates = []
    for time in grid[indexes]:
        nearby = peaks[abs(peaks / fps - time) <= .55 * period]
        if not len(nearby):
            return grid, []
        peak = float(nearby[np.argmax(probability[nearby])] / fps)
        attack = (times >= peak - .08 * period) & (times <= peak + .16 * period)
        local = abs(times - peak) <= .55 * period
        if (not attack.any() or not np.any(accents[:, attack].max(axis=1)
                                           > np.maximum(np.percentile(accents[:, local], 90, axis=1), 1e-6))):
            return grid, []
        candidates.append(peak)
    knots = np.r_[start, candidates, end]
    # Reject isolated syncopated attacks, a phase swap, and a change to the
    # inferred beat count. A slower accent can time the intervening beat.
    if (np.any(abs(np.diff(knots) / (2 * period) - 1) > .22)
            or np.count_nonzero(abs(grid[indexes] - candidates) >= .25 * period) < 2):
        return grid, []
    return np.interp(np.arange(count + 1), np.arange(0, count + 1, 2), knots), candidates


def find_beat_phase_conflicts(data: dict, audio_path: Path, activations: dict | None, fps: float) -> list[dict]:
    """Flag repeated disagreement between the final pulse, the classifier and audio."""
    beats = np.asarray(data.get("beats") or [], dtype=float)
    if activations is None or len(beats) < 9:
        return []
    between = (beats[:-1] + beats[1:]) / 2
    on, _ = _pulse_evidence(beats, activations, fps)
    off, _ = _pulse_evidence(between, activations, fps)
    conflicts = []
    with sf.SoundFile(audio_path) as audio:
        for first in range(0, len(between) - 7, 4):
            end = first + 8
            gaps = np.diff(beats[first:end + 1])
            period = float(np.median(gaps))
            if period <= 0 or np.any(abs(gaps / period - 1) > .12):
                continue
            shifted = (off[first:end] >= .22) & (off[first:end] > 1.5 * on[first:end] + .06)
            if np.count_nonzero(shifted) < 6:
                continue
            candidates = np.sort(np.r_[beats[first:end], between[first:end]])
            accents = _sample_accents(audio, candidates, period * 1.7)
            scale = np.percentile(accents, 90, axis=0)
            power = np.minimum(accents / np.maximum(scale, 1e-7), 2)
            # A kick or bass attack can be narrowband. The independent
            # classifier agreement and repeated hits constrain false alerts.
            supported = np.any((power[1::2] > power[::2] + .35) & (scale > 1e-7), axis=1)
            if np.count_nonzero(shifted & supported) < 5:
                continue
            start, stop = float(beats[first]), float(beats[end])
            if conflicts and start <= conflicts[-1]["end"]:
                conflicts[-1]["end"] = stop
            else:
                conflicts.append({"start": start, "end": stop})
    return conflicts


def _restore_harmonic_bridge(data: dict, audio_path: Path, activations: dict, fps: float) -> dict:
    """Recover a weakly tracked passage from pitched attacks between firm bar lines."""
    spans = data.get("localTempoOctaveResolution") or []
    if not spans or data.get("harmonicBeatBridge"):
        return data
    beats, heads = np.asarray(data["beats"]), np.asarray(data["downbeats"])
    pulse, head = _pulse_evidence(heads, activations, fps)
    strong = (pulse >= .22) & (head >= .5)
    positions = np.searchsorted(beats, heads)
    with sf.SoundFile(audio_path) as audio:
        for span in spans:
            right = int(np.searchsorted(heads, span["start"]))
            if right + 2 >= len(heads) or not strong[right]:
                continue
            preceding = np.flatnonzero(strong[max(0, right - 8):right])
            if not len(preceding):
                continue
            left = int(preceding[-1]) + max(0, right - 8)
            meter = int(positions[right + 1] - positions[right])
            if right - left < 3 or meter < 2 or positions[right + 2] - positions[right + 1] != meter:
                continue
            first, last = positions[[left, right]]
            after = beats[last:positions[right + 2] + 1]
            reference = float(np.median(np.diff(after)))
            detected_period = float(np.median(np.diff(beats[first:last + 1])))
            delta = heads[right] - heads[left]
            counts = [bars * meter for bars in range(3, 9)
                      if abs(delta / (bars * meter) / reference - 1) <= .1]
            if len(counts) != 1 or detected_period < 1.25 * reference:
                continue
            count = counts[0]
            period = delta / count
            if not _has_harmonic_pulse(audio, heads[left], heads[right], period, detected_period):
                continue
            # The pitched parts establish a period. Two independently
            # detected bar lines establish its phase and close the bridge.
            grid = np.round(np.linspace(heads[left], heads[right], count, endpoint=False), 3)
            new_heads = np.r_[heads[:left], grid[::meter], heads[right:]].tolist()
            return {**data, "beats": np.r_[beats[:first], grid, beats[last:]].tolist(),
                    "downbeats": new_heads, "total_bars": len(new_heads),
                    "harmonicBeatBridge": {"start": float(heads[left]), "end": float(heads[right]),
                                           "intervals": count}}
    return data


def _has_harmonic_pulse(audio: sf.SoundFile, start: float, end: float,
                        period: float, detected_period: float) -> bool:
    rate = audio.samplerate
    first = round(start * rate)
    audio.seek(first)
    samples = audio.read(round(end * rate) - first, dtype="float32", always_2d=True)
    factor = max(1, round(rate / 11025))
    samples = resample_poly(samples.T, 1, factor, axis=1)
    rate = rate / factor
    size = 2 ** round(np.log2(rate * .046))
    hop = max(1, round(rate * .005))
    if samples.shape[-1] < size:
        return False
    frequencies, times, spectrum = stft(samples, fs=rate, nperseg=size, noverlap=size - hop)
    magnitude = np.mean(abs(spectrum), axis=0)
    harmonic = median_filter(magnitude, size=(1, 21))
    percussive = median_filter(magnitude, size=(19, 1))
    magnitude *= harmonic ** 2 / (harmonic ** 2 + percussive ** 2 + 1e-12)
    # Voices and pitched accompaniment can contribute in different bands.
    # Score recurrence independently so a loud drum attack cannot dominate.
    flux = np.maximum(np.diff(magnitude, axis=1, prepend=magnitude[:, :1]), 0)
    onsets = [flux[(frequencies >= low) & (frequencies < high)].sum(axis=0)
              for low, high in ((85, 330), (330, 1200), (1200, 3000))]
    # Require the faster pulse on both sides of the passage. The middle can
    # be sparse, for example where the voice pauses between phrases.
    for indexes in np.array_split(np.flatnonzero(times >= period), 3)[::2]:
        if not len(indexes):
            return False
        supported = False
        for band_onsets in onsets:
            onset = band_onsets[indexes]
            scale = np.percentile(onset, 92)
            if scale <= 1e-7:
                continue
            onset = np.minimum(onset / scale, 2)
            onset -= onset.mean()
            power = float(onset @ onset)
            if power <= 1e-7:
                continue
            correlation = correlate(onset, onset)[len(onset) - 1:] / power

            def recurrence(pulse_period):
                lo = max(1, round(.94 * pulse_period * rate / hop))
                hi = min(len(correlation), round(1.06 * pulse_period * rate / hop) + 1)
                return float(correlation[lo:hi].max()) if lo < hi else 0.0

            faster, old = recurrence(period), recurrence(detected_period)
            if faster >= .18 and faster >= old + .08:
                supported = True
                break
        if not supported:
            return False
    return True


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
    confidence = []
    for time in source_heads:
        center = round(time * fps)
        radius = round(.65 * period * fps)
        start, stop = max(0, center - radius), min(len(model_heads), center + radius + 1)
        if start >= stop:
            candidates.append(None)
            confidence.append(0.)
            continue
        candidate = (start + int(np.argmax(model_heads[start:stop]))) / fps
        strength = float(model_heads[round(candidate * fps)])
        confidence.append(strength)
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
        baseline = model_heads[center] if 0 <= center < len(model_heads) else 0.
        supports_shift = strength > 2 * baseline and (foreground > 2 * original).any()
        if not audible or (not supports_shift if moved else strength < .15):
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
        # Measure confidence over the recurring phrase. Independent audio
        # and the model must agree at each moved head, but one lower model
        # score must not split an otherwise well-supported rhythm.
        if np.median(confidence[first:index]) < .15:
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
