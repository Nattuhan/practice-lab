"""Conservative beat repair supported by attacks in the source audio.

Timing alone cannot distinguish syncopation from a real tempo change. Compare
source attacks too; for short ambiguous rhythmic aliases, preserve a strongly
established clock unless the recording decisively supports the changed pulse.
"""
from pathlib import Path
from statistics import median

import numpy as np
import soundfile as sf
from scipy.signal import find_peaks

from .metrical_tempo import _accent_features, _alternation
from .timing import bars_from_sections


def _attacks(audio: sf.SoundFile, start: float, end: float, relative_threshold: float,
             beat_period: float | None = None) -> list[tuple[float, float]]:
    rate = audio.samplerate
    first = max(0, int(start * rate))
    audio.seek(first)
    samples = audio.read(max(0, int(end * rate) - first), always_2d=True, dtype="float32")
    # Scale onset resolution and peak separation with the musical pulse so
    # the same rhythm is evaluated consistently at different playback tempos.
    hop_seconds = beat_period / 64 if beat_period else .005
    separation = beat_period / 3 if beat_period else .1
    hop = max(1, round(rate * hop_seconds))
    count = len(samples) // hop
    if count < 4:
        return []
    # Average channel power, not samples: opposite stereo phases must not cancel.
    power = np.mean(samples[:count * hop].reshape(count, hop, -1) ** 2, axis=(1, 2))
    envelope = np.sqrt(power)
    onset = np.maximum(0, envelope - np.r_[envelope[:2], envelope[:-2]])
    maximum = float(onset.max())
    if maximum <= 1e-7:
        return []
    indexes, properties = find_peaks(onset, distance=max(1, round(separation * rate / hop)),
                                    prominence=maximum * relative_threshold)
    return [(round((first + int(index) * hop) / rate, 3), float(strength))
            for index, strength in zip(indexes, properties["prominences"])]


def _candidate_spans(data: dict) -> list[tuple[float, float, float]]:
    downbeats = data.get("downbeats") or []
    bpm = float(data.get("bpm") or 0)
    if bpm <= 0 or len(downbeats) < 12:
        return []
    bar = 240 / bpm
    gaps = np.diff(downbeats)
    candidates = []
    index = 3
    while index < len(gaps) - 3:
        if not 1.08 * bar <= gaps[index] <= 1.3 * bar:
            index += 1
            continue
        first = index
        while index < len(gaps) and 1.08 * bar <= gaps[index] <= 1.3 * bar:
            index += 1
        if index > len(gaps) - 3 or not 4 <= index - first <= 16:
            continue
        before, after = gaps[first - 3:first], gaps[index:index + 3]
        flank = list(before) + list(after)
        period = median(flank) / 4
        # Both sides must independently agree. A sustained tempo change is not
        # an error, even if its own beat intervals are very regular.
        if any(abs(gap / (4 * period) - 1) > 0.04 for gap in flank):
            continue
        if abs(median(before) / median(after) - 1) > 0.025:
            continue
        candidates.append((float(downbeats[first]), float(downbeats[index]), period))
    return candidates


def _audio_supported_spans(audio: sf.SoundFile, start: float, end: float, period: float) -> list[dict]:
    beat_count = round((end - start) / (4 * period)) * 4
    if not 16 <= beat_count <= 64:
        return []
    fitted_period = (end - start) / beat_count
    if abs(fitted_period / period - 1) > 0.025:
        return []
    attacks = _attacks(audio, start - 0.08, end + 0.08, 0.3)
    if len(attacks) < 6:
        return []
    times = [time for time, _ in attacks]
    positions = [(time - start) / fitted_period for time in times]
    eighths = [round(position * 2) for position in positions]
    # Infer each accent's eighth-note position from the audio; no particular
    # accent sequence or song identity is prescribed. Require both offbeats and
    # independently audible bar heads across the span before filling its grid.
    if (any(abs(position - eighth / 2) > 0.14 for position, eighth in zip(positions, eighths))
            or len(set(eighths)) != len(eighths)
            or sum(eighth % 2 != 0 for eighth in eighths) < 2
            or eighths[0] != 0 or eighths[-1] != beat_count * 2):
        return []
    if max(abs(times[0] - start), abs(times[-1] - end)) > period * 0.1:
        return []
    anchors = [(time, eighth // 2) for time, eighth in zip(times, eighths) if eighth % 8 == 0]
    if len(anchors) < 3:
        return []
    anchors[0], anchors[-1] = (start, 0), (end, beat_count)
    return [{"start": left[0], "end": right[0], "intervals": right[1] - left[1]}
            for left, right in zip(anchors, anchors[1:])]


def _resolve_leading_half_time(audio: sf.SoundFile, data: dict) -> tuple[dict, dict | None]:
    """Read a sparse opening backwards from the following established pulse.

    Long intro notes do not have to attack on every quarter note. A sustained
    near-2:1 switch is first a change of tracking density; retain an actual
    slower backbeat when repeated timbral evidence resolves it that way.
    """
    beats = np.asarray(data.get("beats") or [], dtype=float)
    if len(beats) < 25 or np.any(np.diff(beats) <= 0):
        return data, None
    gaps = np.diff(beats)
    for boundary in range(8, len(gaps) - 15):
        following = gaps[boundary:boundary + 16]
        period = float(np.median(following))
        if (np.max(abs(following[:4] / period - 1)) > .12
                or np.mean(abs(following / period - 1) < .12) < .9):
            continue
        slow = abs(gaps[:boundary] / (2 * period) - 1) < .15
        if np.mean(slow) < .9:
            continue
        last = boundary
        while last and not slow[last - 1]:
            last -= 1
        if last < 8 or not np.all(slow[:last]):
            continue
        starts = list(range(0, last - 3, 4))
        if starts[-1] + 4 < last:
            starts.append(last - 4)
        votes, audible = [], 0
        for index in starts:
            window = beats[index:index + 5]
            local_period = float(np.median(np.diff(window))) / 2
            grid = np.sort(np.r_[window, (window[:-1] + window[1:]) / 2])
            # Sustained chords are useful continuity evidence even when their
            # next attack is several beats away. Silence is not an intro clock.
            first = max(0, round(window[0] * audio.samplerate))
            audio.seek(first)
            samples = audio.read(round((window[-1] - window[0]) * audio.samplerate),
                                 always_2d=True, dtype="float32")
            if not len(samples) or float(np.mean(samples ** 2)) < 1e-10:
                continue
            frame = max(1, round(audio.samplerate * local_period / 8))
            count = len(samples) // frame
            if not count:
                continue
            rms = np.sqrt(np.mean(samples[:count * frame].reshape(count, frame, -1) ** 2, axis=(1, 2)))
            held_notes = np.mean(rms > max(1e-5, float(np.percentile(rms, 75)) * .03)) >= .8
            if not held_notes:
                # Isolated slow attacks can be a genuine slower introduction.
                # Require either sustained notes (unresolved beat density) or
                # audible attacks that the old sparse tracking misses.
                attacks = _attacks(audio, window[0], window[-1], .1, local_period)
                if len(attacks) < 3:
                    continue
                attack_times, strengths = np.asarray(attacks).T
                old_distance = np.min(abs(attack_times[:, None] - window[None, :]), axis=1) / local_period
                new_distance = np.min(abs(attack_times[:, None] - grid[None, :]), axis=1) / local_period
                old_fit = float(np.average(old_distance, weights=strengths))
                new_fit = float(np.average(new_distance, weights=strengths))
                if old_fit < .35 or new_fit > .34 or old_fit - new_fit < .1:
                    continue
            audible += 1
            times, features = _accent_features(audio, window[0] - local_period,
                                                window[-1] + local_period)
            if not len(times):
                continue
            accents = []
            for beat in grid[:-1]:
                nearby = (times >= beat - .07 * local_period) & (times <= beat + .1 * local_period)
                accents.append(features[:, nearby].max(axis=1) if nearby.any() else np.zeros(3))
            accents = np.asarray(accents)
            scale = np.percentile(accents, 90, axis=0)
            if np.min(scale) >= 1e-7:
                accents = np.minimum(accents / scale, 2)
                original, _ = _alternation(accents[::2])
                faster, _ = _alternation(accents)
                if original > .15 and original - faster > .1:
                    votes.append(1)
                elif faster > .15 and faster - original > .1:
                    votes.append(2)
        # Prefer continuity for unresolved long notes, but do not overwrite a
        # clearly established slow kick/snare pattern with its eighth notes.
        slow_votes = votes.count(1)
        if (audible < max(2, len(starts) * .8)
                or (slow_votes >= 2 and slow_votes >= .5 * len(starts)
                    and slow_votes >= (2 / 3) * len(votes))):
            return data, {"factor": 1, "end": float(beats[last])}
        prefix = np.sort(np.r_[beats[:last + 1], (beats[:last] + beats[1:last + 1]) / 2])
        expanded = np.round(np.r_[prefix, beats[last + 1:]], 3).tolist()
        heads = list(data.get("downbeats") or [])
        # Infer the meter from the following measured bars. The intro's old
        # four-count bars can span two real bars at the recovered pulse.
        positions = np.unique(np.argmin(abs(np.asarray(heads)[:, None] - beats[None, :]), axis=1)) if heads else np.array([], dtype=int)
        after = positions[(positions >= boundary) & (positions <= boundary + 32)]
        before = positions[positions <= last]
        meters = np.diff(after)
        if (len(meters) >= 3 and np.all(meters == meters[0]) and meters[0] >= 2
                and len(before) >= 2 and np.all(np.diff(before) == meters[0])):
            heads = ([round(float(prefix[i]), 3) for i in range(2 * int(before[0]), len(prefix), int(meters[0]))]
                     + [head for head in heads if head > beats[last]])
        adjusted = {**data, "beats": expanded, "downbeats": heads, "total_bars": len(heads)}
        for key in ("sections", "automaticSections"):
            if key in data:
                adjusted[key] = bars_from_sections(data[key], heads)
        return adjusted, {"factor": 2, "method": "following_pulse_continuity", "start": float(beats[0]),
                          "end": float(beats[last]), "followingStart": float(beats[boundary]),
                          "insertedBeats": last, "evaluatedWindows": len(starts),
                          "slowBackbeatVotes": slow_votes, "fasterBackbeatVotes": votes.count(2)}
    return data, None


def _missing_intro(audio: sf.SoundFile, data: dict) -> dict | None:
    beats = data.get("beats") or []
    downbeats = data.get("downbeats") or []
    if len(beats) < 32 or not downbeats:
        return None
    leading = np.asarray(beats[:32], dtype=float)
    period, _ = np.polyfit(np.arange(len(leading)), leading, 1)
    first = float(beats[0])
    if first < 2 * period:
        return None
    if any(abs(gap / period - 1) > 0.1 for gap in np.diff(leading)):
        return None
    first_head_index = int(round((downbeats[0] - first) / period))
    if not 0 <= first_head_index < 4:
        return None
    if any(abs((downbeats[i] - first) / period - (first_head_index + i * 4)) > 0.15
           for i in range(min(8, len(downbeats)))):
        return None

    rate = audio.samplerate
    audio.seek(0)
    samples = audio.read(min(audio.frames, int((first + 16 * period) * rate)),
                         always_2d=True, dtype="float32")
    frame = max(1, round(rate * period / 2))
    frame_count = len(samples) // frame
    if frame_count < 8:
        return None
    rms = np.sqrt(np.mean(samples[:frame_count * frame].reshape(frame_count, frame, -1) ** 2,
                          axis=(1, 2)))
    frame_times = (np.arange(frame_count) + 1) * frame / rate
    after = rms[(frame_times >= first) & (frame_times <= first + 8 * period)]
    if not len(after):
        return None
    threshold = max(1e-4, float(np.percentile(after, 75)) * .03)
    before_mask = frame_times <= first
    before_times, before_active = frame_times[before_mask], rms[before_mask] > threshold
    active_indexes = np.flatnonzero(before_active)
    if not len(active_indexes):
        return None
    # The beat-scaled frames above establish continuity; use finer frames for
    # the actual boundary so a frame beginning in silence does not add a beat.
    edge_frame = max(1, round(rate * min(.02, period / 16)))
    edge_count = min(len(samples), int(first * rate)) // edge_frame
    edge_rms = np.sqrt(np.mean(
        samples[:edge_count * edge_frame].reshape(edge_count, edge_frame, -1) ** 2,
        axis=(1, 2)))
    edge_active = np.flatnonzero(edge_rms > threshold)
    if not len(edge_active):
        return None
    audible_start = float(edge_active[0] * edge_frame / rate)
    attacks = [attack for attack in _attacks(audio, 0, first + period / 2, .035, period)
               if attack[0] >= audible_start - period / 2]
    intervals = int(np.floor((first - audible_start) / period + .5))
    if not 2 <= intervals <= min(32, int(first / period)):
        return None

    active_rms = rms[before_mask][active_indexes[0]:]
    active_fraction = float(np.mean(before_active[active_indexes[0]:]))
    smooth_change = (float(np.median(abs(np.diff(active_rms))))
                     / max(float(np.median(active_rms)), 1e-7))
    sustained_intro = active_fraction >= .8 and smooth_change < .12
    if len(attacks) >= 2 and not sustained_intro:
        times, strengths = np.asarray(attacks).T
        positions = (times - first) / period
        eighth_distance = abs(positions * 2 - np.rint(positions * 2)) / 2
        if (times[-1] - times[0] < period
                or np.average(eighth_distance < .12, weights=strengths) < .6
                or np.average(eighth_distance, weights=strengths) > .12):
            return None
    elif not sustained_intro:
        return None
    return {"start": first, "period": round(float(period), 6),
            "intervals": intervals, "firstDownbeatIndex": first_head_index}


def sparse_bass_onset(audio_path: Path, first: float, period: float) -> float | None:
    """Find the start of a sparse bass intro whose pulse has already been fitted."""
    if first < period / 2:
        return None
    with sf.SoundFile(audio_path) as audio:
        rate = audio.samplerate
        frame = max(1, round(rate * period / 16))
        # Read a little past the first detected beat to distinguish a short
        # pickup from noise. Frame power also handles antiphase stereo sources.
        end = min(audio.frames, int((first + 4 * period) * rate))
        if end < 2 * frame:
            return None
        rms = np.concatenate([
            np.sqrt(np.mean(block.reshape(-1, frame, audio.channels) ** 2, axis=(1, 2)))
            for block in audio.blocks(blocksize=128 * frame, frames=end // frame * frame,
                                      dtype="float32", always_2d=True)
        ])
        # Find the first sustained sound. Quiet room tone and isolated
        # impulses cannot set the onset or the level reference.
        sustained = np.minimum(rms[:-1], rms[1:])
        threshold = max(1e-4, .12 * float(sustained.max()))
        starts = np.flatnonzero(sustained > threshold)
        if not len(starts):
            return None
        onset = int(starts[0])
        if onset * frame / rate >= first - period / 2:
            return None

        # The existing rhythm check handles aligned percussion. This fallback
        # needs evidence of a held low note before extending over an ambiguous
        # prefix, since loud speech or crowd noise can also pass the level test.
        end_of_note = np.flatnonzero(rms[onset:] <= threshold)
        note_frames = int(end_of_note[0]) if len(end_of_note) else len(rms) - onset
        check_frames = min(note_frames, 16)
        if check_frames < 8:
            return None
        audio.seek(onset * frame)
        samples = audio.read(check_frames * frame, dtype="float32", always_2d=True)
        window = np.hanning(4 * frame)[:, None]
        frequencies = np.fft.rfftfreq(len(window), 1 / rate)
        bass_band = (frequencies >= 40) & (frequencies <= 350)
        if not np.any(bass_band):
            return None
        for start in range(0, check_frames - 5, 2):
            # Two overlapping quarter-beat windows reject isolated transients.
            pairs = [samples[i * frame:(i + 4) * frame] for i in (start, start + 2)]
            power = np.mean(abs(np.fft.rfft(pairs * window, axis=1)) ** 2, axis=2)
            bass = power[:, bass_band]
            total = power[:, 1:].sum(axis=1)
            if np.all((bass.sum(axis=1) > .5 * total) & (bass.max(axis=1) > .12 * total)):
                return onset * frame / rate
    return None


def _missing_sparse_bass_intro(audio: sf.SoundFile, audio_path: Path, data: dict) -> dict | None:
    beats = np.asarray(data.get("beats") or [], dtype=float)
    heads = np.asarray(data.get("downbeats") or [], dtype=float)
    if len(beats) < 9 or len(heads) < 3:
        return None
    first = float(beats[0])
    gaps = np.diff(beats[:9])
    typical = float(np.median(gaps))
    if typical <= 0 or np.max(abs(gaps / typical - 1)) > .12:
        return None
    head_indexes = np.searchsorted(beats, heads[:3])
    meter = int(head_indexes[1] - head_indexes[0])
    if (not 2 <= meter <= 12 or head_indexes[0] >= meter
            or np.any(head_indexes >= len(beats)) or np.diff(head_indexes)[1] != meter
            or not np.allclose(beats[head_indexes], heads[:3], atol=.003, rtol=0)):
        return None

    onset = sparse_bass_onset(audio_path, first, typical)
    if onset is None:
        return None
    attacks = [(time, strength) for time, strength in _attacks(audio, onset - typical / 4, first, .16, typical)
               if onset <= time < first]
    if len(attacks) < 3 or attacks[-1][0] - attacks[0][0] < typical:
        return None
    times, weights = np.asarray(attacks).T
    # The local median and local slope estimate the same pulse differently
    # when detector frames jitter. Let bass attacks choose between them, but
    # keep the first measured beat as the phase anchor in either case.
    slope = float(np.polyfit(np.arange(9), beats[:9], 1)[0])
    candidates = np.asarray([typical, slope])
    positions = (times[None, :] - first) / candidates[:, None]
    distances = abs(positions * 2 - np.rint(positions * 2)) / 2
    fit = np.average(distances, weights=weights, axis=1)
    best = int(np.argmin(fit))
    period = float(candidates[best])
    if fit[best] > .10 or np.average(distances[best] < .125, weights=weights) < .60:
        return None
    intervals = int(np.floor((first - onset) / period + .125))
    if not 1 <= intervals <= min(32, int(first / period)):
        return None
    return {"start": first, "period": period, "intervals": intervals, "meter": meter,
            "firstDownbeatIndex": int(head_indexes[0]), "method": "local_bass_pulse"}


def _missing_outro(audio: sf.SoundFile, data: dict) -> dict | None:
    """Extend a proven constant clock when the detector drops the song ending."""
    beats = np.asarray(data.get("beats") or [], dtype=float)
    downbeats = np.asarray(data.get("downbeats") or [], dtype=float)
    if len(beats) < 64 or len(downbeats) < 16:
        return None
    gaps = np.diff(beats)
    typical = float(np.median(gaps))
    if typical <= 0 or np.any(gaps <= 0):
        return None
    cuts = np.r_[0, np.flatnonzero(abs(gaps / typical - 1) > .1) + 1, len(beats)]
    left, right = max(zip(cuts[:-1], cuts[1:]), key=lambda pair: pair[1] - pair[0])
    if right - left < 32:
        return None
    period, phase = np.polyfit(np.arange(right - left), beats[left:right], 1)
    for _ in range(4):
        indexes = np.rint((beats - phase) / period)
        consistent = abs(beats - (phase + indexes * period)) < .12 * period
        if np.count_nonzero(consistent) < 32:
            return None
        period, phase = np.polyfit(indexes[consistent], beats[consistent], 1)
    if np.mean(consistent) < .8:
        return None

    # If the terminal detections first drift away from the established clock,
    # replace from the last reliable beat. Otherwise extend after the last beat.
    bad = np.flatnonzero(abs(gaps / period - 1) > .1)
    tail_bad = bad[bad >= max(0, len(gaps) - 64)]
    anchor_index = int(tail_bad[0]) if len(tail_bad) else len(beats) - 1
    anchor = float(beats[anchor_index])
    duration = min(float(data.get("duration") or audio.frames / audio.samplerate),
                   audio.frames / audio.samplerate)
    if duration - anchor < 4 * period:
        return None

    # Find the end of the contiguous audible tail. This lets a proven clock
    # continue through held notes and fades, where no new onset exists. Stop at
    # the first sustained silence instead of extending into later video audio.
    rate = audio.samplerate
    first = max(0, int((anchor - 16 * period) * rate))
    audio.seek(first)
    samples = audio.read(max(0, int(duration * rate) - first), always_2d=True,
                         dtype="float32")
    frame = max(1, round(rate * period / 2))
    frame_count = len(samples) // frame
    if frame_count < 8:
        return None
    rms = np.sqrt(np.mean(samples[:frame_count * frame].reshape(frame_count, frame, -1) ** 2,
                          axis=(1, 2)))
    frame_times = first / rate + (np.arange(frame_count) + 1) * frame / rate
    before = rms[frame_times <= anchor]
    if not len(before):
        return None
    threshold = max(1e-4, float(np.percentile(before, 75)) * .03)
    tail_mask = frame_times > anchor
    tail_times, tail_active = frame_times[tail_mask], rms[tail_mask] > threshold
    if not np.any(tail_active):
        return None
    stop = len(tail_active)
    inactive_run = 0
    for index, active in enumerate(tail_active):
        inactive_run = 0 if active else inactive_run + 1
        if inactive_run >= 4:
            stop = index - inactive_run + 1
            break
    active_indexes = np.flatnonzero(tail_active[:stop])
    if not len(active_indexes):
        return None
    audible_end = float(tail_times[active_indexes[-1]])
    intervals = int(np.floor((audible_end - anchor) / period + .1))
    if intervals < 4:
        return None
    end = anchor + intervals * period
    # This path may replace drifting terminal detections. A brief rest inside
    # a later passage must not make the replacement truncate valid detections.
    if end < beats[-1] - period:
        return None
    attacks = [attack for attack in _attacks(audio, anchor, duration, .1, period)
               if attack[0] <= audible_end + period / 2]
    active_rms = rms[tail_mask][:stop]
    active_fraction = float(np.mean(tail_active[:stop]))
    smooth_change = (float(np.median(abs(np.diff(active_rms))))
                     / max(float(np.median(active_rms[tail_active[:stop]])), 1e-7))
    sustained_tail = active_fraction >= .8 and smooth_change < .12
    required_attacks = max(3, min(8, intervals // 2))
    if sustained_tail:
        # A held sine or pad can create weak envelope peaks from frame
        # boundaries. Compare prominence with the tail's own sound level;
        # genuine drum hits in a continuously loud mix remain salient.
        salient = float(np.median(active_rms[tail_active[:stop]])) * .1
        attacks = [attack for attack in attacks if attack[1] >= salient]
    if len(tail_bad) and len(attacks) >= 3:
        # A few real final beats can change tempo before a long held fade.
        # Their evidence must not disappear just because the fade makes the
        # required onset count larger. Keep source-supported detections unless
        # the established clock improves their fit, using the same margin as
        # the dense-onset path below. Weak envelope peaks cannot veto a repair.
        observed = np.asarray([attack for attack in attacks
                               if attack[0] <= beats[-1] + .12 * period])
        if len(observed) >= 3:
            times, strengths = observed.T
            original = beats[anchor_index:]
            nearest = np.argmin(abs(times[:, None] - original[None, :]), axis=1)
            old_distance = abs(times - original[nearest]) / period
            positions = (times - anchor) / period
            quarter_distance = abs(positions - np.rint(positions))
            supported = old_distance < .12
            if (len(np.unique(nearest[supported])) >= 3
                    and np.average(supported, weights=strengths) >= .7
                    and np.average(old_distance - quarter_distance, weights=strengths) < .08):
                return None
    # Continuous, compressed music can have smooth RMS too. Audible attacks
    # take precedence over the held-note heuristic: otherwise a conflicting
    # rhythm is silently extrapolated as a constant click all the way to EOF.
    if len(attacks) >= required_attacks:
        times, strengths = np.asarray(attacks).T
        positions = (times - anchor) / period
        quarter_distance = abs(positions - np.rint(positions))
        eighth_distance = abs(positions * 2 - np.rint(positions * 2)) / 2
        if (np.average(eighth_distance < .12, weights=strengths) < .65
                or np.average(quarter_distance < .12, weights=strengths) < .2
                or np.average(eighth_distance, weights=strengths) > .1):
            return None
        if len(tail_bad):
            original = beats[anchor_index:]
            old_distance = np.min(abs(times[:, None] - original[None, :]), axis=1) / period
            if float(np.average(old_distance - quarter_distance, weights=strengths)) < .08:
                return None
        strong = strengths >= float(np.max(strengths)) * .15
        supported_quarters = np.rint(positions[strong & (quarter_distance < .12)]).astype(int)
        if len(supported_quarters):
            intervals = max(intervals, int(np.max(supported_quarters)))
            end = anchor + intervals * period
        # Drum fills can weaken quarter-note accents, but every eight-beat
        # window must retain some phase evidence.
        window_starts = np.arange(anchor, max(anchor, end - 8 * period), 8 * period).tolist()
        window_starts.append(max(anchor, end - 8 * period))
        for window_start in window_starts:
            window_end = min(end, window_start + 8 * period)
            mask = (times >= window_start) & (times <= window_end)
            if np.count_nonzero(mask) < 3:
                return None
            if (np.average(eighth_distance[mask] < .12, weights=strengths[mask]) < .4
                    and np.average(eighth_distance[mask], weights=strengths[mask]) > .15):
                return None
    else:
        # Sparse onsets are valid only for a continuously sounding held/fading
        # ending. Pulses at a conflicting tempo leave inactive gaps and fail.
        if not sustained_tail:
            return None
    previous_heads = downbeats[downbeats <= anchor + .12 * period]
    if not len(previous_heads):
        return None
    downbeat_offset = int(round((anchor - previous_heads[-1]) / period)) % 4
    return {"start": round(anchor, 3), "end": round(float(end), 3),
            "intervals": intervals, "downbeatOffset": downbeat_offset}


def _missing_fill_outro(audio: sf.SoundFile, data: dict) -> dict | None:
    """Continue a locally stable pulse through a dense, undetected final fill."""
    beats = np.asarray(data.get("beats") or [], dtype=float)
    downbeats = np.asarray(data.get("downbeats") or [], dtype=float)
    if len(beats) < 17 or len(downbeats) < 4:
        return None
    recent = beats[-17:]
    anchor = float(recent[-1])
    steps = np.arange(-16, 1)
    period, _ = np.polyfit(steps, recent, 1)
    if (period <= 0 or np.any(np.diff(recent) <= 0)
            or np.max(abs(recent - (anchor + steps * period))) > .12 * period):
        return None
    heads = np.argmin(abs(downbeats[-4:, None] - beats[None, :]), axis=1)
    meter = int(heads[-1] - heads[-2])
    offset = len(beats) - 1 - int(heads[-1])
    if (meter < 2 or not 0 <= offset < meter or np.any(np.diff(heads) != meter)
            or np.any(abs(beats[heads] - downbeats[-4:]) > .12 * period)):
        return None

    # Measure the first sustained drop relative to the music immediately before
    # the fill. The rest of the WAV can include resonance or unrelated audio.
    rate = audio.samplerate
    duration = min(float(data.get("duration") or audio.frames / rate), audio.frames / rate)
    limit = min(duration, anchor + 32 * period)
    frame = max(1, round(rate * period / 8))
    anchor_frame = round(anchor * rate)
    first = anchor_frame - 64 * frame
    if first < 0 or limit - anchor < 2 * period:
        return None
    audio.seek(first)
    samples = audio.read(round(limit * rate) - first, always_2d=True, dtype="float32")
    count = len(samples) // frame
    rms = np.sqrt(np.mean(samples[:count * frame].reshape(count, frame, -1) ** 2,
                          axis=(1, 2)))
    threshold = max(1e-4, float(np.percentile(rms[:64], 75)) * .25)
    tail = rms[64:]
    quiet = np.ones(8, dtype=int)
    quiet_runs = np.flatnonzero(np.convolve(tail <= threshold, quiet, mode="valid") == len(quiet))
    if len(quiet_runs):
        edge = (anchor_frame + quiet_runs[0] * frame) / rate
    elif limit == duration:
        edge = duration
    else:
        return None
    if edge - anchor < 2 * period:
        return None

    strikes = np.asarray([time for time, _ in _attacks(
        audio, max(0, anchor - .12 * period), min(duration, edge + .25 * period), .12, period)
        if anchor + .15 * period < time <= edge])
    if len(strikes) < 4 or strikes[0] - anchor > period:
        return None
    gaps = np.diff(strikes)
    if np.max(gaps) > 2 * period or np.mean(gaps < .75 * period) < .75:
        return None
    # A regular fast pulse at an unrelated phase is evidence for a new clock,
    # whereas the spacing between hits in a drum fill can vary substantially.
    for subdivision in (2, 3):
        positions = (strikes - anchor) * subdivision / period
        if np.mean(abs(positions - np.rint(positions)) < .24) >= .75:
            break
    else:
        if np.mean(abs(gaps - np.median(gaps)) < .08 * period) >= .8:
            return None

    # Inspect the final hits at finer resolution than the fill's main pulse.
    # Fit only the missing intervals between the measured beat and final hit.
    final_hits = [time for time, _ in _attacks(
        audio, max(anchor, edge - 1.6 * period), min(duration, edge + .22 * period), .35, period / 3)
        if edge - period <= time <= edge and time >= strikes[-1] - .12 * period]
    if not final_hits:
        return None
    end = final_hits[-1]
    intervals = round((end - anchor) / period)
    if intervals < 2 or abs((end - anchor) / intervals - period) > .12 * period:
        return None
    return {"start": anchor, "end": end, "intervals": intervals, "downbeatOffset": offset,
            "meter": meter, "method": "continuing_final_fill"}


def _apply_verified_grid(data: dict, correction: dict) -> dict:
    beats = list(data["beats"])
    downbeats = list(data.get("downbeats") or [])
    for span in correction["spans"]:
        start, end, count = span["start"], span["end"], span["intervals"]
        grid = [round(start + (end - start) * i / count, 3) for i in range(count + 1)]
        beats = sorted([b for b in beats if b < start or b > end] + grid)
        heads = grid[::4]
        if span.get("preserve_end_downbeat") and end not in heads:
            # A short bar may end the bridge. Its right anchor is measured,
            # so never shift every later bar just to enforce four-beat meter.
            heads.append(end)
        downbeats = sorted([b for b in downbeats if b < start or b > end] + heads)
    if any(span.get("rebuild_downbeats") for span in correction["spans"]):
        # A missed beat changes subsequent bar numbering too. Keep the first
        # measured bar head and count the repaired beats, not the old detections.
        first = min(range(len(beats)), key=lambda i: abs(beats[i] - data["downbeats"][0]))
        # A separately verified short-bar anchor can coexist with a real
        # missed-beat repair elsewhere. Recount between those anchors instead
        # of letting the other repair erase the preserved boundary again.
        anchors = {first}
        for span in correction["spans"]:
            if span.get("preserve_end_downbeat"):
                index = min(range(len(beats)), key=lambda i: abs(beats[i] - span["end"]))
                if index > first:
                    anchors.add(index)
        boundaries = sorted(anchors) + [len(beats)]
        downbeats = [beats[index] for left, right in zip(boundaries[:-1], boundaries[1:])
                     for index in range(left, right, 4)]
    if correction.get("intro"):
        anchor = correction["intro"]["start"]
        period = correction["intro"]["period"]
        intervals = correction["intro"]["intervals"]
        head_index = correction["intro"]["firstDownbeatIndex"]
        meter = correction["intro"].get("meter", 4)
        leading = [(i, round(anchor - i * period, 3))
                   for i in range(intervals, -1, -1)]
        beats = sorted([b for b in beats if b > anchor] + [b for _, b in leading])
        downbeats = sorted([b for b in downbeats if b > anchor]
                           + [b for i, b in leading if (i + head_index) % meter == 0])
    if correction.get("outro"):
        outro = correction["outro"]
        anchor, end, count = outro["start"], outro["end"], outro["intervals"]
        grid = [round(anchor + (end - anchor) * i / count, 3) for i in range(count + 1)]
        beats = sorted([b for b in beats if b < anchor] + grid)
        offset = int(outro["downbeatOffset"])
        meter = outro.get("meter", 4)
        heads = [beat for index, beat in enumerate(grid) if (offset + index) % meter == 0]
        downbeats = sorted([b for b in downbeats if b < anchor] + heads)
    adjusted = {**data, "beats": beats, "downbeats": downbeats, "total_bars": len(downbeats)}
    for key in ("sections", "automaticSections"):
        if key in data:
            adjusted[key] = bars_from_sections(data[key], downbeats)
    return adjusted


def _dominant_grid_spans(audio: sf.SoundFile, data: dict) -> list[dict]:
    """Bridge detector failures only when the recording supports a stable grid.

    A rounded BPM is not a clock: fit the period from a long uninterrupted run,
    then refine it with phase-consistent detections. Never derive the clock from
    the number of detections inside a failed span (beats may be missing there).
    """
    beats = np.asarray(data.get("beats") or [], dtype=float)
    downbeats = np.asarray(data.get("downbeats") or [], dtype=float)
    if len(beats) < 64 or len(downbeats) < 16:
        return []
    # Recounting bars is only safe for a consistently detected four-beat meter.
    # Preserve mixed meters rather than extending a majority meter over them.
    detected_bar_positions = np.argmin(abs(downbeats[:, None] - beats[None, :]), axis=1)
    meter_steps = np.diff(detected_bar_positions)
    if np.any(~np.isin(meter_steps, [2, 4])) or np.mean(meter_steps == 4) < .8:
        return []
    mixed_meter = bool(np.any(meter_steps == 2))
    gaps = np.diff(beats)
    typical = float(np.median(gaps))
    if typical <= 0 or np.any(gaps <= 0):
        return []
    cuts = np.r_[0, np.flatnonzero(abs(gaps / typical - 1) > .1) + 1, len(beats)]
    left, right = max(zip(cuts[:-1], cuts[1:]), key=lambda pair: pair[1] - pair[0])
    if right - left < 32:
        return []
    period, phase = np.polyfit(np.arange(right - left), beats[left:right], 1)
    for _ in range(4):
        indexes = np.rint((beats - phase) / period)
        consistent = abs(beats - (phase + indexes * period)) < .12 * period
        if np.count_nonzero(consistent) < 32:
            return []
        period, phase = np.polyfit(indexes[consistent], beats[consistent], 1)
    # A long bad passage can lower this global vote even when the clock was
    # measured over hundreds of uninterrupted beats. Let local audio checks
    # decide its bounded repairs instead of discarding them all here.
    if np.mean(consistent) < .7:
        return []
    # Verify the meter from adjacent measured bar heads. An absolute phase
    # vote would reject a missing-beat failure halfway through a track because
    # all subsequent detected bar numbers can be shifted by that failure.
    bar_indexes = np.rint((downbeats - phase) / period).astype(int)
    on_grid = abs(downbeats - (phase + bar_indexes * period)) < .08 * period
    bar_steps = np.diff(bar_indexes)
    if np.mean((bar_steps > 0) & (bar_steps % 4 == 0)) < .8:
        return []
    anchors = downbeats[on_grid]
    candidates = []
    for start, end in zip(anchors[:-1], anchors[1:]):
        count = int(round((end - start) / period))
        # Keep a long gap separate from an earlier repair, but still test it
        # against the source in bounded windows. A length cutoff here hid a
        # sustained 3:2 tracking alias even though both flanks were stable.
        inner = beats[(beats >= start - .001) & (beats <= end + .001)]
        expected = np.linspace(start, end, count + 1)
        if (len(inner) == len(expected)
                and np.max(abs(inner - expected)) < .12 * period
                and np.max(abs(np.diff(inner) / period - 1)) < .1):
            continue
        # Verify bounded groups independently. A later unsupported passage
        # must not veto many earlier bars whose audio clearly supports repair.
        if (candidates and abs(candidates[-1][1] - start) < .001
                and end - candidates[-1][0] <= 48 * period):
            candidates[-1] = (candidates[-1][0], end)
        else:
            candidates.append((start, end))
    # Downbeat labels can themselves jump to a half-beat phase during a fill.
    # Also bracket failures using runs of *beats* that stay on the long clock;
    # otherwise a bad downbeat phase hides a source-verifiable gap entirely.
    beat_indexes = np.rint((beats - phase) / period)
    beat_on_grid = abs(beats - (phase + beat_indexes * period)) < .08 * period
    trusted_links = (beat_on_grid[:-1] & beat_on_grid[1:]
                     & (abs(gaps / period - 1) < .1))
    changes = np.diff(np.r_[False, trusted_links, False].astype(int))
    stable_runs = [(int(left), int(right)) for left, right in zip(
        np.flatnonzero(changes == 1), np.flatnonzero(changes == -1)) if right - left >= 6]
    for (_, before_end), (after_start, _) in zip(stable_runs[:-1], stable_runs[1:]):
        start, end = float(beats[before_end]), float(beats[after_start])
        count = int(round((end - start) / period))
        if not 4 <= count <= 48 or any(start < old_end and end > old_start
                                        for old_start, old_end in candidates):
            continue
        candidates.append((start, end))
    verified = []
    for start, end in candidates:
        count = int(round((end - start) / period))
        fitted = (end - start) / count
        if abs(fitted / period - 1) > .015:
            continue
        inner = beats[(beats >= start - .001) & (beats <= end + .001)]
        ratios = np.diff(inner) / fitted
        octave_sparse = (len(ratios) >= 8
                         and np.mean(abs(ratios - 2) < .08) >= .9)
        if octave_sparse:
            # A detector can keep the numeric tempo while returning every
            # other beat for long passages. Only fill that octave gap when
            # strong source attacks consistently prefer the established
            # full-rate grid over the detected half-rate grid. A genuine
            # half-time passage keeps its strong attacks near `inner` and is
            # therefore rejected by the old-vs-new comparison.
            supported = True
            window_starts = np.arange(start, max(start, end - 16 * fitted), 16 * fitted).tolist()
            window_starts.append(max(start, end - 16 * fitted))
            for window_start in window_starts:
                window_end = min(end, window_start + 16 * fitted)
                attacks = _attacks(audio, window_start, window_end, .1, fitted)
                if len(attacks) < 6:
                    supported = False
                    break
                times, strengths = np.asarray(attacks).T
                old_distance = np.min(abs(times[:, None] - inner[None, :]), axis=1) / fitted
                positions = (times - start) / fitted
                new_distance = abs(positions - np.rint(positions))
                old_fit = float(np.average(old_distance, weights=strengths))
                new_fit = float(np.average(new_distance, weights=strengths))
                if old_fit < .35 or new_fit > .34 or old_fit - new_fit < .1:
                    supported = False
                    break
            if supported:
                verified.append({"start": float(start), "end": float(end), "intervals": count,
                                 "rebuild_downbeats": bool(count % 4) and not mixed_meter,
                                 **({"preserve_end_downbeat": True} if mixed_meter else {})})
                continue
        # Half-time beat tracking can place audible attacks on sixteenths.
        # Keep the same fractional tolerance at either rhythmic resolution.
        for subdivisions in (2, 4):
            # Test every four-bar window, including the final window. Strong audio
            # support elsewhere must not conceal an actual local tempo change.
            supported = True
            evidence_gain = []
            window_starts = np.arange(start, max(start, end - 16 * fitted), 16 * fitted).tolist()
            window_starts.append(max(start, end - 16 * fitted))
            for window_start in window_starts:
                window_end = min(end, window_start + 16 * fitted)
                attacks = _attacks(audio, window_start, window_end, .1, fitted * 2 / subdivisions)
                if len(attacks) < min(6, max(3, count - 1)):
                    supported = False
                    break
                times, strengths = np.asarray(attacks).T
                positions = (times - start) / fitted
                original = beats[(beats >= start - period) & (beats <= end + period)]
                old_distance = np.min(abs(times[:, None] - original[None, :]), axis=1) / fitted
                new_distance = abs(positions - np.rint(positions))
                # Windows packages Python 3.10, which cannot unpack inside a
                # subscription (np.r_[...]). Concatenation keeps the same grid.
                original_subdivisions = np.sort(np.concatenate([original, *[
                    original[:-1] + np.diff(original) * i / subdivisions for i in range(1, subdivisions)]]))
                old_subdivision_distance = np.min(
                    abs(times[:, None] - original_subdivisions[None, :]), axis=1) / fitted
                new_subdivision_distance = abs(positions * subdivisions - np.rint(positions * subdivisions)) / subdivisions
                # Require improved audio alignment, not just a plausible constant
                # clock. Quarter-note evidence detects missed attacks; subdivision
                # evidence distinguishes syncopation from a genuinely changing pulse.
                evidence_gain.append([
                    float(np.average(np.minimum(old_distance, .25) - np.minimum(new_distance, .25),
                                     weights=strengths)),
                    float(np.average((old_subdivision_distance - new_subdivision_distance) * subdivisions / 2, weights=strengths)),
                ])
                aligned = abs(positions * subdivisions - np.rint(positions * subdivisions)) < .24
                quarter_support = np.average(new_distance < .12, weights=strengths)
                if (np.mean(aligned) < .6 or np.average(aligned, weights=strengths) < .7
                        or quarter_support < .2):
                    supported = False
                    break
            # Unaffected bars can dilute the gain. Require a measurable local
            # improvement without worsening the average alignment of the span.
            gains = np.asarray(evidence_gain)
            if (supported and np.any((np.mean(gains, axis=0) > 0)
                                     & (np.max(gains, axis=0) > .02))):
                verified.append({"start": float(start), "end": float(end), "intervals": count,
                                 "rebuild_downbeats": bool(count % 4) and not mixed_meter,
                                 **({"preserve_end_downbeat": True} if mixed_meter else {})})
                break
        else:
            # A short syncopated fill / rest can make absolute onset alignment
            # weak even though the proposed clock beats the detector's drift.
            # Only use this continuity prior with a near-unanimous track clock,
            # stable phase on BOTH sides, and no decisive contrary audio evidence.
            if not 4 <= count <= 48:
                continue
            before = beats[(beats < start) & (beats >= start - 8 * period)]
            after = beats[(beats > end) & (beats <= end + 8 * period)]
            if min(len(before), len(after)) < 6:
                continue
            if any(np.max(abs(np.diff(flank) / fitted - 1)) > .1 for flank in (before, after)):
                continue
            attacks = _attacks(audio, start, end, .1, fitted)
            if len(attacks) < 6:
                continue
            times, strengths = np.asarray(attacks).T
            original = beats[(beats >= start - period) & (beats <= end + period)]
            old_sub = np.sort(np.r_[original, (original[:-1] + original[1:]) / 2])
            old_error = np.min(abs(times[:, None] - old_sub[None, :]), axis=1) / fitted
            positions = (times - start) / fitted
            new_error = abs(positions * 2 - np.rint(positions * 2)) / 2
            gain = float(np.average(old_error - new_error, weights=strengths))
            # Decisive conflicting audio (including a genuine local tempo change) must
            # still win over the continuity prior. Do not fill unsupported silence.
            ratios = np.diff(original) / fitted
            drift = ratios[abs(ratios - 1) > .12]
            aliases = np.asarray([2/3, 3/4, 4/3, 3/2])
            # Measure jitter as a fraction of each rhythmic ratio. A fixed
            # absolute tolerance rejects the same audible 3:2 pattern when
            # model times move by only a few milliseconds on reanalysis.
            rhythmic_alias = (len(drift) >= 4 and np.mean(np.min(
                abs(drift[:, None] / aliases[None, :] - 1), axis=1) < .08) >= .8)
            old_fit = float(np.average(old_error, weights=strengths))
            new_fit = float(np.average(new_error, weights=strengths))
            # Around an eighth-note lattice, uninformative onset phase has
            # expected distance 1/8 beat. When neither fit is decisive and the
            # detector follows a rhythmic subdivision, retain the long clock.
            # A clearly audible changed pulse fits the old grid much better and
            # is excluded even when its tempo ratio happens to be rational.
            ambiguous_alias = rhythmic_alias and old_fit > .08 and new_fit < .13 and gain > -.04
            # The alias itself lowers the global on-grid vote. Permit that
            # lower vote only when both flanks keep the old clock and source
            # attacks favor its subdivisions over the drifting detections.
            phase_supported_alias = False
            if rhythmic_alias:
                # Dense eighth-note attacks can fit both the detector's
                # subdivisions and the established clock. In that case,
                # compare bounded windows with the *measured* clock instead
                # of requiring an improvement over an already dense grid.
                phase_supported_alias = True
                window_starts = np.arange(start, max(start, end - 16 * fitted),
                                          16 * fitted).tolist()
                window_starts.append(max(start, end - 16 * fitted))
                for window_start in window_starts:
                    window_end = min(end, window_start + 16 * fitted)
                    window_attacks = _attacks(audio, window_start, window_end, .1, fitted)
                    if len(window_attacks) < 6:
                        phase_supported_alias = False
                        break
                    window_times, window_strengths = np.asarray(window_attacks).T
                    window_positions = (window_times - start) / fitted
                    eighth_distance = abs(window_positions * 2 - np.rint(window_positions * 2)) / 2
                    quarter_distance = abs(window_positions - np.rint(window_positions))
                    detected_window = beats[(beats >= window_start - fitted)
                                            & (beats <= window_end + fitted)]
                    detected_distance = np.min(
                        abs(window_times[:, None] - detected_window[None, :]), axis=1) / fitted
                    # A real faster pulse can also land on the old eighth
                    # lattice. If its detected beats already explain most
                    # salient attacks, retain that tempo change.
                    if (np.average(eighth_distance < .12, weights=window_strengths) < .8
                            or np.average(quarter_distance < .12, weights=window_strengths) < .2
                            or np.average(detected_distance < .12, weights=window_strengths) >= .7):
                        phase_supported_alias = False
                        break
            if ((np.mean(consistent) >= .95 and count <= 32
                 and gain > .02 and np.average(new_error < .12, weights=strengths) > .4)
                    or (np.mean(consistent) >= .9 and ambiguous_alias and gain > .02)
                    or phase_supported_alias):
                verified.append({"start": float(start), "end": float(end), "intervals": count,
                                 "preserve_end_downbeat": True})
    return verified


def _unmetered_tail(audio: sf.SoundFile, data: dict) -> dict | None:
    """Stop a drifting terminal tracker after an established clock loses audio support."""
    beats = np.asarray(data.get("beats") or [], dtype=float)
    if len(beats) < 96:
        return None
    gaps = np.diff(beats)
    period = float(np.median(gaps))
    if period <= 0 or np.any(gaps <= 0):
        return None
    regular = abs(gaps / period - 1) < .1
    cuts = np.r_[0, np.flatnonzero(~regular) + 1, len(gaps)]
    runs = [(int(left), int(right)) for left, right in zip(cuts[:-1], cuts[1:])
            if right - left >= 64]
    if not runs:
        return None
    left, right = runs[-1]
    tail = gaps[right:]
    # A short terminal half-time tracker can remain regular while following
    # an unrelated ringing chord. Count elapsed pulses, not just detections:
    # eight half-time detections already cover sixteen old-clock pulses.
    half_alias = len(tail) >= 6 and np.all(abs(tail / period - 2) < .25)
    if not half_alias and (right >= len(gaps) - 16
                           or beats[-1] - beats[right] < 16 * period
                           or len(tail) < 12 or np.std(tail) / np.mean(tail) < .08):
        return None
    period, _ = np.polyfit(np.arange(left, right), beats[left:right], 1)
    if abs(period / float(np.median(gaps[left:right])) - 1) > .02:
        return None
    # The detector has lost its long, stable clock. Check whether attacks in
    # the source still support the *newly detected* beats. A real ritardando
    # can be irregular yet accurately tracked; a free ending need not have
    # strong old-phase accents just before it (half-time drums are common).
    window = 12 * period
    anchor = float(beats[right - 1])
    if half_alias:
        if beats[-1] - anchor < 12 * period:
            return None
        window = min(window, (beats[-1] - anchor) / 2)
    fits = []
    old_clock_fits = []
    for start in (anchor if half_alias else anchor + window,
                  (anchor + beats[-1] - window) / 2,
                  beats[-1] - window):
        end = min(start + window, beats[-1])
        detected = beats[(beats >= start) & (beats <= end)]
        attacks = _attacks(audio, start, end, .1, period)
        if len(detected) < 4 or len(attacks) < 4:
            return None
        times, strengths = np.asarray(attacks).T
        distance = np.min(abs(times[:, None] - detected[None, :]), axis=1) / period
        fits.append(float(np.average(distance < .12, weights=strengths)))
        positions = (times - anchor) / period
        old_clock_fits.append(float(np.average(abs(positions - np.rint(positions)) < .12,
                                              weights=strengths)))
    # One short window can coincide with a fill by chance. Require weak
    # support across most of the ending, while retaining a tail that has even
    # one clearly supported passage (a real ritardando or return to meter).
    if np.median(fits) >= .55 or max(fits) >= .85:
        return None
    # Actual quarter-note music can also make a half-time tracker score only
    # 50%. Its strong old-phase attacks authorize recovery, not truncation.
    if half_alias and max(old_clock_fits) >= .85:
        return None
    diagnostic = {"start": round(anchor, 3), "lastBeat": round(anchor, 3),
                  "detectedAttackFit": round(float(np.median(fits)), 3),
                  "strongestWindowFit": round(float(max(fits)), 3)}
    if half_alias:
        diagnostic.update(trackingAlias=True,
                          oldClockAttackFit=round(float(np.median(old_clock_fits)), 3))
    return diagnostic


def refine_timing_from_audio(data: dict, audio_path: Path) -> dict:
    """Repair source-supported drift or short ambiguous aliases of a stable pulse."""
    with sf.SoundFile(audio_path) as audio:
        data, leading_resolution = _resolve_leading_half_time(audio, data)
        leading_half_time = ({key: value for key, value in leading_resolution.items() if key != "factor"}
                             if leading_resolution and leading_resolution["factor"] == 2 else None)
        dominant_spans = _dominant_grid_spans(audio, data)
        if leading_resolution and not leading_half_time:
            # The local intro decision also constrains the older global-clock
            # repair: dense hats must not bypass an established slow backbeat.
            dominant_spans = [span for span in dominant_spans if span["start"] >= leading_resolution["end"]]
        if dominant_spans:
            data = _apply_verified_grid(data, {"spans": dominant_spans})
        intro = _missing_intro(audio, data)
        if intro is None and data.get("tempoMode") == "variable":
            intro = _missing_sparse_bass_intro(audio, audio_path, data)
        outro = _missing_outro(audio, data)
        if outro is None and data.get("tempoMode") == "variable":
            outro = _missing_fill_outro(audio, data)
        spans = list(dominant_spans)
        for start, end, period in _candidate_spans(data):
            spans.extend(_audio_supported_spans(audio, start, end, period))
        correction = {"spans": spans}
        if intro:
            correction["intro"] = intro
        if outro:
            correction["outro"] = outro
        adjusted = _apply_verified_grid(data, correction) if correction != {"spans": []} else data
        if leading_half_time:
            correction["leadingHalfTime"] = leading_half_time
        unmetered = _unmetered_tail(audio, adjusted)
    if not intro and not outro and not spans and not unmetered and not leading_half_time:
        return data
    if unmetered:
        correction["unmeteredTail"] = unmetered
        anchor = unmetered["lastBeat"]
        heads = [beat for beat in adjusted["downbeats"] if beat <= anchor]
        adjusted = {**adjusted, "beats": [beat for beat in adjusted["beats"] if beat <= anchor],
                    "downbeats": heads, "total_bars": len(heads)}
        for key in ("sections", "automaticSections"):
            if key in adjusted:
                adjusted[key] = bars_from_sections(adjusted[key], heads)
    adjusted["audioTimingRepair"] = {
        "version": 8 if leading_half_time else 7 if unmetered and unmetered.get("trackingAlias") else 5, **correction,
    }
    return adjusted
