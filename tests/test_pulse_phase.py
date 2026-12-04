import numpy as np
import pytest
import soundfile as sf

from practice_lab.pulse_phase import resolve_subdivision_phase


@pytest.mark.parametrize("both_parts", [False, True])
def test_subdivision_phase_requires_agreement_between_parts(tmp_path, both_parts):
    rate = 16000
    period = .32
    beats = np.round(.32 + period * np.arange(41), 3)
    offset = np.zeros(len(beats))
    offset[8:32] = period / 2
    for name, frequencies in (("drums", (85, 450)), ("bass", (120, 240))):
        samples = np.zeros(round((beats[-1] + period) * rate))
        time = np.arange(round(.12 * rate)) / rate
        attack = sum(np.sin(2 * np.pi * f * time) for f in frequencies) * np.exp(-time * 40) / 2
        for beat in beats + (offset if both_parts or name == "drums" else 0):
            frame = round(beat * rate)
            samples[frame:frame + len(attack)] += attack
        sf.write(tmp_path / f"{name}.wav", samples, rate)

    data = {"tempoMode": "variable", "beats": beats.tolist(), "downbeats": beats[::4].tolist(),
            "localTempoOctaveResolution": [{"start": beats[0], "end": beats[-1]}]}
    result = resolve_subdivision_phase(data, tmp_path)

    if both_parts:
        np.testing.assert_allclose(result["beats"], beats + offset)
        assert result["downbeats"] == result["beats"][::4]
    else:
        assert result is data
