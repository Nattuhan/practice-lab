// AudioWorklet modules run in a separate global scope. Keep the source inside
// the app bundle so desktop authentication cannot block a second file request.
export const DEFAULT_CLICK_SOUND = 'classic';
export const CLICK_SOUND_IDS = Object.freeze(['classic', 'wood', 'hihat', 'voice']);
export const normalizeClickSound = value => CLICK_SOUND_IDS.includes(value) ? value : DEFAULT_CLICK_SOUND;
export const DEFAULT_CLICK_PITCH = 'standard';
export const CLICK_PITCH_IDS = Object.freeze(['low', 'standard', 'high']);
export const normalizeClickPitch = value => CLICK_PITCH_IDS.includes(value) ? value : DEFAULT_CLICK_PITCH;
export const CLICK_SOURCE_GAIN = 1.2;

export const clickRendererWorkletSource = `
const CLICK_SOUNDS = new Set(${JSON.stringify(['classic', 'wood', 'hihat', 'voice'])});
const CLICK_PITCHES = ${JSON.stringify({ low: 1200, standard: 1800, high: 2400 })};
class ClickRendererProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.voiceFrame = -1;
    this.activeIsDownbeat = false;
    this.activeVoiceWave = null;
    this.activeVoiceOffset = 0;
    this.activeVoicePos = 0;
    this.refractoryFrames = Math.round(sampleRate * 0.1);
    this.refractoryRemaining = 0;
    this.pendingProbeFrames = 0;
    this.pendingProbePeak = 0;
    this.clickSound = '${DEFAULT_CLICK_SOUND}';
    this.clickPitch = '${DEFAULT_CLICK_PITCH}';
    this.playbackRate = 1;
    this.noiseState = 1;
    this.previousNoise = 0;
    this.beats = [];
    this.counts = [];
    this.voiceSamples = {};
    this.voiceAnchors = {};
    this.lastMediaTime = 0;
    this.lastMediaClock = 0;
    this.mediaPlaying = false;
    this.port.onmessage = ({ data }) => {
      if (!data) return;
      const rate = Number(data.playbackRate);
      if (rate > 0) {
        this.playbackRate = rate;
        // The embedded marker is 55ms long. Pitch preservation can split that
        // marker while stretching it, so cover its full scaled span plus 20ms.
        this.refractoryFrames = Math.round(sampleRate * 0.075 / rate);
      }
      if (CLICK_SOUNDS.has(data.clickSound)) this.clickSound = data.clickSound;
      if (Object.hasOwn(CLICK_PITCHES, data.clickPitch)) this.clickPitch = data.clickPitch;
      if (Array.isArray(data.beats)) this.beats = data.beats;
      if (Array.isArray(data.counts)) this.counts = data.counts;
      if (data.voiceSamples && typeof data.voiceSamples === 'object') this.voiceSamples = data.voiceSamples;
      if (data.voiceAnchors && typeof data.voiceAnchors === 'object') this.voiceAnchors = data.voiceAnchors;
      if (Number.isFinite(data.mediaTime)) {
        this.lastMediaTime = data.mediaTime;
        this.lastMediaClock = currentTime;
      }
      if (typeof data.mediaPlaying === 'boolean') {
        this.mediaPlaying = data.mediaPlaying;
        if (!this.mediaPlaying) {
          this.activeVoiceWave = null;
          this.voiceFrame = -1;
          this.pendingProbeFrames = 0;
        }
      }
      if (data.stop) {
        this.activeVoiceWave = null;
        this.voiceFrame = -1;
        this.pendingProbeFrames = 0;
        this.refractoryRemaining = 0;
      }
      if (data.triggerManual) {
        const { isDownbeat = false, count = 1 } = data.triggerManual;
        this._startSound(!!isDownbeat, Number(count) || 0);
      }
    };
  }

  _estimatedMediaTime() {
    if (!this.mediaPlaying) return this.lastMediaTime;
    return this.lastMediaTime + Math.max(0, currentTime - this.lastMediaClock) * this.playbackRate;
  }

  _resolveBeatInfo(peakAmplitude) {
    const mediaTime = this._estimatedMediaTime();
    let bestIndex = -1;
    let bestDist = Infinity;
    for (let i = 0; i < this.beats.length; i++) {
      const dist = Math.abs(this.beats[i] - mediaTime);
      if (dist < bestDist) {
        bestDist = dist;
        bestIndex = i;
      }
    }
    const count = bestIndex >= 0 && bestDist < 0.35 ? (Number(this.counts[bestIndex]) || 0) : 0;
    const isDownbeat = count > 0 ? count === 1 : peakAmplitude >= 0.65;
    return { isDownbeat, count };
  }

  _startSound(isDownbeat, count) {
    this.activeIsDownbeat = !!isDownbeat;
    this.noiseState = 1;
    this.previousNoise = 0;
    if (this.clickSound === 'voice') {
      const wave = count >= 1 && count <= 12 ? this.voiceSamples[count] : null;
      if (wave && wave.length > 0) {
        const anchor = Number(this.voiceAnchors[count]) || 0;
        const leadSamples = Math.round(sampleRate * 0.018);
        this.activeVoiceOffset = Math.max(0, Math.min(wave.length - 1, anchor - leadSamples));
        this.activeVoiceWave = wave;
        this.activeVoicePos = 0;
        this.voiceFrame = -1;
        return;
      }
      this.activeVoiceWave = null;
      this.voiceFrame = -1;
      return;
    }
    this.activeVoiceWave = null;
    this.voiceFrame = 0;
  }

  process(inputs, outputs) {
    const marker = inputs[0]?.[0];
    const output = outputs[0]?.[0];
    if (!output) return true;
    const probeWindow = Math.max(1, Math.round(sampleRate * 0.002));
    for (let i = 0; i < output.length; i++) {
      if (this.refractoryRemaining > 0) this.refractoryRemaining--;
      const level = Math.abs(marker?.[i] ?? 0);
      if (this.pendingProbeFrames > 0) {
        if (level > this.pendingProbePeak) this.pendingProbePeak = level;
        this.pendingProbeFrames--;
        if (this.pendingProbeFrames === 0) {
          const info = this._resolveBeatInfo(this.pendingProbePeak);
          this._startSound(info.isDownbeat, info.count);
        }
      } else if (this.refractoryRemaining === 0 && level >= 0.02) {
        this.refractoryRemaining = this.refractoryFrames;
        this.pendingProbeFrames = probeWindow;
        this.pendingProbePeak = level;
      }

      if (this.activeVoiceWave) {
        const idx = this.activeVoiceOffset + this.activeVoicePos;
        if (idx >= this.activeVoiceWave.length) {
          this.activeVoiceWave = null;
          continue;
        }
        const fadeIn = Math.min(1, this.activeVoicePos / Math.max(1, sampleRate * 0.004));
        const remaining = this.activeVoiceWave.length - idx;
        const fadeOut = Math.min(1, remaining / Math.max(1, sampleRate * 0.006));
        output[i] = Math.max(-1, Math.min(1, this.activeVoiceWave[idx] * fadeIn * fadeOut * ${CLICK_SOURCE_GAIN}));
        this.activeVoicePos++;
        continue;
      }

      if (this.voiceFrame < 0) continue;
      const t = this.voiceFrame / sampleRate;
      const accent = this.activeIsDownbeat;
      const duration = this.clickSound === 'hihat' && accent ? 0.062 : 0.045;
      if (t >= duration) {
        this.voiceFrame = -1;
        continue;
      }
      const attack = Math.min(1, t / 0.0015);
      let sample;
      if (this.clickSound === 'wood') {
        const decay = Math.exp(-t / (accent ? 0.015 : 0.011));
        const f1 = accent ? 1320 : 920;
        const f2 = accent ? 1980 : 1400;
        sample = (Math.sin(2 * Math.PI * f1 * t) * 0.72 + Math.sin(2 * Math.PI * f2 * t) * 0.28) * attack * decay * (accent ? 1.0 : 0.78);
      } else if (this.clickSound === 'hihat') {
        const decay = Math.exp(-t / (accent ? 0.016 : 0.0055));
        this.noiseState = (Math.imul(1664525, this.noiseState) + 1013904223) >>> 0;
        const noise = this.noiseState / 0x80000000 - 1;
        sample = (noise - this.previousNoise) * attack * decay * (accent ? 0.72 : 0.48);
        this.previousNoise = noise;
      } else {
        const decay = Math.exp(-t / (accent ? 0.011 : 0.0085));
        const baseFreq = CLICK_PITCHES[this.clickPitch] || 1800;
        const freq = accent ? baseFreq * 1.26 : baseFreq;
        sample = Math.sin(2 * Math.PI * freq * t) * attack * decay * (accent ? 1.0 : 0.78);
      }
      // Raise the source level without changing the user's 0–100 volume scale.
      output[i] = Math.max(-1, Math.min(1, sample * ${CLICK_SOURCE_GAIN}));
      this.voiceFrame++;
    }
    return true;
  }
}

registerProcessor('click-renderer', ClickRendererProcessor);
`;
