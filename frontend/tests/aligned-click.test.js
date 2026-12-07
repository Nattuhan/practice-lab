import test from 'node:test';
import assert from 'node:assert/strict';
import { alignedWav, clickWave } from '../src/aligned-click.js';
import { CLICK_PITCH_IDS, CLICK_SOUND_IDS, CLICK_SOURCE_GAIN, normalizeClickPitch, normalizeClickSound } from '../src/click-renderer-worklet-source.js';

const toInt16 = value => {
  const clamped = value >= 1 ? 1 : value <= -1 ? -1 : value;
  return (clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767)) || 0;
};

test('クリック音は共通の4種類だけを受け付け、不正値は標準へ戻す', () => {
  assert.deepEqual(CLICK_SOUND_IDS, ['classic', 'wood', 'hihat', 'voice']);
  assert.equal(normalizeClickSound('wood'), 'wood');
  assert.equal(normalizeClickSound('voice'), 'voice');
  assert.equal(normalizeClickSound('voice-high'), 'classic');
  assert.equal(normalizeClickSound('unknown'), 'classic');
  assert.equal(normalizeClickSound(undefined), 'classic');
});

test('標準クリックの音程は3段階だけを受け付ける', () => {
  assert.deepEqual(CLICK_PITCH_IDS, ['low', 'standard', 'high']);
  assert.equal(normalizeClickPitch('high'), 'high');
  assert.equal(normalizeClickPitch('unknown'), 'standard');
});

test('クリックの表示音量を変えずに波形を1.2倍へ増幅する', () => {
  assert.equal(CLICK_SOURCE_GAIN, 1.2);
});

const source = (length = 24000, sampleRate = 8000, stereo = true) => {
  const left = Float32Array.from({ length }, (_, i) => Math.sin(i * 0.03) * 0.4);
  const right = Float32Array.from(left, x => -x);
  return { length, sampleRate, numberOfChannels: stereo ? 2 : 1, getChannelData: n => n ? right : left };
};

for (const sampleRate of [8000, 44100, 48000]) {
  test(`${sampleRate}Hzで16bit PCMステレオと1拍目アクセント付きマーカーを保持する`, async () => {
    const buffer = source(sampleRate * 2, sampleRate);
    const beats = [0.1, 0.99, 1.5];
    const counts = [1, 2, 3];
    const blob = await alignedWav(buffer, beats, { counts, yieldTask: async () => {} });
    const bytes = await blob.arrayBuffer(), header = new DataView(bytes);
    assert.equal(header.getUint16(20, true), 1); // 16-bit signed PCM
    assert.equal(header.getUint16(22, true), 3); // L, R, marker
    assert.equal(header.getUint32(24, true), sampleRate);
    assert.equal(header.getUint16(34, true), 16);
    const samples = new Int16Array(bytes, 44), click = clickWave(sampleRate);
    for (let i = 0; i < buffer.length; i++) {
      assert.equal(samples[i * 3], toInt16(buffer.getChannelData(0)[i]));
      assert.equal(samples[i * 3 + 1], toInt16(buffer.getChannelData(1)[i]));
      const beatIdx = beats.findIndex(t => i >= Math.round(t * sampleRate) && i < Math.round(t * sampleRate) + click.length);
      const gain = beatIdx >= 0 ? (counts[beatIdx] === 1 ? 1.0 : 0.45) : 0;
      const expectedMarker = beatIdx < 0 ? 0 : toInt16(click[i - Math.round(beats[beatIdx] * sampleRate)] * gain);
      assert.ok(Math.abs(samples[i * 3 + 2] - expectedMarker) <= 1);
    }
  });
}

test('モノラル、重複拍、不正な拍、末尾、キャンセルを扱う', async () => {
  const buffer = source(16000, 8000, false);
  const blob = await alignedWav(buffer, [NaN, -1, Infinity, 0, 0, 1.99, 3], { counts: [0, 0, 0, 1, 1, 2, 3] });
  const samples = new Int16Array(await blob.arrayBuffer(), 44);
  assert.equal(samples[0], samples[1]);
  assert.ok(Math.abs(samples[2] - toInt16(clickWave(8000)[0])) <= 1);
  const controller = new AbortController();
  await assert.rejects(alignedWav(buffer, [1], { signal: controller.signal, yieldTask: async () => controller.abort() }), { name: 'AbortError' });
});

test('4パートと元音源を11チャンネル16bit PCMへ束ね、欠けたパートだけ無音にする', async () => {
  const original = source(2400, 8000);
  const vocal = source(2400, 8000, false), bass = source(1200, 8000);
  const tracks = [vocal, null, bass, original];
  const blob = await alignedWav(original, [0.1], { tracks, counts: [1] });
  const bytes = await blob.arrayBuffer(), header = new DataView(bytes);
  assert.equal(header.getUint16(22, true), 11);
  assert.equal(header.getUint16(34, true), 16);
  const samples = new Int16Array(bytes, 44);
  for (let i = 0; i < original.length; i++) {
    assert.equal(samples[i * 11], toInt16(original.getChannelData(0)[i]));
    assert.equal(samples[i * 11 + 1], toInt16(original.getChannelData(1)[i]));
    assert.equal(samples[i * 11 + 2], toInt16(vocal.getChannelData(0)[i]));
    assert.equal(samples[i * 11 + 3], toInt16(vocal.getChannelData(0)[i]));
    assert.equal(samples[i * 11 + 4], 0);
    assert.equal(samples[i * 11 + 5], 0);
    assert.equal(samples[i * 11 + 6], toInt16(bass.getChannelData(0)[i] ?? 0));
    assert.equal(samples[i * 11 + 7], toInt16(bass.getChannelData(1)[i] ?? 0));
    assert.equal(samples[i * 11 + 8], toInt16(original.getChannelData(0)[i]));
    assert.equal(samples[i * 11 + 9], toInt16(original.getChannelData(1)[i]));
  }
});
