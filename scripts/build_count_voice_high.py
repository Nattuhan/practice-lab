"""Build the natural higher-pitched count voice with macOS speech synthesis."""

import argparse
import base64
import json
import subprocess
import tempfile
from pathlib import Path

import librosa
import numpy as np
from scipy import signal


ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "practice_lab/assets/count_voice_high.json"
SAMPLE_RATE = 16_000
VOICE = "Samantha"
WORDS_PER_MINUTE = 320
# Raising Samantha's pitch inside the synthesizer preserves the voice's formants.
# Post-processing the standard samples by five semitones made consonants metallic.
PITCH_BASE = 52
TARGET_PEAK = 0.8
FADE_SECONDS = 0.002
WORDS = {
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    11: "eleven",
    12: "twelve",
}


def render_word(word: str, output: Path) -> np.ndarray:
    subprocess.run(
        [
            "say",
            "-v",
            VOICE,
            "-r",
            str(WORDS_PER_MINUTE),
            "-o",
            str(output),
            f"[[pbas {PITCH_BASE}]] {word}",
        ],
        check=True,
    )
    samples, _ = librosa.load(output, sr=SAMPLE_RATE, mono=True)
    samples, _ = librosa.effects.trim(samples, top_db=35)
    peak = float(np.max(np.abs(samples)))
    if peak:
        samples *= TARGET_PEAK / peak
    fade_frames = min(round(SAMPLE_RATE * FADE_SECONDS), len(samples) // 2)
    if fade_frames:
        fade = np.linspace(0, 1, fade_frames, endpoint=False, dtype=np.float32)
        samples[:fade_frames] *= fade
        samples[-fade_frames:] *= fade[::-1]
    return samples


def write_voice_asset(path: Path, data: dict) -> None:
    rate = data["sampleRate"]
    vowel_band = signal.butter(2, [150, 1200], btype="bandpass", fs=rate, output="sos")
    window = round(.010 * rate)
    sustain = round(.015 * rate)
    anchors = {}
    for number, encoded in data["samples"].items():
        pcm = np.frombuffer(base64.b64decode(encoded), dtype="<i2").astype(float)
        voiced = signal.sosfiltfilt(vowel_band, pcm)
        rms = np.sqrt(np.convolve(voiced ** 2, np.ones(window) / window, mode="same"))
        # A sustained rise in the voiced band locates the first syllable's
        # rhythm without treating an initial fricative or silence as a beat.
        first_syllable = rms[:round(.16 * rate)]
        threshold = np.percentile(first_syllable, 95) * .55
        sustained = np.convolve(first_syllable > threshold, np.ones(sustain), mode="valid")
        candidates = np.flatnonzero(sustained == sustain)
        if not len(candidates):
            raise ValueError(f"No voiced beat anchor for {path.name}: {number}")
        anchors[number] = int(candidates[0])
    data["beatAnchorSamples"] = anchors
    path.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--annotate-existing", action="store_true",
                        help="Measure beat anchors on both existing voices without changing the PCM")
    if parser.parse_args().annotate_existing:
        for path in (DESTINATION.with_name("count_voice.json"), DESTINATION):
            write_voice_asset(path, json.loads(path.read_bytes()))
        return
    rendered: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="practice-lab-count-voice-") as directory:
        temporary_directory = Path(directory)
        for number, word in WORDS.items():
            samples = render_word(word, temporary_directory / f"{number}.aiff")
            pcm = np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2")
            rendered[str(number)] = base64.b64encode(pcm.tobytes()).decode("ascii")
    write_voice_asset(
        DESTINATION,
        {
            "sampleRate": SAMPLE_RATE,
            "encoding": "pcm_s16le_base64",
            "synthesizer": "macOS say",
            "voice": VOICE,
            "wordsPerMinute": WORDS_PER_MINUTE,
            "pitchBase": PITCH_BASE,
            "samples": rendered,
        },
    )


if __name__ == "__main__":
    main()
