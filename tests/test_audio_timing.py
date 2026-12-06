from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from practice_lab.audio_timing import refine_timing_from_audio


def write_attacks(path, times, duration, *, inverted_stereo=False):
    rate = 8000
    audio = np.zeros(round(duration * rate))
    t = np.arange(round(.065 * rate)) / rate
    pulse = .7 * np.sin(2 * np.pi * 870 * t) * np.exp(-t * 65)
    for time in times:
        i = round(time * rate)
        if i < 0 or i + len(pulse) > len(audio):
            continue
        audio[i:i + len(pulse)] += pulse
    if inverted_stereo:
        audio = np.column_stack([audio, -audio])
    sf.write(path, audio, rate, subtype='FLOAT')


def drifting_detection(period, offset):
    start = offset + 16 * period
    end = start + 32 * period
    downbeats = ([offset + i * 4 * period for i in range(4)]
                 + np.linspace(start, end, 8).tolist()
                 + [end + i * 4 * period for i in range(1, 9)])
    beats = [round(left + (right - left) * i / 4, 3)
             for left, right in zip(downbeats, downbeats[1:]) for i in range(4)]
    beats.append(round(downbeats[-1], 3))
    return dict(bpm=60 / period, beats=beats, downbeats=[round(b, 3) for b in downbeats],
                duration=beats[-1] + period, sections=[dict(start_time=0, end_time=beats[-1])]), start, end


@pytest.mark.parametrize('period,offset', [(.31, .11), (.5, .17), (.7, .23)])
@pytest.mark.parametrize('offbeat', [3.5, 4.5])
def test_corrects_audio_supported_syncopation_at_different_tempos_and_positions(tmp_path, period, offset, offbeat):
    data, start, end = drifting_detection(period, offset)
    attacks = [start + (i // 2 * 8 + (offbeat if i % 2 else 0)) * period for i in range(9)]
    audio = tmp_path / 'unrelated-name.wav'
    write_attacks(audio, attacks, data['duration'], inverted_stereo=True)
    result = refine_timing_from_audio(data, audio)
    fixed = [beat for beat in result['beats'] if round(start, 3) <= beat <= round(end, 3)]
    assert len(fixed) == 33
    assert max(abs((b - a) - period) for a, b in zip(fixed, fixed[1:])) < .006
    assert 'audioTimingRepair' in result
    assert 'timingCorrection' not in result
    assert [b for b in result['beats'] if b < start or b > end] == [b for b in data['beats'] if b < start or b > end]
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('case', ['real_tempo_change', 'silence', 'unrelated_attacks'])
def test_keeps_genuine_tempo_change_or_unsupported_span(tmp_path, case):
    data, start, end = drifting_detection(.5, .17)
    if case == 'real_tempo_change':
        attacks = [b for b in data['beats'] if start <= b <= end]
    elif case == 'silence':
        attacks = []
    else:
        attacks = [start + .14 + (i // 2 * 8 + (3.5 if i % 2 else 0)) * .5 for i in range(9)]
    audio = tmp_path / 'song.wav'
    write_attacks(audio, attacks, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('period', [.3, .45, .65])
def test_backfills_missing_intro_only_with_audio_support(tmp_path, period):
    first = 4.5 * period
    beats = [round(first + i * period, 3) for i in range(48)]
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4], duration=beats[-1] + period)
    audio = tmp_path / 'intro.wav'
    write_attacks(audio, [first - 3.5 * period, first - .5 * period], data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][:5] == [round(first - i * period, 3) for i in range(4, -1, -1)]
    assert result['downbeats'][:2] == [round(first - 4 * period, 3), round(first, 3)]
    assert result['beats'][4:] == beats
    assert refine_timing_from_audio(result, audio) == result
    write_attacks(audio, [], data['duration'])
    assert refine_timing_from_audio(data, audio) is data
    write_attacks(audio, [first - 3.2 * period, first - .2 * period], data['duration'])
    assert refine_timing_from_audio(data, audio) is data


def test_backfills_held_intro_before_first_detected_beat(tmp_path):
    period, first = .44, 6.38
    beats = [round(first + i * period, 3) for i in range(64)]
    data = dict(bpm=60/period, beats=beats, downbeats=beats[2::4],
                duration=beats[-1]+period)
    audio = tmp_path / 'held-intro.wav'
    write_attacks(audio, beats, data['duration'])
    samples, rate = sf.read(audio, dtype='float32')
    start = round((first - 6 * period) * rate)
    end = round(first * rate)
    time = np.arange(end - start) / rate
    fade_in = np.minimum(1, time / period)
    samples[start:end] += .2 * np.sin(2 * np.pi * 220 * time) * fade_in
    sf.write(audio, samples, rate, subtype='FLOAT')
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) >= len(beats) + 5
    assert result['beats'][0] < first - 4 * period
    assert max(np.diff(result['beats'][:8])) < period * 1.01
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,meter', [(.39, 3), (.57, 4)])
def test_variable_intro_follows_the_nearby_pulse_through_a_later_tempo_change(tmp_path, period, meter):
    first = 6.75 * period
    beats = np.r_[first + np.arange(12) * period, first + (11 + np.arange(1, 27) * .79) * period]
    beats = np.round(beats, 3)
    data = dict(tempoMode='variable', bpm=60 / period, beats=beats.tolist(),
                downbeats=beats[1::meter].tolist(), duration=beats[-1] + period)
    audio = tmp_path / 'bass-opening.wav'
    write_attacks(audio, beats, data['duration'])
    original, rate = sf.read(audio)
    for phase in (0, .25):
        samples = original.copy()
        for position in (-5, -3.5, -2, -1):
            start = round((first + (position + phase) * period) * rate)
            time = np.arange(round(.57 * period * rate)) / rate
            samples[start:start + len(time)] += .35 * np.sin(2 * np.pi * 82 * time)
        sf.write(audio, samples, rate, subtype='FLOAT')
        result = refine_timing_from_audio(data, audio)
        if phase == 0:
            assert result['beats'][:5] == pytest.approx((first + np.arange(-5, 0) * period).tolist(), abs=.004)
            assert result['beats'][5:] == data['beats']
            assert result['downbeats'][-len(data['downbeats']):] == data['downbeats']
            assert result['audioTimingRepair']['intro']['meter'] == meter
        else:
            assert result['beats'] == data['beats']


def test_fresh_analyzer_output_is_repaired_without_session_identity_or_saved_correction(tmp_path, monkeypatch, capsys):
    import importlib.util
    import json
    import sys
    from types import SimpleNamespace

    data, start, end = drifting_detection(.5, .17)
    audio = tmp_path / 'brand-new-recording.wav'
    attacks = [start + (i // 2 * 8 + (3.5 if i % 2 else 0)) * .5 for i in range(9)]
    write_attacks(audio, attacks, data['duration'])
    result = SimpleNamespace(beats=data['beats'], downbeats=data['downbeats'], bpm=data['bpm'],
                             path=audio, segments=[])
    monkeypatch.setitem(sys.modules, 'allin1fix', SimpleNamespace(analyze=lambda *args, **kwargs: result))
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False))))
    spec = importlib.util.spec_from_file_location('fresh_analyzer_test', Path(__file__).resolve().parents[1] / 'scripts/analyze_audio.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for _ in range(2):
        assert module.main([str(audio), '--device', 'cpu', '--tempo-mode', 'variable']) == 0
        output = json.loads(capsys.readouterr().out)
        assert len([b for b in output['beats'] if start <= b <= end]) == 33
        assert 'audioTimingRepair' in output
        assert 'timingCorrection' not in output


def test_accent_pattern_is_inferred_instead_of_matching_a_specific_riff(tmp_path):
    data, start, end = drifting_detection(.5, .17)
    positions = [0, 1.5, 4, 6.5, 8, 11.5, 16, 19.5, 24, 25.5, 28, 30.5, 32]
    audio = tmp_path / 'different-rhythm.wav'
    write_attacks(audio, [start + beat * .5 for beat in positions], data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert len([b for b in result['beats'] if start <= b <= end]) == 33
    assert [span['intervals'] for span in result['audioTimingRepair']['spans']] == [4, 4, 8, 8, 4, 4]


def irregular_detection(period, offset):
    actual = offset + np.arange(320) * period
    detected = actual.copy()
    # A syncopated passage causes phase drift, followed by missing detections.
    detected[160:184] += np.sin(np.linspace(0, np.pi, 24)) * period * .45
    detected = np.delete(detected, [190, 194, 198, 202])
    beats = np.round(detected, 3).tolist()
    return dict(bpm=round(60 / period), beats=beats, downbeats=beats[::4],
                duration=float(actual[-1] + period),
                sections=[dict(start_time=0, end_time=float(actual[-1]))]), actual


@pytest.mark.parametrize('period,offset', [(.317, .19), (.493, 1.13), (.683, .07)])
def test_repairs_phase_drift_and_missing_beats_from_audio(tmp_path, period, offset):
    data, actual = irregular_detection(period, offset)
    audio = tmp_path / 'recording.wav'
    write_attacks(audio, actual, data['duration'], inverted_stereo=True)
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) == len(actual)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
    assert np.max(abs(np.asarray(result['downbeats']) - actual[::4])) < .002
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.33, .19), (.49, 1.13), (.68, .37)])
def test_restores_long_leading_and_trailing_half_rate_detections(tmp_path, period, offset):
    actual = offset + np.arange(480) * period
    detected = np.r_[actual[:96:2], actual[96:384], actual[384::2]]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period,
                sections=[dict(start_time=0, end_time=actual[-1])])
    audio = tmp_path / 'octave-mixed-grid.wav'
    write_attacks(audio, actual, data['duration'])
    result = refine_timing_from_audio(data, audio)
    # Repair only between measured bar anchors; do not extrapolate beats past
    # the final detection into a possibly silent outro.
    assert len(result['beats']) > len(beats)
    for span in result['audioTimingRepair']['spans']:
        repaired = np.asarray([beat for beat in result['beats']
                               if span['start'] <= beat <= span['end']])
        expected = actual[(actual >= span['start'] - .001) & (actual <= span['end'] + .001)]
        assert len(repaired) == len(expected)
        assert np.max(abs(repaired - expected)) < .002
    assert result['bpm'] == data['bpm']
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.317, .11), (.493, 1.23), (.731, .17)])
@pytest.mark.parametrize('ratio', [.8, 1.25])
@pytest.mark.parametrize('genuine_change', [True, False])
def test_sparse_final_tempo_evidence_precedes_long_held_fade(tmp_path, period, offset, ratio, genuine_change):
    stable = offset + np.arange(320) * period
    detected = np.r_[stable, stable[-1] + np.arange(1, 5) * ratio * period]
    source = detected if genuine_change else offset + np.arange(324) * period
    duration = max(source[-1], detected[-1]) + 20 * period
    audio = tmp_path / 'sparse-final-beats.wav'
    write_attacks(audio, source, duration)
    samples, rate = sf.read(audio, dtype='float32')
    first = round(stable[-1] * rate)
    time = np.arange(len(samples) - first) / rate
    fade = np.maximum(0, 1 - time / (duration - stable[-1]))
    samples[first:] += .2 * np.sin(2 * np.pi * 220 * time) * fade
    sf.write(audio, samples, rate, subtype='FLOAT')
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4], duration=duration)
    result = refine_timing_from_audio(data, audio)
    if genuine_change:
        assert result['beats'] == beats
        assert result.get('audioTimingRepair', {}).get('outro') is None
    else:
        # The same sparse/held envelope must still repair actual detector
        # drift when the source supports the established constant clock.
        assert len(result['beats']) > len(beats) + 10
        assert np.max(abs(np.diff(result['beats']) - period)) < .002


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13)])
def test_repairs_supported_half_time_tracking_before_unrelated_variable_tail(tmp_path, period, offset):
    actual = offset + np.arange(480) * period
    variable = actual[400] + np.cumsum(np.linspace(1.7, 2.3, 16)) * period
    detected = np.sort(np.unique(np.round(np.r_[actual[:320], actual[320:400:2],
                                              variable, actual[435:455]], 3)))
    data = dict(bpm=60 / period, beats=detected.tolist(), downbeats=detected[::4].tolist(),
                duration=float(detected[-1] + period))
    audio = tmp_path / 'mixed-ending.wav'
    write_attacks(audio, np.r_[actual[:400], detected[detected >= actual[400]]], data['duration'])
    result = refine_timing_from_audio(data, audio)
    # The later variable passage cannot veto an earlier, independently
    # supported full-rate clock; neither may a short rest delete its beats.
    repaired = np.asarray([beat for beat in result['beats']
                           if actual[320] - .001 <= beat <= actual[392] + .001])
    assert np.max(abs(repaired - actual[320:393])) < .002
    assert result['beats'][-1] == data['beats'][-1]
    assert result['audioTimingRepair'].get('outro') is None
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.33, .19), (.49, 1.13), (.68, .37)])
@pytest.mark.parametrize('changed_pulse', [False, True])
@pytest.mark.parametrize('jitter', [0, .045])
def test_preserves_established_tempo_through_three_against_two_tracking_only_when_audio_supports_it(
        tmp_path, period, offset, changed_pulse, jitter):
    actual = offset + np.arange(400) * period
    # Four detected beats at the original rate enclose twenty at 3:2. The
    # measured bar heads remain credible on both sides of this long passage.
    detector_gaps = np.r_[1, 1, np.repeat(1.5, 20), 1, 1]
    middle = actual[200] + np.r_[0, np.cumsum(detector_gaps)] * period
    middle[3:-3] += (np.arange(len(middle[3:-3])) % 2 * 2 - 1) * jitter * period
    detected = np.r_[actual[:200], middle, actual[235:]]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=float(actual[-1] + period))
    audio = tmp_path / 'long-rhythmic-alias.wav'
    write_attacks(audio, detected if changed_pulse else actual, data['duration'])
    result = refine_timing_from_audio(data, audio)
    if changed_pulse:
        assert result is data
    else:
        assert len(result['beats']) == len(actual)
        assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
        assert result['bpm'] == data['bpm']
        assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.32, .17), (.48, 1.07), (.67, .39)])
@pytest.mark.parametrize('changed_pulse', [False, True])
def test_distinguishes_dense_eighth_note_pulse_from_three_quarter_rate_tracking(
        tmp_path, period, offset, changed_pulse):
    actual = offset + np.arange(420) * period
    # The tracker first drifts by half a beat, then follows three events for
    # every four established beats. Both measured flanks remain at one tempo.
    detector_gaps = np.r_[np.repeat(1.125, 4), np.ones(12), np.repeat(.78125, 16)]
    middle = actual[200] + np.r_[0, np.cumsum(detector_gaps)] * period
    detected = np.r_[actual[:200], middle, actual[230:]]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=float(actual[-1] + period))
    audio = tmp_path / 'dense-eighths-or-real-change.wav'
    attacks = detected if changed_pulse else offset + np.arange(840) * period / 2
    write_attacks(audio, attacks, data['duration'])
    result = refine_timing_from_audio(data, audio)
    if changed_pulse:
        assert result is data
    else:
        assert len(result['beats']) == len(actual)
        assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
        assert result['bpm'] == data['bpm']
        assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13)])
def test_stops_click_when_established_pulse_gives_way_to_unmetered_ending(tmp_path, period, offset):
    regular = offset + np.arange(320) * period
    tail_gaps = np.resize(np.asarray([1.8, 2.1, 2.4, 2.0, 2.3]) * period, 32)
    detected_tail = regular[-1] + np.cumsum(tail_gaps)
    beats = np.round(np.r_[regular, detected_tail], 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=float(beats[-1] + 2 * period))
    audio = tmp_path / 'unmetered-ending.wav'
    # The free ending remains loud and has many unrelated attacks, so neither
    # silence detection nor overall loudness can establish a metronome pulse.
    free_attacks = regular[-1] + np.arange(1, 100) * period * .73
    write_attacks(audio, np.r_[regular, free_attacks], data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][-1] == beats[319]
    assert result['audioTimingRepair']['unmeteredTail']['start'] == beats[319]
    assert result['bpm'] == data['bpm']
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13), (.7, .37)])
def test_stops_near_regular_tracker_when_terminal_attacks_lose_its_pulse(tmp_path, period, offset):
    regular = offset + np.arange(320) * period
    # A tracker may keep returning plausible quarter notes during a free
    # ending; a few irregular intervals expose the loss of its old clock.
    tail_gaps = np.resize(np.asarray([.84, .86, .9, 1.02, 1.11, 1.08, .94, .86]) * period, 40)
    detected_tail = regular[-1] + np.cumsum(tail_gaps)
    beats = np.round(np.r_[regular, detected_tail], 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=float(beats[-1] + 2 * period))
    audio = tmp_path / 'free-ending.wav'
    unrelated = regular[-1] + np.arange(1, 100) * period * .73
    write_attacks(audio, np.r_[regular, unrelated], data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][-1] <= beats[325]
    assert result['audioTimingRepair']['unmeteredTail']['detectedAttackFit'] < .4


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13), (.7, .37)])
def test_keeps_irregular_ending_when_source_attacks_follow_detected_beats(tmp_path, period, offset):
    regular = offset + np.arange(320) * period
    tail_gaps = np.resize(np.asarray([.84, .86, .9, 1.02, 1.11, 1.08, .94, .86]) * period, 40)
    detected_tail = regular[-1] + np.cumsum(tail_gaps)
    beats = np.round(np.r_[regular, detected_tail], 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=float(beats[-1] + 2 * period))
    audio = tmp_path / 'tracked-rubato.wav'
    write_attacks(audio, beats, data['duration'])
    assert refine_timing_from_audio(data, audio).get('audioTimingRepair', {}).get('unmeteredTail') is None


def test_keeps_new_stable_tempo_at_ending(tmp_path):
    first = .17 + np.arange(320) * .33
    changed = first[-1] + np.arange(1, 40) * .48
    beats = np.round(np.r_[first, changed], 3).tolist()
    data = dict(bpm=60 / .33, beats=beats, downbeats=beats[::4],
                duration=float(beats[-1] + .48))
    audio = tmp_path / 'tempo-change.wav'
    write_attacks(audio, np.r_[first, changed], data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][-1] == beats[-1]
    assert result.get('audioTimingRepair', {}).get('unmeteredTail') is None


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13), (.7, .37)])
@pytest.mark.parametrize('source_tail', ['unrelated', 'half_time', 'old_clock'])
def test_short_regular_half_time_tail_needs_source_phase_support(tmp_path, period, offset, source_tail):
    from practice_lab.audio_timing import _unmetered_tail
    regular = offset + np.arange(320) * period
    detected_tail = regular[-1] + np.arange(1, 9) * 2 * period
    beats = np.round(np.r_[regular, detected_tail], 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=detected_tail[-1]+period)
    if source_tail == 'unrelated':
        # A short ghost tracker can be regular, even while the ending has no
        # rhythmic support for either that tracker or the preceding clock.
        attacks = regular[-1] + np.arange(1, 24) * .73 * period
    elif source_tail == 'half_time':
        attacks = detected_tail
    else:
        attacks = regular[-1] + np.arange(1, 17) * period
    audio = tmp_path / 'terminal-half-tracker.wav'
    write_attacks(audio, np.r_[regular, attacks], data['duration'])
    with sf.SoundFile(audio) as source:
        result = _unmetered_tail(source, data)
    if source_tail == 'unrelated':
        assert result['lastBeat'] == beats[319]
        assert result['detectedAttackFit'] < .55
    else:
        # Retain a real half-time ending AND real quarter pulses missed by
        # the terminal tracker. Neither is a reason to stop the music early.
        assert result is None


def test_keeps_genuine_half_time_passages_in_octave_mixed_detection(tmp_path):
    period, offset = .5, .17
    actual = offset + np.arange(480) * period
    detected = np.r_[actual[:96:2], actual[96:384], actual[384::2]]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period)
    audio = tmp_path / 'real-half-time-passages.wav'
    # The outer passages genuinely carry strong attacks only at half rate.
    attacks = np.r_[actual[:96:2], actual[96:384], actual[384::2]]
    write_attacks(audio, attacks, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


def write_sustained_opening(path, actual, transition):
    period = float(np.median(np.diff(actual)))
    write_attacks(path, actual[transition:], actual[-1] + period)
    samples, rate = sf.read(path, dtype='float32')
    for index in range(0, transition, 4):
        first, last = round(actual[index] * rate), round(actual[index + 4] * rate)
        time = np.arange(last - first) / rate
        chord = .2 * np.sin(2 * np.pi * 330 * time) + .1 * np.sin(2 * np.pi * 660 * time)
        samples[first:last] += chord * np.exp(-time / (3 * period))
    sf.write(path, samples, rate, subtype='FLOAT')


@pytest.mark.parametrize('period,offset', [(.29, .17), (.43, 1.13), (.61, .29)])
@pytest.mark.parametrize('transition', [16, 48])
def test_later_pulse_recovers_sparse_intro_without_demanding_attacks_at_missing_beats(tmp_path, period, offset, transition):
    actual = offset + np.arange(160) * period + .03 * period * np.sin(np.arange(160) / 10)
    detected = np.r_[actual[:transition:2], actual[transition:]]
    beats = np.round(detected, 3).tolist()
    audio = tmp_path / 'long-chords-before-eight-beat-groove.wav'
    write_sustained_opening(audio, actual, transition)
    sections = [dict(start_time=0, end_time=float(actual[transition])),
                dict(start_time=float(actual[transition]), end_time=float(actual[-1]))]
    data = dict(bpm=60 / period, tempoMode='variable', beats=beats, downbeats=beats[::4],
                duration=float(actual[-1] + period), sections=sections, automaticSections=sections)
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) == len(actual)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .0011
    assert result['beats'][transition:] == beats[transition // 2:]
    assert set(beats).issubset(result['beats'])
    assert result['downbeats'] == result['beats'][::4]
    assert result['sections'] == result['automaticSections']
    assert result['sections'][0]['bar_count'] == transition // 4
    assert result['tempoMode'] == 'variable'
    assert result['audioTimingRepair']['leadingHalfTime']['insertedBeats'] == transition // 2
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('case', ['slow_backbeat', 'slow_backbeat_with_guitar_eighths', 'silence'])
def test_intro_continuity_does_not_erase_a_clear_slow_backbeat_or_fill_silence(tmp_path, case):
    from test_metrical_tempo import write_drums, add_pitched_pulses
    period, offset = .37, .17
    intro = tmp_path / 'intro.wav'
    audio = tmp_path / 'slow-groove-then-faster-groove.wav'
    write_drums(intro, 2 * period, offset, count=16)
    if case == 'slow_backbeat_with_guitar_eighths':
        add_pitched_pulses(intro, period, offset, 32, bass_on_every_pulse=False)
    write_drums(audio, period, offset + 32 * period, count=96)
    samples, rate = sf.read(audio, dtype='float32')
    opening, _ = sf.read(intro, dtype='float32')
    if case != 'silence':
        samples[:len(opening)] += opening
    sf.write(audio, samples, rate, subtype='FLOAT')
    detected = offset + np.r_[np.arange(0, 32, 2), np.arange(32, 128)] * period
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, tempoMode='variable', beats=beats, downbeats=beats[::4],
                duration=float(detected[-1] + period))
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][:17] == beats[:17]
    assert 'leadingHalfTime' not in result.get('audioTimingRepair', {})


@pytest.mark.parametrize('ratio', [1.5, 1.25, .8])
def test_intro_continuity_does_not_flatten_other_tempo_changes(tmp_path, ratio):
    period, offset = .41, .17
    intro = offset + np.arange(24) * ratio * period
    detected = np.r_[intro, offset + 24 * ratio * period + np.arange(96) * period]
    beats = np.round(detected, 3).tolist()
    audio = tmp_path / 'real-tempo-change.wav'
    write_attacks(audio, detected, detected[-1] + period)
    data = dict(bpm=60 / period, tempoMode='variable', beats=beats, downbeats=beats[::4],
                duration=float(detected[-1] + period))
    result = refine_timing_from_audio(data, audio)
    assert result['beats'][:25] == beats[:25]
    assert 'leadingHalfTime' not in result.get('audioTimingRepair', {})


def test_fresh_variable_analysis_reconsiders_intro_from_later_pulse(tmp_path, monkeypatch, capsys):
    import importlib.util
    import json
    import sys
    from types import SimpleNamespace

    actual = .17 + np.arange(160) * .375
    beats = np.round(np.r_[actual[:32:2], actual[32:]], 3).tolist()
    audio = tmp_path / 'fresh-sparse-intro.wav'
    write_sustained_opening(audio, actual, 32)
    inferred = SimpleNamespace(bpm=160, beats=beats, downbeats=beats[::4], path=audio, segments=[])
    monkeypatch.setitem(sys.modules, 'allin1fix', SimpleNamespace(analyze=lambda *args, **kwargs: inferred))
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False))))
    spec = importlib.util.spec_from_file_location('intro_entry_test', Path(__file__).resolve().parents[1] / 'scripts/analyze_audio.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for _ in range(2):
        assert module.main([str(audio), '--device', 'cpu', '--tempo-mode', 'variable']) == 0
        result = json.loads(capsys.readouterr().out)
        assert np.max(abs(np.asarray(result['beats']) - actual)) < .0011
        assert result['tempoMode'] == 'variable'
        assert result['audioTimingRepair']['leadingHalfTime']['insertedBeats'] == 16


@pytest.mark.parametrize('period,offset', [(.33, .19), (.49, 1.13), (.68, .37)])
def test_extends_source_supported_constant_clock_through_missing_outro(tmp_path, period, offset):
    actual = offset + np.arange(360) * period
    detected = actual[:-24]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period,
                sections=[dict(start_time=0, end_time=actual[-1]+period)])
    audio = tmp_path / 'missing-outro.wav'
    write_attacks(audio, actual, data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
    assert result['audioTimingRepair']['outro']['intervals'] == 24
    assert result['bpm'] == data['bpm']
    assert refine_timing_from_audio(result, audio) == result


def test_replaces_drifting_terminal_detections_with_source_supported_clock(tmp_path):
    period, offset = .41, .23
    actual = offset + np.arange(360) * period
    detected = np.r_[actual[:-24], actual[-24] + np.arange(16) * period * 1.5]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period)
    audio = tmp_path / 'drifting-outro.wav'
    write_attacks(audio, actual, data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
    assert refine_timing_from_audio(result, audio) == result


def test_extends_constant_clock_through_held_fading_outro(tmp_path):
    period, offset = .46, .21
    actual = offset + np.arange(320) * period
    detected = actual[:-20]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period)
    audio = tmp_path / 'held-fade.wav'
    write_attacks(audio, detected, data['duration'])
    samples, rate = sf.read(audio, dtype='float32')
    start = round(detected[-1] * rate)
    tail = np.arange(len(samples) - start) / rate
    fade = np.maximum(0, 1 - tail / (20 * period))
    samples[start:] += .2 * np.sin(2 * np.pi * 220 * tail) * fade
    sf.write(audio, samples, rate, subtype='FLOAT')
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) > len(beats) + 16
    assert max(np.diff(result['beats'][-20:])) < period * 1.01
    assert refine_timing_from_audio(result, audio) == result


@pytest.mark.parametrize('meter', [3, 4])
def test_extends_locally_measured_beats_through_final_fill(tmp_path, meter):
    period = .44
    measured = np.r_[.3 + np.arange(42) * .52, 21.9 + np.arange(20) * period]
    beats = np.round(measured, 3).tolist()
    anchor = beats[-1]
    fill = anchor + period * np.array([.55, 1.01, 1.41, 2, 2.43, 2.92,
                                       4.6, 5.03, 5.47, 5.91, 6.37, 6.79])
    data = dict(bpm=123, beats=beats, downbeats=beats[::meter], tempoMode='variable',
                duration=fill[-1] + 7 * period)
    audio = tmp_path / 'final-fill.wav'
    write_attacks(audio, np.r_[measured, fill], data['duration'])
    samples, rate = sf.read(audio)
    start = round((anchor - 8 * period) * rate)
    end = round(fill[-1] * rate)
    samples[start:end] += .18 * np.sin(2 * np.pi * 216 * np.arange(end - start) / rate)
    decay = np.arange(len(samples) - end) / rate
    samples[end:] += .015 * np.sin(2 * np.pi * 213 * decay) * np.exp(-decay)
    sf.write(audio, samples, rate, subtype='FLOAT')

    result = refine_timing_from_audio(data, audio)
    assert result['beats'][:len(beats)] == beats
    assert len(result['beats']) == len(beats) + 7
    assert result['beats'][-1] == pytest.approx(fill[-1], abs=.012)
    assert result['downbeats'] == result['beats'][::meter]
    assert result['audioTimingRepair']['outro']['method'] == 'continuing_final_fill'
    assert refine_timing_from_audio(result, audio) == result


def test_does_not_extend_final_fill_through_an_unrelated_fast_clock(tmp_path):
    period = .44
    beats = np.round(np.r_[.3 + np.arange(42) * .52, 21.9 + np.arange(20) * period], 3).tolist()
    attacks = beats[-1] + (.23 + np.arange(18) * .55) * period
    data = dict(bpm=123, beats=beats, downbeats=beats[::4], tempoMode='variable',
                duration=attacks[-1] + 2 * period)
    audio = tmp_path / 'new-clock.wav'
    write_attacks(audio, np.r_[beats, attacks], data['duration'])
    samples, rate = sf.read(audio)
    start = round((beats[-1] - 8 * period) * rate)
    end = round(attacks[-1] * rate)
    samples[start:end] += .18 * np.sin(2 * np.pi * 216 * np.arange(end - start) / rate)
    sf.write(audio, samples, rate, subtype='FLOAT')

    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('period,offset', [(.33, .19), (.51, 1.13)])
def test_continuous_loud_outro_with_conflicting_attacks_is_not_extrapolated(tmp_path, period, offset):
    actual = offset + np.arange(320) * period
    detected = actual[:-32]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4],
                duration=actual[-1] + period)
    audio = tmp_path / 'continuous-outro.wav'
    # A compressed/live recording stays loud even after its detected pulse
    # ends. The later attacks have a different phase, so a smooth RMS envelope
    # must not authorize beats that the recording contradicts.
    write_attacks(audio, np.r_[detected, actual[-32:] + .25 * period], data['duration'])
    samples, rate = sf.read(audio, dtype='float32')
    tail = np.arange(len(samples) - round(detected[-1] * rate)) / rate
    samples[-len(tail):] += .15 * np.sin(2 * np.pi * 220 * tail)
    sf.write(audio, samples, rate, subtype='FLOAT')
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('case', ['silence', 'different_phase', 'different_tempo'])
def test_does_not_extend_outro_without_matching_source_clock(tmp_path, case):
    period, offset = .47, .17
    actual = offset + np.arange(360) * period
    detected = actual[:-24]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4],
                duration=actual[-1]+period)
    if case == 'silence':
        attacks = detected
    elif case == 'different_phase':
        attacks = np.r_[detected, actual[-24:] + .25 * period]
    else:
        attacks = np.r_[detected, actual[-24] + np.arange(24) * period * .8]
    audio = tmp_path / f'{case}.wav'
    write_attacks(audio, attacks, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('case', ['tempo_change', 'silence', 'different_phase', 'accelerando'])
def test_dominant_tempo_does_not_override_conflicting_local_audio(tmp_path, case):
    period = .493
    data, actual = irregular_detection(period, .17)
    if case == 'tempo_change':
        # The recording itself follows the varying detections.
        attacks = data['beats']
    elif case == 'silence':
        attacks = [b for b in actual if b < actual[156] or b > actual[204]]
    elif case == 'different_phase':
        attacks = [b + (.25 * period if actual[156] <= b <= actual[204] else 0) for b in actual]
    else:
        attacks = list(actual[:156])
        attacks += (actual[156] + np.cumsum(np.linspace(.8, 1.2, 48)) * period).tolist()
        attacks += list(actual[205:])
    audio = tmp_path / 'variable.wav'
    write_attacks(audio, attacks, data['duration'])
    result = refine_timing_from_audio(data, audio)
    # No smoothing of a passage whose sound does not support the proposed clock.
    assert result['beats'] == data['beats']


def test_local_tempo_change_is_not_hidden_by_long_constant_surroundings(tmp_path):
    period = .5
    actual = np.r_[.17 + np.arange(160) * period,
                   80.17 + np.arange(24) * .6,
                   94.57 + np.arange(160) * period]
    beats = np.round(actual, 3).tolist()
    data = dict(bpm=120, beats=beats, downbeats=beats[::4], duration=beats[-1] + period)
    audio = tmp_path / 'tempo-change.wav'
    write_attacks(audio, actual, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('missing', [1, 2, 3])
@pytest.mark.parametrize('period', [.32, .64])
def test_missing_beats_restore_subsequent_bar_count(tmp_path, missing, period):
    actual = .17 + np.arange(320) * period
    detected = np.delete(actual, np.arange(160, 160 + missing))
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60 / period, beats=beats, downbeats=beats[::4], duration=actual[-1] + period)
    audio = tmp_path / 'missed-beats.wav'
    write_attacks(audio, actual, data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) == len(actual)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
    assert np.max(abs(np.asarray(result['downbeats']) - actual[::4])) < .002
    assert refine_timing_from_audio(result, audio) == result


def test_keeps_three_beat_meter(tmp_path):
    data, actual = irregular_detection(.493, .17)
    data['downbeats'] = data['beats'][::3]
    audio = tmp_path / 'waltz.wav'
    write_attacks(audio, actual, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('period,offset', [(.4, .23), (.64, 1.17), (.8, 2.31)])
def test_dense_subdivisions_support_half_time_detections(tmp_path, period, offset):
    data, actual = irregular_detection(period, offset)
    audio = tmp_path / 'half-time.wav'
    attacks = offset + np.arange(1277) * period / 4
    write_attacks(audio, attacks, data['duration'])
    result = refine_timing_from_audio(data, audio)
    assert len(result['beats']) == len(actual)
    assert np.max(abs(np.asarray(result['beats']) - actual)) < .002
    assert result['bpm'] == data['bpm']


def test_keeps_mixed_meter_when_recounting_would_erase_short_bars(tmp_path):
    data, actual = irregular_detection(.493, .17)
    positions = list(range(0, 80, 4)) + list(range(80, 92, 3)) + list(range(92, len(data['beats']), 4))
    data['downbeats'] = [data['beats'][i] for i in positions]
    audio = tmp_path / 'mixed-meter.wav'
    write_attacks(audio, actual, data['duration'])
    assert refine_timing_from_audio(data, audio) is data


@pytest.mark.parametrize('period,offset', [(.3, .23), (.5, 1.13), (.7, .37)])
def test_short_syncopation_repairs_pulse_without_erasing_two_beat_bar(tmp_path, period, offset):
    actual = offset + np.arange(400) * period
    # Twelve detections follow accents at 4/3 of the pulse for sixteen beats.
    detected = np.r_[actual[:160], np.linspace(actual[160], actual[176], 13), actual[177:]]
    beats = np.round(detected, 3).tolist()
    # A genuine two-beat bar occurs later. It is independent of the missed beats.
    positions = list(range(0, 224, 4)) + list(range(222, len(beats), 4))
    data = dict(bpm=60/period, beats=beats, downbeats=[beats[i] for i in positions], duration=actual[-1]+period)
    audio = tmp_path / 'syncopated-short-bar.wav'
    attacks = list(actual[:160]) + list(actual[160] + np.arange(0, 16, .75) * period) + list(actual[176:])
    write_attacks(audio, attacks, data['duration'])
    result = refine_timing_from_audio(data, audio)
    fixed = np.asarray(result['beats'])
    assert len(fixed) == len(actual)
    assert np.max(abs(fixed - actual)) < .002
    # Repairing a fill must not recount subsequent short bars into 4/4.
    assert [b for b in result['downbeats'] if b > actual[180]] == [b for b in data['downbeats'] if b > actual[180]]


@pytest.mark.parametrize('period', [.3, .5, .7])
def test_short_real_rational_tempo_change_is_not_mistaken_for_syncopation(tmp_path, period):
    actual = .23 + np.arange(400) * period
    detected = np.r_[actual[:160], np.linspace(actual[160], actual[176], 13), actual[177:]]
    beats = np.round(detected, 3).tolist()
    data = dict(bpm=60/period, beats=beats, downbeats=beats[::4], duration=actual[-1]+period)
    audio = tmp_path / 'real-metric-modulation.wav'
    write_attacks(audio, beats, data['duration'])
    assert refine_timing_from_audio(data, audio)['beats'] == beats
