import { countVoiceBeatAnchor, countVoiceSamples, normalizeVoicePitch } from './count-voice.js';
import { clickRendererWorkletSource, normalizeClickPitch, normalizeClickSound } from './click-renderer-worklet-source.js';

// Carry every part and one click-marker channel inside ONE 16-bit PCM media file.
// Chromium's pitch preservation moves audio transients relative to currentTime;
// a marker channel inside the same decoder stays phase-locked through every seek
// and speed change, while the AudioWorklet synthesizes accented clicks and triggers
// unstretched (1.0x) spoken counts cleanly at any playback speed.
export const clickWave = sampleRate => {
  const wave = new Float32Array(Math.ceil(sampleRate * 0.055));
  let previous = 0, filtered = 0;
  const alpha = Math.exp(-2 * Math.PI * 700 / sampleRate);
  for (let i = 0; i < wave.length; i++) {
    const t = i / sampleRate;
    const square = Math.sin(2 * Math.PI * 1800 * t) >= 0 ? 1 : -1;
    filtered = alpha * (filtered + square - previous);
    previous = square;
    const envelope = t < 0.003 ? 0.0001 * (0.9 / 0.0001) ** (t / 0.003)
      : 0.9 * (0.0001 / 0.9) ** ((t - 0.003) / 0.042);
    wave[i] = filtered * envelope;
  }
  return wave;
};

const floatToInt16 = value => {
  const clamped = value >= 1 ? 1 : value <= -1 ? -1 : value;
  return clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
};

export const alignedWav = async (buffer, beats, { tracks = [], counts = [], signal, yieldTask = () => new Promise(resolve => setTimeout(resolve, 0)) } = {}) => {
  const { sampleRate, length } = buffer;
  const buffers = [buffer, ...tracks];
  if (buffers.some(track => track && track.sampleRate !== sampleRate)) throw new Error('サンプルレートが一致しません');
  // 2 stereo channels per track + 1 marker channel, encoded as 16-bit signed PCM.
  const channels = buffers.length * 2 + 1, bytesPerFrame = channels * 2;
  const planes = buffers.flatMap(track => track ? [track.getChannelData(0), track.getChannelData(Math.min(1, track.numberOfChannels - 1))] : [null, null]);
  const header = new Uint8Array(44);
  const view = new DataView(header.buffer);
  const text = (offset, value) => [...value].forEach((char, i) => view.setUint8(offset + i, char.charCodeAt(0)));
  if (length * bytesPerFrame + 36 > 0xffffffff) throw new Error('音源が長すぎます');
  text(0, 'RIFF'); view.setUint32(4, 36 + length * bytesPerFrame, true); text(8, 'WAVE');
  text(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); // 16-bit signed PCM
  view.setUint16(22, channels, true); view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * bytesPerFrame, true); view.setUint16(32, bytesPerFrame, true); view.setUint16(34, 16, true);
  text(36, 'data'); view.setUint32(40, length * bytesPerFrame, true);
  const click = clickWave(sampleRate);
  const beatCountByFrame = new Map();
  const frameSet = new Set();
  beats.forEach((time, index) => {
    if (!Number.isFinite(time) || time < 0) return;
    const frame = Math.round(time * sampleRate);
    frameSet.add(frame);
    if (!beatCountByFrame.has(frame)) beatCountByFrame.set(frame, Number(counts[index]) || 0);
  });
  const positions = [...frameSet].sort((a, b) => a - b);
  const chunks = [header];
  let beatIndex = 0;
  // Small chunks yield to controls while preparing a long track.
  for (let start = 0; start < length; start += sampleRate) {
    signal?.throwIfAborted();
    const count = Math.min(sampleRate, length - start);
    const samples = new Int16Array(count * channels);
    for (let channel = 0; channel < planes.length; channel++) {
      const plane = planes[channel];
      if (!plane) continue;
      for (let i = 0; i < count; i++) samples[i * channels + channel] = floatToInt16(plane[start + i] ?? 0);
    }
    while (beatIndex < positions.length && positions[beatIndex] + click.length <= start) beatIndex++;
    for (let j = beatIndex; j < positions.length && positions[j] < start + count; j++) {
      const frame = positions[j];
      const offset = frame - start;
      // Encode downbeat accent in the marker amplitude (1.0 for beat 1, 0.45 otherwise).
      const markerGain = beatCountByFrame.get(frame) === 1 ? 1.0 : 0.45;
      for (let k = Math.max(0, -offset); k < click.length && offset + k < count; k++) {
        const idx = (offset + k) * channels + channels - 1;
        const mixed = samples[idx] / 32768 + click[k] * markerGain;
        samples[idx] = floatToInt16(mixed);
      }
    }
    chunks.push(samples);
    if (start % (sampleRate * 8) === 0) await yieldTask();
  }
  signal?.throwIfAborted();
  return new Blob(chunks, { type: 'audio/wav' });
};

const workletLoads = new WeakMap();
export const loadClickRenderer = ctx => {
  if (!workletLoads.has(ctx)) {
    const url = URL.createObjectURL(new Blob([clickRendererWorkletSource], { type: 'text/javascript' }));
    workletLoads.set(ctx, ctx.audioWorklet.addModule(url).finally(() => URL.revokeObjectURL(url)));
  }
  return workletLoads.get(ctx);
};

// The stem "players" below are gain controls over the same media, not separate
// decoders. Their time/seek/rate always comes from that one transport.
export const connectAlignedOutput = (ctx, source, media, stems = [], { beats = [], counts = [], voicePitch = 'standard' } = {}) => {
  const channelCount = 3 + stems.length * 2;
  const splitter = ctx.createChannelSplitter(channelCount);
  const clickRenderer = new AudioWorkletNode(ctx, 'click-renderer', { outputChannelCount: [1] });
  const click = ctx.createGain(); click.gain.value = 0;
  const nodes = [splitter, clickRenderer, click], removals = [], players = {};
  source.connect(splitter);
  const musicGain = track => {
    const stereo = ctx.createChannelMerger(2), gain = ctx.createGain();
    splitter.connect(stereo, track * 2, 0); splitter.connect(stereo, track * 2 + 1, 1);
    stereo.connect(gain); gain.connect(ctx.destination); nodes.push(stereo, gain);
    return gain;
  };
  const original = musicGain(0);
  let volume = media.volume, muted = media.muted;
  media.volume = 1; media.muted = false;
  const update = () => { original.gain.value = muted ? 0 : volume; };
  Object.defineProperty(media, 'volume', { configurable: true, get: () => volume, set: value => { volume = Math.max(0, Math.min(1, Number(value) || 0)); update(); } });
  Object.defineProperty(media, 'muted', { configurable: true, get: () => muted, set: value => { muted = !!value; update(); } });
  update();
  stems.forEach(({ name, url, unavailable }, index) => {
    const player = new Audio(), gain = musicGain(index + 1);
    player.dataset.stem = name;
    let partVolume = 1, partMuted = true, partPaused = true;
    const apply = () => { gain.gain.value = partMuted || partPaused ? 0 : partVolume; };
    Object.defineProperties(player, {
      src: { configurable: true, get: () => url },
      // All stems share one transport; never let legacy sync shims seek the master backwards.
      currentTime: { configurable: true, get: () => media.currentTime, set: () => {} },
      duration: { configurable: true, get: () => media.duration },
      playbackRate: { configurable: true, get: () => media.playbackRate, set: value => { if (media.playbackRate !== value) media.playbackRate = value; } },
      seeking: { configurable: true, get: () => media.seeking },
      readyState: { configurable: true, get: () => media.readyState },
      error: { configurable: true, get: () => unavailable ? new Error('Stem unavailable') : media.error },
      paused: { configurable: true, get: () => partPaused || media.paused },
      muted: { configurable: true, get: () => partMuted, set: value => { partMuted = !!value; apply(); } },
      volume: { configurable: true, get: () => partVolume, set: value => { partVolume = Math.max(0, Math.min(1, Number(value) || 0)); apply(); } },
    });
    player.play = () => { if (unavailable) return Promise.reject(new Error('Stem unavailable')); partPaused = false; apply(); return Promise.resolve(); };
    player.pause = () => { partPaused = true; apply(); };
    player.load = () => {};
    for (const eventName of ['seeking', 'seeked', 'canplay']) {
      const forward = () => player.dispatchEvent(new Event(eventName));
      media.addEventListener(eventName, forward); removals.push(() => media.removeEventListener(eventName, forward));
    }
    apply(); players[name] = player;
  });
  splitter.connect(clickRenderer, channelCount - 1);
  clickRenderer.connect(click);
  click.connect(ctx.destination);

  let lastRate = null;
  let lastSound = null;
  let lastPitch = null;
  let lastVoicePitch = null;

  const postVoiceAssets = pitch => {
    const normalized = normalizeVoicePitch(pitch);
    if (normalized === lastVoicePitch) return;
    lastVoicePitch = normalized;
    const samples = countVoiceSamples(ctx.sampleRate, normalized);
    const anchors = {};
    for (let n = 1; n <= 12; n++) anchors[n] = countVoiceBeatAnchor(n, ctx.sampleRate, normalized);
    clickRenderer.port.postMessage({ voiceSamples: samples, voiceAnchors: anchors });
  };

  clickRenderer.port.postMessage({ beats: [...beats], counts: [...counts] });
  postVoiceAssets(voicePitch);

  const syncMediaClock = () => {
    clickRenderer.port.postMessage({
      mediaTime: media.currentTime || 0,
      mediaPlaying: !media.paused && !media.ended,
    });
  };
  for (const eventName of ['play', 'pause', 'ended', 'seeked', 'ratechange']) {
    media.addEventListener(eventName, syncMediaClock);
    removals.push(() => media.removeEventListener(eventName, syncMediaClock));
  }

  const setPlaybackRate = playbackRate => {
    const rate = Number(playbackRate) || 1;
    if (rate === lastRate) return;
    lastRate = rate;
    clickRenderer.port.postMessage({ playbackRate: rate, mediaTime: media.currentTime || 0 });
  };
  const setClickSound = clickSound => {
    const sound = normalizeClickSound(clickSound);
    if (sound === lastSound) return;
    lastSound = sound;
    clickRenderer.port.postMessage({ clickSound: sound });
  };
  const setClickPitch = clickPitch => {
    const pitch = normalizeClickPitch(clickPitch);
    if (pitch === lastPitch) return;
    lastPitch = pitch;
    clickRenderer.port.postMessage({ clickPitch: pitch });
  };
  const setVoicePitch = nextVoicePitch => postVoiceAssets(nextVoicePitch);
  const triggerManualClick = ({ isDownbeat = false, count = 1 } = {}) => {
    clickRenderer.port.postMessage({ triggerManual: { isDownbeat, count } });
  };
  const stopClick = () => clickRenderer.port.postMessage({ stop: true });

  setPlaybackRate(media.playbackRate || 1);
  return {
    click,
    players,
    setPlaybackRate,
    setClickSound,
    setClickPitch,
    setVoicePitch,
    triggerManualClick,
    stopClick,
    syncMediaClock,
    destroy() {
      removals.forEach(remove => remove());
      for (const player of Object.values(players)) player.pause();
      for (const node of nodes) node.disconnect();
      clickRenderer.port.close();
      delete media.volume; delete media.muted;
      media.volume = volume; media.muted = muted;
    },
  };
};
