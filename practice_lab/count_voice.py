"""Short prerecorded count words shared with the browser's aligned audio."""
import base64
import json
from array import array
from functools import lru_cache

from .config import SOURCE_ROOT


@lru_cache(maxsize=2)
def _voice_asset(variant):
    filename = 'count_voice_high.json' if variant == 'high' else 'count_voice.json'
    return json.loads((SOURCE_ROOT / 'practice_lab/assets' / filename).read_text())


@lru_cache(maxsize=2)
def voice_samples(variant='standard'):
    data = _voice_asset(variant)
    return data['sampleRate'], {int(n): array('h', base64.b64decode(encoded)) for n, encoded in data['samples'].items()}


def voice_beat_anchors(variant='standard'):
    return {int(n): sample for n, sample in _voice_asset(variant).get('beatAnchorSamples', {}).items()}
