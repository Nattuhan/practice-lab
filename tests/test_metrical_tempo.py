import json

import numpy as np
import pytest
import soundfile as sf
from scipy.signal import butter, sosfilt

from practice_lab.metrical_tempo import (
    _extend_local_pulse, _follow_audible_pulse, _restore_harmonic_bridge,
    _restore_interrupted_fast_pulse, find_beat_phase_conflicts,
    resolve_local_half_time, resolve_tempo_octave,
)


def write_drums(path, period, offset, count=192, *, hats=True, snare_first=False,
                inverted=False, four_on_floor=False, change_at=None, only_hats=False,
                kick_frequency=65, snare_frequency=220, slow_windows=(),
                ambiguous_windows=()):
    rate = 8000
    rng = np.random.default_rng(812)
    duration = offset + count * period
    samples = np.zeros(round(duration * rate), dtype=np.float32)
    t = np.arange(round(.16 * rate)) / rate
    kick = np.sin(2 * np.pi * kick_frequency * t) * np.exp(-t * 35)
    body = np.sin(2 * np.pi * snare_frequency * t) * np.exp(-t * 28)
    noise = sosfilt(butter(3, [450, 1800], 'bandpass', fs=rate, output='sos'), rng.normal(size=len(t)))
    snare = .5 * body + noise * np.exp(-t * 35)
    hat = sosfilt(butter(3, [2900, 3700], 'bandpass', fs=rate, output='sos'), rng.normal(size=len(t)))
    hat *= np.exp(-t * 85) * .35

    def add(time, sound):
        first = round(time * rate)
        last = min(len(samples), first + len(sound))
        samples[first:last] += sound[:last - first]

    for i in range(count):
        time = offset + i * period
        window = i // 32
        if not only_hats and window not in ambiguous_windows:
            is_snare = (i + int(snare_first)) % 2 != 0
            if (change_at is not None and i >= change_at) or window in slow_windows:
                # The second region really has the slower kick/snare pattern.
                is_snare = (i // 2 + int(snare_first)) % 2 != 0
                if i % 2 == 0:
                    add(time, snare if is_snare else kick)
            else:
                add(time, snare if is_snare else kick)
                if four_on_floor and is_snare:
                    add(time, kick)
        if hats:
            for fraction in (0, .25, .5, .75):
                add(time + fraction * period, hat)
    if inverted:
        samples = np.column_stack([samples, -samples])
    sf.write(path, samples, rate, subtype='FLOAT')
    return duration


def detected_grid(period, offset, count=96):
    beats = np.round(offset + np.arange(count) * period, 3).tolist()
    sections = [dict(label='verse', start_time=offset, end_time=beats[-1])]
    return dict(bpm=60 / period, beats=beats, downbeats=beats[::4], total_bars=len(beats[::4]),
                duration=beats[-1] + period, sections=sections, automaticSections=sections)


@pytest.mark.parametrize('period,offset', [(.30, .17), (.42, 1.02)])
@pytest.mark.parametrize('fast_windows', [0, 2, 3])
def test_repairs_local_half_time_only_with_sustained_backbeat(tmp_path, period, offset, fast_windows):
    audio = tmp_path / 'mixed-variable-tempo.wav'
    slow_windows = {0, *range(1 + fast_windows, 5)}
    write_drums(audio, period, offset, count=193, slow_windows=slow_windows)
    original = detected_grid(2 * period, offset, count=81)
    fast = detected_grid(period, offset + 160 * period, count=33)
    original['beats'].extend(fast['beats'][1:])
    original['downbeats'].extend(fast['downbeats'][1:])
    original['duration'] = fast['duration']
    original['total_bars'] = len(original['downbeats'])

    result = resolve_local_half_time(original, audio)

    if fast_windows == 3:
        start, end = original['beats'][16], original['beats'][64]
        assert result['localTempoOctaveResolution'] == [{'start': start, 'end': end}]
        selected = [beat for beat in result['beats'] if start <= beat <= end]
        np.testing.assert_allclose(selected, offset + np.arange(32, 129) * period, atol=.001)
        assert set(original['beats']) <= set(result['beats'])
        assert set(original['downbeats']) <= set(result['downbeats'])
        assert result['total_bars'] == original['total_bars'] + 12
        assert resolve_local_half_time(result, audio) == result
    else:
        assert result is original


@pytest.mark.parametrize(('confirm_with_audio', 'repeated_model_evidence'), [
    (False, True), (True, False), (True, True),
])
def test_local_phase_requires_repeated_audible_downbeats(tmp_path, confirm_with_audio, repeated_model_evidence):
    path = tmp_path / 'phase-evidence.wav'
    offset, period, rate, fps = .23, .30, 8000, 100
    beats = np.round(offset + np.arange(33) * period, 3).tolist()
    heads = beats[::4]
    old_heads = np.asarray(beats[::8])
    shifted = old_heads + np.array([0, -.13, -.14, -.15, 0])
    features = np.zeros(round((beats[-1] + 1) * fps))
    confidence = [.17, .11, .18] if repeated_model_evidence else [.11, .12, .11]
    features[np.rint(shifted * fps).astype(int)] = [.65, *confidence, .65]
    samples = np.zeros(round((beats[-1] + 1) * rate), dtype=np.float32)
    time = np.arange(round(.1 * rate)) / rate
    attack = np.sin(2 * np.pi * 90 * time) * np.exp(-time * 90)
    for beat in shifted if confirm_with_audio else old_heads:
        start = round(beat * rate)
        samples[start:start + len(attack)] = attack
    sf.write(path, samples, rate, subtype='FLOAT')

    data = {"beats": beats, "downbeats": heads, "total_bars": len(heads),
            "tempoOctaveResolution": {"method": "tempo_segments"},
            "localTempoOctaveResolution": [{"start": beats[0], "end": beats[-1]}]}
    result = resolve_local_half_time(data, path, {"beat": features, "downbeat": features}, fps)

    if confirm_with_audio and repeated_model_evidence:
        assert result["localTempoPhaseAnchors"] == [
            {"start": old_heads[0], "end": old_heads[-1],
             "downbeats": np.round(shifted[1:-1], 3).tolist()}]
        np.testing.assert_allclose(result["beats"][::8], shifted)
        assert result["downbeats"] == result["beats"][::4]
        assert data["beats"][::8] == old_heads.tolist()
    else:
        assert result is data
        np.testing.assert_array_equal(beats[::8], old_heads)


def test_local_pulse_extends_through_equal_accents_and_stops_at_slow_backbeat(tmp_path):
    period, offset = .36, .24
    path = tmp_path / 'mixed-pulse.wav'
    other = tmp_path / 'equal-accents.wav'
    write_drums(path, period, offset, count=129, slow_windows={0, 3})
    write_drums(other, period, offset, count=129, four_on_floor=True)
    audio, rate = sf.read(path)
    even, _ = sf.read(other)
    first, last = (round((offset + index * period) * rate) for index in (32, 64))
    audio[first:last] = even[first:last]
    sf.write(path, audio, rate, subtype='FLOAT')
    beats = offset + np.arange(65) * (2 * period)
    bars = np.arange(0, len(beats), 4)
    with sf.SoundFile(path) as source:
        assert _extend_local_pulse(source, beats, bars, 32, 48) == (16, 48)


@pytest.mark.parametrize('period', [.31, .43])
@pytest.mark.parametrize('faster_pitched_pulse', [False, True])
def test_harmonic_bridge_requires_pitched_recurrence_at_the_faster_pulse(tmp_path, period, faster_pitched_pulse):
    path = tmp_path / 'pitched-bridge.wav'
    offset, rate, fps = .24, 8000, 100
    right = round(offset + 24 * period, 3)
    old = np.round(np.linspace(offset, right, 17), 3).tolist()
    new = np.round(right + np.arange(9) * period, 3).tolist()
    beats = old[:-1] + new
    data = {"beats": beats, "downbeats": beats[::4], "total_bars": len(beats[::4]),
            "localTempoOctaveResolution": [{"start": right, "end": new[-1]}]}
    probability = np.zeros(round((new[-1] + 1) * fps))
    probability[np.rint(np.asarray([offset, right]) * fps).astype(int)] = .8
    activations = {"beat": probability, "downbeat": probability}
    samples = np.zeros(round((new[-1] + 1) * rate), dtype=np.float32)
    time = np.arange(round(.22 * rate)) / rate
    pluck = (np.sin(2 * np.pi * 197 * time) + .5 * np.sin(2 * np.pi * 591 * time)) * np.exp(-time * 15)
    vocal = .4 * np.sin(2 * np.pi * 467 * time) * np.exp(-((time - .09) / .045)**2)
    step = period if faster_pitched_pulse else 1.5 * period
    for index, beat in enumerate(np.arange(offset, right, step)):
        start = round(beat * rate)
        samples[start:start + len(pluck)] += pluck
        if index % 2:
            samples[start:start + len(vocal)] += vocal
    sf.write(path, samples, rate, subtype='FLOAT')

    result = _restore_harmonic_bridge(data, path, activations, fps)

    if faster_pitched_pulse:
        json.dumps(result)
        assert result['harmonicBeatBridge'] == {"start": offset, "end": right, "intervals": 24}
        np.testing.assert_allclose(result['beats'][:25], offset + np.arange(25) * period, atol=.001)
        assert result['beats'][24:] == new
    else:
        assert result is data


def test_promoted_pulse_keeps_a_confirmed_tempo_change(tmp_path):
    start, faster, slower, fps = .4, .29, .38, 100
    change = start + 24 * faster
    first = tmp_path / "fast.wav"
    second = tmp_path / "slow.wav"
    write_drums(first, faster, start, count=24, hats=False, four_on_floor=True)
    write_drums(second, slower, change, count=24, hats=False, four_on_floor=True)
    prefix, rate = sf.read(first)
    samples, _ = sf.read(second)
    samples[:len(prefix)] += prefix
    sf.write(second, samples, rate, subtype="FLOAT")
    beats = np.r_[start + np.arange(24) * faster, change + np.arange(24) * slower]
    detections = np.zeros(round((beats[-1] + 1) * fps))
    detections[np.rint(beats[::8] * fps).astype(int)] = .7
    data = {"beats": beats.tolist(), "downbeats": beats[::4].tolist(),
            "total_bars": len(beats[::4]), "tempoOctaveResolution": {"method": "tempo_segments"},
            "localTempoOctaveResolution": [{"start": beats[0], "end": beats[-1]}]}

    result = resolve_local_half_time(data, second, {"beat": detections, "downbeat": detections}, fps)

    assert result is data


@pytest.mark.parametrize("offsets", [(.045,) * 7, (.035, -.035, .035, -.035, .035, -.035, .035)])
def test_promoted_pulse_retunes_a_repeated_phase_bias(tmp_path, offsets):
    path = tmp_path / "fine-phase.wav"
    start, period, fps = .4, .32, 100
    write_drums(path, period, start, count=9, hats=False, four_on_floor=True)
    actual = start + np.arange(9) * period
    beats = actual - np.r_[0., offsets, 0.]
    detections = np.zeros(round((actual[-1] + 1) * fps))
    detections[np.rint(actual[[0, -1]] * fps).astype(int)] = .7
    data = {"beats": beats.tolist(), "downbeats": beats[::4].tolist(),
            "total_bars": len(beats[::4]), "tempoOctaveResolution": {"method": "tempo_segments"},
            "localTempoOctaveResolution": [{"start": beats[0], "end": beats[-1]}]}

    result = resolve_local_half_time(data, path, {"beat": detections, "downbeat": detections}, fps)

    if offsets[0] == offsets[1]:
        np.testing.assert_allclose(result["beats"], actual, atol=.018)
        assert result["downbeats"] == result["beats"][::4]
    else:
        assert result is data


@pytest.mark.parametrize("period", [.29, .41])
@pytest.mark.parametrize("extra_beat", [False, True])
def test_promoted_pulse_decodes_beat_count_from_audio(tmp_path, period, extra_beat):
    path = tmp_path / "promoted-pulse.wav"
    start, fps = .4, 100
    write_drums(path, period, start, count=41, hats=False, four_on_floor=True)
    source = start + np.arange(41) * period
    if extra_beat:
        compressed = np.linspace(source[8], source[11] + .4 * period, 5)[1:]
        beats = np.r_[source[:9], compressed, source[12:-1] + .4 * period, source[-1]]
    else:
        beats = source
    detections = np.zeros(round((source[-1] + 1) * fps))
    detections[round(start * fps)] = .7
    data = {"beats": beats.tolist(), "downbeats": beats[::4].tolist(),
            "total_bars": len(beats[::4]), "tempoOctaveResolution": {"method": "tempo_segments"},
            "localTempoOctaveResolution": [{"start": beats[0], "end": beats[-1]}]}

    result = resolve_local_half_time(data, path, {"beat": detections, "downbeat": detections}, fps)

    if extra_beat:
        np.testing.assert_allclose(result["beats"], source, atol=.025)
        assert result["downbeats"] == result["beats"][::4]
        assert result["total_bars"] == len(source[::4])
    else:
        assert result is data


@pytest.mark.parametrize('period', [.29, .41])
@pytest.mark.parametrize('fast_pulse_continues', [False, True])
def test_joins_fast_passages_only_with_intervening_bar_and_attack_evidence(tmp_path, period, fast_pulse_continues):
    path = tmp_path / "interrupted-fast-pulse.wav"
    offset, rate, fps = .24, 8000, 100
    actual = np.round(offset + np.arange(49) * period, 3)
    tracked = np.r_[actual[:8], actual[8:40:2], actual[40:]]
    heads = tracked[::4].tolist()
    data = {"beats": tracked.tolist(), "downbeats": heads, "total_bars": len(heads),
            "localTempoOctaveResolution": [{"start": actual[0], "end": actual[8]}]}
    probability = np.zeros(round((actual[-1] + 1) * fps))
    head_times = actual[::4] if fast_pulse_continues else tracked[::4]
    probability[np.rint(head_times * fps).astype(int)] = .75
    samples = np.zeros(round((actual[-1] + 1) * rate), dtype=np.float32)
    time = np.arange(round(.15 * rate)) / rate
    kick = np.sin(2 * np.pi * 65 * time) * np.exp(-time * 35)
    for beat in actual if fast_pulse_continues else tracked:
        start = round(beat * rate)
        samples[start:start + len(kick)] += kick
    sf.write(path, samples, rate, subtype="FLOAT")

    result = _restore_interrupted_fast_pulse(data, path, {"beat": probability, "downbeat": probability}, fps)

    if fast_pulse_continues:
        assert result["interruptedFastPulse"]["intervals"] == 32
        np.testing.assert_allclose(result["beats"], actual, atol=.006)
        assert set(result["downbeats"]) <= set(result["beats"])
    else:
        assert result is data


@pytest.mark.parametrize("audible", [False, True])
def test_follows_internal_beat_peaks_only_when_audio_confirms_them(audible):
    resolution = 100
    times = np.arange(700) / resolution
    knots = [1.64, 2.26, 2.89, 3.53, 4.12]
    frames = np.rint(np.asarray(knots) * resolution).astype(int)
    probability = np.zeros(len(times))
    probability[frames] = .55
    accents = np.zeros((3, len(times)))
    if audible:
        accents[:, frames] = 1
    beats, anchors = _follow_audible_pulse(1, 4.6, 12, times, accents, probability, resolution)
    assert (beats[0], beats[-1]) == (1, 4.6)
    if audible:
        assert anchors == knots
        np.testing.assert_array_equal(beats[2:-1:2], knots)
    else:
        assert anchors == []
        np.testing.assert_allclose(beats, 1 + np.arange(13) * .3)


@pytest.mark.parametrize("shifted", [False, True])
def test_phase_conflict_gate_requires_classifier_and_audio_agreement(tmp_path, shifted):
    path = tmp_path / "phase-conflict.wav"
    period, offset, fps = .32, .24, 100
    write_drums(path, period, offset, count=40, hats=False)
    probability = np.zeros(1500)
    probability[np.rint((offset + np.arange(40) * period) * fps).astype(int)] = .7
    beats = offset + np.arange(36) * period + (period / 2 if shifted else 0)
    result = find_beat_phase_conflicts({"beats": beats.tolist()}, path,
                                       {"beat": probability, "downbeat": probability}, fps)
    assert bool(result) == shifted


@pytest.mark.parametrize("intro_period,main_period", [(.40, .30), (.47, .34)])
def test_octave_promotion_preserves_other_tempo_runs(tmp_path, intro_period, main_period):
    path = tmp_path / "variable-speed.wav"
    intro_path, main_path, outro_path = (tmp_path / f"{part}.wav" for part in ("intro", "main", "outro"))
    offset = .24
    start = offset + 32 * intro_period
    end = start + 192 * main_period
    write_drums(intro_path, intro_period, offset, count=32)
    write_drums(main_path, main_period, start, count=192)
    write_drums(outro_path, intro_period, end, count=24)
    intro, rate = sf.read(intro_path)
    main, _ = sf.read(main_path)
    outro, _ = sf.read(outro_path)
    samples = outro.copy()
    samples[:len(main)] += main
    samples[:len(intro)] += intro
    sf.write(path, samples, rate, subtype="FLOAT")
    beats = np.round(np.r_[offset + np.arange(32) * intro_period,
                           start + np.arange(96) * (2 * main_period),
                           end + np.arange(24) * intro_period], 3).tolist()
    original = {"tempoMode": "variable", "bpm": 60 / (2 * main_period),
                "beats": beats, "downbeats": beats[::4], "total_bars": len(beats[::4])}

    result = resolve_tempo_octave(original, path)

    assert result["tempoOctaveResolution"]["method"] == "tempo_segments"
    assert result["beats"][:32] == beats[:32]
    assert result["beats"][-24:] == beats[-24:]
    np.testing.assert_allclose(result["beats"][32:-24], start + np.arange(192) * main_period, atol=.001)
    assert result["downbeats"][:8] == beats[:32:4]
    assert result["downbeats"][-6:] == beats[-24::4]


def add_pitched_pulses(path, period, offset, count, *, bass_on_every_pulse=True):
    samples, rate = sf.read(path, dtype='float32')
    t = np.arange(round(.35 * rate)) / rate
    bass = np.sin(2 * np.pi * 82 * t) * np.exp(-t * 10)
    chords = (.4 * np.sin(2 * np.pi * 660 * t)
              + .2 * np.sin(2 * np.pi * 990 * t)) * np.exp(-t * 10)
    for index in range(count):
        first = round((offset + index * period) * rate)
        last = min(len(samples), first + len(t))
        pulse = chords + (bass if bass_on_every_pulse or index % 2 == 0 else 0)
        samples[first:last] += pulse[:last - first]
    sf.write(path, samples, rate, subtype='FLOAT')


@pytest.mark.parametrize('period,offset', [(.55, .13), (.375, 1.27), (.29, 2.13)])
@pytest.mark.parametrize('inverted', [False, True])
def test_recognizes_half_time_from_alternating_drum_accents(tmp_path, period, offset, inverted):
    audio = tmp_path / 'arbitrary-recording.wav'
    write_drums(audio, period, offset, inverted=inverted)
    original = detected_grid(period * 2, offset)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(original['bpm'] * 2, 1)
    assert len(result['beats']) == 191
    assert np.max(abs(np.asarray(result['beats']) - (offset + np.arange(191) * period))) < .0011
    assert result['total_bars'] == len(result['downbeats']) == 48
    assert result['sections'][0]['bar_count'] == 48
    assert result['automaticSections'] == result['sections']
    assert resolve_tempo_octave(result, audio) == result


@pytest.mark.parametrize('period', [.8, .63, .45])
@pytest.mark.parametrize('case', ['backbeat', 'four_on_floor', 'only_hats', 'silence'])
def test_keeps_real_slow_tempos_even_with_dense_hats(tmp_path, period, case):
    audio = tmp_path / 'slow-recording.wav'
    if case == 'silence':
        sf.write(audio, np.zeros(round(100 * period * 8000)), 8000)
    else:
        write_drums(audio, period, .17, count=96, four_on_floor=case == 'four_on_floor',
                    only_hats=case == 'only_hats')
    original = detected_grid(period, .17)
    assert resolve_tempo_octave(original, audio) is original


def test_keeps_uncertain_tempo_when_passages_disagree(tmp_path):
    audio = tmp_path / 'mixed-feel.wav'
    write_drums(audio, .32, .17, count=192, change_at=64)
    original = detected_grid(.64, .17)
    assert resolve_tempo_octave(original, audio) is original


@pytest.mark.parametrize('period,offset,slow_windows', [
    (.375, .17, {2, 4, 6, 8}), (.32, 1.13, {2, 6}),
])
def test_promotes_pitched_fast_pulse_despite_half_time_drums(tmp_path, period, offset, slow_windows):
    audio = tmp_path / 'pitched-fast-pulse.wav'
    write_drums(audio, period, offset, count=320, slow_windows=slow_windows,
                ambiguous_windows=set(range(10)) - slow_windows)
    add_pitched_pulses(audio, period, offset, 320)
    original = detected_grid(period * 2, offset, count=160)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(60 / period, 1)
    assert result['tempoOctaveResolution']['method'] == 'bass_and_harmonic_subdivision'
    assert len(result['beats']) == 319


def test_keeps_slow_pulse_with_guitar_eighths_and_slow_bass(tmp_path):
    audio = tmp_path / 'slow-pulse-with-guitar-eighths.wav'
    write_drums(audio, .75, .29, count=160)
    add_pitched_pulses(audio, .375, .29, 320, bass_on_every_pulse=False)
    original = detected_grid(.75, .29, count=160)
    assert resolve_tempo_octave(original, audio) is original


@pytest.mark.parametrize('period,offset,count', [(.29, .13, 33), (.375, 1.27, 38), (.55, 2.13, 64)])
def test_short_excerpts_resolve_repeated_backbeats(tmp_path, period, offset, count):
    audio = tmp_path / 'short-backbeats.wav'
    write_drums(audio, period, offset, count=count * 2)
    original = detected_grid(period * 2, offset, count=count)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(60 / period, 1)
    assert len(result['beats']) == count * 2 - 1
    assert result['tempoOctaveResolution']['windowIntervals'] == 8
    assert result['tempoOctaveResolution']['eligibleWindows'] >= 4
    assert resolve_tempo_octave(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.31, .17), (.41, 1.13), (.53, .29)])
def test_short_pitched_pulse_can_be_supported_after_a_sparse_opening(tmp_path, period, offset):
    audio = tmp_path / 'short-pitched.wav'
    write_drums(audio, period, offset, count=76, only_hats=True)
    add_pitched_pulses(audio, period, offset, 76)
    samples, rate = sf.read(audio, dtype='float32')
    # Only three of four independent windows carry evidence. The span of
    # their complete passages still covers most of the excerpt.
    samples[:round((offset + 16 * period) * rate)] = 0
    sf.write(audio, samples, rate, subtype='FLOAT')
    original = detected_grid(period * 2, offset, count=38)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(60 / period, 1)
    assert result['tempoOctaveResolution']['method'] == 'bass_and_harmonic_subdivision'
    assert result['tempoOctaveResolution']['subdivisionVotes'] == 3


@pytest.mark.parametrize('case', ['backbeat', 'four_on_floor', 'only_hats', 'guitar_eighths', 'silence'])
@pytest.mark.parametrize('mode', ['constant', 'variable'])
def test_short_excerpts_keep_real_slow_pulses_and_ambiguous_subdivisions(tmp_path, case, mode):
    audio = tmp_path / 'short-slow.wav'
    period, offset = .79, .23
    write_drums(audio, period, offset, count=38, four_on_floor=case == 'four_on_floor',
                only_hats=case in {'only_hats', 'silence'})
    if case == 'guitar_eighths':
        add_pitched_pulses(audio, period / 2, offset, 76, bass_on_every_pulse=False)
    if case == 'silence':
        samples, rate = sf.read(audio)
        sf.write(audio, np.zeros_like(samples), rate)
    original = detected_grid(period, offset, count=38)
    original['tempoMode'] = mode
    assert resolve_tempo_octave(original, audio) is original


def test_excerpt_with_fewer_than_four_independent_passages_stays_unresolved(tmp_path):
    audio = tmp_path / 'too-short.wav'
    write_drums(audio, .37, .17, count=64)
    original = detected_grid(.74, .17, count=32)
    assert resolve_tempo_octave(original, audio) is original


@pytest.mark.parametrize('period,offset', [(.29, .17), (.41, 1.13), (.53, .29)])
def test_constant_clock_is_used_to_compare_audio_despite_local_tracker_drift(tmp_path, period, offset):
    audio = tmp_path / 'tracker-drift.wav'
    write_drums(audio, period, offset, count=76)
    original = detected_grid(period * 2, offset, count=38)
    original['beats'][18:26] = [beat + .5 * period for beat in original['beats'][18:26]]
    original['downbeats'] = original['beats'][::4]
    # Variable timing cannot assume this is drift instead of an actual change.
    assert resolve_tempo_octave(original, audio) is original
    original['tempoMode'] = 'constant'
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(60 / period, 1)
    assert np.max(abs(np.asarray(result['beats']) - (offset + np.arange(75) * period))) < .002


@pytest.mark.parametrize('period', [.27, .33, .48])
def test_promotes_majority_clock_despite_distributed_half_time_breakdowns(tmp_path, period):
    audio = tmp_path / f'half-time-breakdowns-{period}.wav'
    fast_windows = {0, 1, 3, 4, 6, 8, 10, 12, 15, 18}
    slow_windows = {2, 7, 13, 16}
    ambiguous_windows = set(range(19)) - fast_windows - slow_windows
    write_drums(audio, period, .17, count=19 * 32 + 2,
                slow_windows=slow_windows, ambiguous_windows=ambiguous_windows)
    original = detected_grid(period * 2, .17, count=19 * 16 + 1)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == round(original['bpm'] * 2, 1)
    assert result['tempoOctaveResolution']['version'] == 3
    assert result['tempoOctaveResolution']['fasterVotes'] >= 10
    assert result['tempoOctaveResolution']['originalVotes'] >= 4


def test_backbeat_phase_is_inferred_when_detector_follows_snare(tmp_path):
    audio = tmp_path / 'snare-phase.wav'
    write_drums(audio, .32, .17, snare_first=True)
    original = detected_grid(.64, .17)
    result = resolve_tempo_octave(original, audio)
    assert result['bpm'] == 187.5
    assert result['tempoOctaveResolution']['kickParity'] == 1
    assert result['downbeats'][0] == .49


def test_keeps_mixed_meter(tmp_path):
    audio = tmp_path / 'mixed-meter.wav'
    write_drums(audio, .32, .17)
    original = detected_grid(.64, .17)
    original['downbeats'][2] = original['beats'][7]
    assert resolve_tempo_octave(original, audio) is original


@pytest.mark.parametrize('count', [38, 96])
def test_fresh_analysis_entry_resolves_octave_without_saved_song_data(tmp_path, monkeypatch, capsys, count):
    import importlib.util
    import json
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    audio = tmp_path / 'new-input.wav'
    write_drums(audio, .375, .17, count=count * 2)
    detected = detected_grid(.75, .17, count=count)
    model_result = SimpleNamespace(path=audio, bpm=80, beats=detected['beats'],
                                   downbeats=detected['downbeats'], segments=[])
    monkeypatch.setitem(sys.modules, 'allin1fix', SimpleNamespace(analyze=lambda *args, **kwargs: model_result))
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False))))
    spec = importlib.util.spec_from_file_location('octave_entry_test', Path(__file__).resolve().parents[1] / 'scripts/analyze_audio.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for _ in range(2):
        assert module.main([str(audio), '--device', 'cpu']) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['bpm'] == 160
        assert len(result['beats']) == count * 2 - 1
        assert result['tempoOctaveResolution']['fromBpm'] == 80


def test_keeps_tempo_when_long_passages_support_opposite_levels(tmp_path):
    audio = tmp_path / 'opposing-passages.wav'
    write_drums(audio, .32, .17, count=384, change_at=192)
    original = detected_grid(.64, .17, count=192)
    assert resolve_tempo_octave(original, audio) is original


@pytest.mark.parametrize('kick,snare', [(48, 170), (95, 310), (65, 390)])
@pytest.mark.parametrize('half_time', [False, True])
def test_decision_survives_different_drum_tunings(tmp_path, kick, snare, half_time):
    audio = tmp_path / 'different-drums.wav'
    period = .38 if half_time else .76
    write_drums(audio, period, .29, count=192 if half_time else 96,
                kick_frequency=kick, snare_frequency=snare)
    original = detected_grid(.76, .29)
    result = resolve_tempo_octave(original, audio)
    if half_time:
        assert result['bpm'] == round(original['bpm'] * 2, 1)
    else:
        assert result is original

@pytest.mark.parametrize('period,offset', [(.28, .17), (.36, 1.13), (.47, .29)])
def test_octave_promotion_preserves_short_bar_after_audio_verified_repair(tmp_path, period, offset):
    from practice_lab.audio_timing import refine_timing_from_audio

    audio = tmp_path / 'short-bar.wav'
    write_drums(audio, period, offset, count=514)
    actual = offset + np.arange(257) * period * 2
    # The detector stretches four slow intervals over five. Its next measured
    # bar head remains correct; this is 4 + 4 + 2 beats at the true tempo.
    detected = np.r_[actual[:64], np.linspace(actual[64], actual[69], 5)[:-1], actual[69:]]
    beats = np.round(detected, 3).tolist()
    raw = dict(bpm=30 / period, beats=beats, downbeats=beats[::4],
               duration=float(actual[-1]), sections=[])
    repaired = refine_timing_from_audio(raw, audio)
    result = resolve_tempo_octave(repaired, audio)
    assert result['bpm'] == round(60 / period, 1)
    heads = np.asarray(result['downbeats'])
    end = round(float(actual[69]), 3)
    index = int(np.argmin(abs(heads - end)))
    assert abs(heads[index] - end) < .002
    assert abs(heads[index] - heads[index - 1] - 2 * period) < .002
    assert np.max(abs(np.diff(heads[index:]) - 4 * period)) < .002
    assert resolve_tempo_octave(result, audio) is result


def test_entry_uses_app_logic_when_runtime_has_preloaded_old_package(tmp_path, monkeypatch):
    import inspect
    import runpy
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    import practice_lab

    root = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(practice_lab, '__path__', [str(tmp_path / 'old-runtime')])
    monkeypatch.setitem(sys.modules, 'practice_lab.metrical_tempo',
                        SimpleNamespace(resolve_tempo_octave=lambda data, audio: data))
    monkeypatch.setitem(sys.modules, 'allin1fix', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace())
    entry = runpy.run_path(str(root / 'scripts/analyze_audio.py'), run_name='test_entry')
    for name, filename in [('normalize_tempo_grid', 'timing.py'),
                           ('refine_timing_from_audio', 'audio_timing.py'),
                           ('resolve_tempo_octave', 'metrical_tempo.py')]:
        assert Path(inspect.getfile(entry[name])) == root / 'practice_lab' / filename
