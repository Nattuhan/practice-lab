import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import ffmpeg from 'ffmpeg-static';
import { expect, test } from '@playwright/test';
import { silentWav, baselineResult, baselineSession } from './fixtures.js';
import { countVoiceBeatAnchor, countVoiceSamples } from '../../frontend/src/count-voice.js';

test.beforeEach(async ({ page }) => {
  await page.route('**/results/manifest.json', route => route.fulfill({ json: [baselineSession] }));
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: { ...baselineResult, duration: 30, beats: [0, 0.5, 1, 1.5, 2] } }));
  await page.route('**/results/*/library', route => route.fulfill({ json: { tags: [], lastOpenedAt: new Date().toISOString() } }));
  await page.route('**/audio/e2e-baseline.mp3', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(30) }));
  await page.route('**/stems/e2e-baseline/*', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(30) }));
  await page.route('**/video/**', route => route.abort());
  await page.route('**/library/folders', route => route.fulfill({ json: [] }));
  await page.addInitScript(() => {
    window.__media = { stems: {}, original: null, reject: [] };
    const NativeAudio = window.Audio;
    const created = [];
    Object.defineProperty(window.__media, 'stems', { get: () => Object.fromEntries(created.filter(media => media.dataset.stem).map(media => [media.dataset.stem, media])) });
    const nativeFetch = window.fetch;
    window.fetch = (input, ...args) => {
      const name = (input instanceof Request ? input.url : String(input)).match(/\/stems\/[^/]+\/(\w+)\.(?:wav|mp3)/)?.[1];
      if (window.__media.reject.includes(name)) return Promise.resolve(new Response('', { status: 503 }));
      return nativeFetch(input, ...args);
    };
    window.Audio = function (...args) {
      const media = new NativeAudio(...args);
      created.push(media);
      const name = String(args[0]).match(/\/stems\/[^/]+\/(\w+)\.(?:wav|mp3)/)?.[1];
      if (name) window.__media.stems[name] = media;
      return media;
    };
    window.Audio.prototype = NativeAudio.prototype;
    window.__clickPeaks = [];
    const clickAnalysers = [];
    const connect = AudioNode.prototype.connect;
    AudioNode.prototype.connect = function (target, ...args) {
      const result = connect.call(this, target, ...args);
      // Observe the final audible gain buses, not a fixed channel index:
      // speech adds a channel and sound selection happens after splitting.
      if (this instanceof GainNode && target === this.context.destination) {
        const analyser = this.context.createAnalyser(); analyser.fftSize = 1024;
        const zero = this.context.createGain(); zero.gain.value = 0;
        connect.call(this, analyser); connect.call(analyser, zero); connect.call(zero, this.context.destination);
        clickAnalysers.push(analyser);
      }
      return result;
    };
    let lastClick = -1;
    const samples = new Float32Array(1024);
    setInterval(() => {
      for (const analyser of clickAnalysers) {
        analyser.getFloatTimeDomainData(samples);
        if (samples.some(value => Math.abs(value) > 0.01) && analyser.context.currentTime - lastClick > 0.25) {
          lastClick = analyser.context.currentTime;
          window.__clickPeaks.push({ contextTime: lastClick, position: window.__media.original?.currentTime ?? 0 });
        }
      }
    }, 10);
    const nativePlay = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function (...args) {
      if (this.tagName === 'AUDIO' && !this.dataset.stem) window.__media.original = this;
      const name = this.dataset.stem;
      if (name) window.__media.stems[name] = this;
      if (window.__media.reject.includes(name)) return Promise.reject(new Error('simulated unavailable stem'));
      return nativePlay.apply(this, args);
    };
  });
});

const start = async page => {
  await page.goto('/');
  await expect(page.locator('#btn-play')).toBeEnabled();
  await page.locator('#btn-play').click();
  await expect.poll(() => page.evaluate(() => Object.keys(window.__media.stems).length)).toBe(4);
};

test('3・4から始まる曲の前の空白にも1・2のクリックと読み上げを収録する', async ({ page }) => {
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
    ...baselineResult, duration: 8,
    beats: Array.from({ length: 10 }, (_, i) => 3 + i * .5), downbeats: [4, 6],
  } }));
  await page.route('**/audio/e2e-baseline.mp3', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(8) }));
  await page.addInitScript(() => {
    const create = URL.createObjectURL;
    URL.createObjectURL = blob => {
      if (blob.type === 'audio/wav') window.__alignedBlob = blob;
      return create(blob);
    };
  });
  await page.goto('/');
  await expect.poll(() => page.evaluate(() => !!window.__alignedBlob)).toBe(true);
  await expect(page.locator('#btn-play')).toBeEnabled();
  const actual = await page.evaluate(async () => {
    const bytes = await window.__alignedBlob.arrayBuffer(), view = new DataView(bytes);
    const channels = view.getUint16(22, true), rate = view.getUint32(24, true);
    const formatTag = view.getUint16(20, true), bitsPerSample = view.getUint16(34, true);
    const pcm = new Int16Array(bytes, 44);
    return { formatTag, bitsPerSample, channels, rate, pulses: [2, 2.5, 3, 3.5, 4, 4.5].map(time => {
      const start = Math.round(time * rate);
      const tick = Array.from({ length: 400 }, (_, i) => Math.abs(pcm[(start + i) * channels + channels - 1]) / 32767);
      return { tickPeak: Math.max(...tick), music: pcm[(start + 200) * channels] };
    }) };
  });
  expect(actual.formatTag).toBe(1);
  expect(actual.bitsPerSample).toBe(16);
  expect(actual.channels).toBe(11);
  for (const [index, count] of [1, 2, 3, 4, 1, 2].entries()) {
    if (count === 1) expect(actual.pulses[index].tickPeak).toBeGreaterThan(.8);
    else {
      expect(actual.pulses[index].tickPeak).toBeGreaterThan(.3);
      expect(actual.pulses[index].tickPeak).toBeLessThan(.65);
    }
    expect(actual.pulses[index].music).toBe(0);
  }
});

test('最初の検出拍より前に歌声が入る曲も、歌い出す前から数えて書き出す', async ({ page }) => {
  const source = silentWav(12);
  for (let i = Math.ceil(4.7 * 8000); i < 12 * 8000; i++) {
    source.writeInt16LE(Math.round(.1 * 32767 * Math.sin(2 * Math.PI * 220 * i / 8000)), 44 + i * 2);
  }
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
    ...baselineResult, duration: 12, tempoMode: 'constant',
    beats: Array.from({ length: 8 }, (_, i) => 8 + i * .5), downbeats: [8, 10],
  } }));
  let releaseSource;
  const sourceReady = new Promise(resolve => { releaseSource = resolve; });
  await page.route('**/audio/e2e-baseline.mp3', async route => {
    await sourceReady;
    return route.fulfill({ contentType: 'audio/wav', body: source });
  });
  let exported = null;
  await page.route('**/results/e2e-baseline/stems/export', route => {
    exported = route.request().postDataJSON();
    return route.fulfill({ status: 422, json: { detail: 'Export request captured for timing verification' } });
  });
  await page.addInitScript(() => {
    localStorage.setItem('practice_lab_v1', JSON.stringify({ clickSound: 'voice', volMetro: 100, volMusic: 0 }));
    const create = URL.createObjectURL;
    URL.createObjectURL = blob => {
      if (blob.type === 'audio/wav') window.__alignedBlob = blob;
      return create(blob);
    };
  });
  await page.goto('/');
  await page.locator('#stem-export-click').check();
  await expect(page.locator('#btn-export-stem-mix')).toBeDisabled();
  releaseSource();
  await expect.poll(() => page.evaluate(() => !!window.__alignedBlob)).toBe(true);
  const actual = await page.evaluate(async () => {
    const bytes = await window.__alignedBlob.arrayBuffer(), view = new DataView(bytes);
    const channels = view.getUint16(22, true), rate = view.getUint32(24, true), pcm = new Int16Array(bytes, 44);
    return { rate, peaks: [4, 4.5, 5, 5.5, 6, 6.5, 7, 7.5, 8].map(time => {
      const start = Math.round(time * rate);
      return Math.max(...Array.from({ length: 400 }, (_, i) => Math.abs(pcm[(start + i) * channels + channels - 1]) / 32767));
    }) };
  });
  for (const [index, count] of [1,2,3,4,1,2,3,4,1].entries()) {
    if (count === 1) expect(actual.peaks[index]).toBeGreaterThan(.8);
    else {
      expect(actual.peaks[index]).toBeGreaterThan(.3);
      expect(actual.peaks[index]).toBeLessThan(.65);
    }
  }
  await page.locator('#btn-metro').click();
  await page.locator('#btn-play').click();
  // Both clicks are after four seconds of playback; allow CI audio startup
  // overhead as well, without relaxing the expected audible timing or count.
  await expect.poll(() => page.evaluate(() => window.__clickPeaks.filter(peak => peak.position > 3.9 && peak.position < 4.7).length), { timeout: 15000 }).toBeGreaterThanOrEqual(2);
  await page.locator('#btn-play').click();
  await page.locator('#stem-export-click').check();
  await page.locator('#btn-export-stem-mix').click();
  await expect.poll(() => exported?.clickTimes?.length).toBe(16);
  expect(exported.clickTimes.slice(0, 9)).toEqual([4,4.5,5,5.5,6,6.5,7,7.5,8]);
  expect(exported.clickCounts.slice(0, 9)).toEqual([1,2,3,4,1,2,3,4,1]);
});

test('テンポ変化の前後で現在BPMと拍子の表示が切り替わる', async ({ page }) => {
  const slow = Array.from({ length: 21 }, (_, i) => i * .8);
  const fast = Array.from({ length: 37 }, (_, i) => 16 + (i + 1) * .375);
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
    ...baselineResult, duration: 30, tempoMode: 'variable', bpm: 160,
    beats: [...slow, ...fast],
    downbeats: [...Array.from({length: 5}, (_, i) => i * 3.2), ...Array.from({length: 13}, (_, i) => 16 + i * 1.125)],
  } }));
  await start(page);
  await page.locator('#btn-play').click();
  await expect(page.locator('#meta-bpm')).toHaveText('75');
  await expect(page.locator('#meta-meter')).toHaveText('4拍子');
  await expect(page.locator('#meta-tempo-range')).toHaveText('テンポ変化 75–160 BPM');
  await page.evaluate(() => { window.__media.original.currentTime = 20; });
  await expect(page.locator('#meta-bpm')).toHaveText('160');
  await expect(page.locator('#meta-meter')).toHaveText('3拍子');
  await page.evaluate(() => { window.__media.original.currentTime = 2; });
  await expect(page.locator('#meta-bpm')).toHaveText('75');
  await expect(page.locator('#meta-meter')).toHaveText('4拍子');
});

test('波形をクリックした後も左右キーで5秒スキップできる', async ({ page }) => {
  await start(page);
  await page.locator('#btn-play').click();
  const waveform = page.locator('#waveform');
  const bounds = await waveform.boundingBox();
  await waveform.click({ position: { x: bounds.width / 2, y: bounds.height / 2 } });
  await expect(waveform).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(15, 1);
  await page.keyboard.press('ArrowLeft');
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(10, 1);
  await page.keyboard.press('ArrowRight');
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(15, 1);
  // Focusing a real control must still reserve its arrow keys for that control.
  await page.locator('#playback-rate').focus();
  await page.keyboard.press('ArrowLeft');
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(15, 1);
});

test('ボタンのクリックやスライダーのドラッグ後も再生ショートカットを使える', async ({ page }) => {
  await start(page);
  const play = page.locator('#btn-play');
  const position = () => page.evaluate(() => window.__media.original.currentTime);
  await play.click();
  await page.evaluate(() => { window.__media.original.currentTime = 10; });
  await page.keyboard.press('ArrowRight');
  await expect.poll(position).toBeCloseTo(15, 1);

  const volume = page.locator('#vol-music');
  const bounds = await volume.boundingBox();
  await page.mouse.move(bounds.x + bounds.width * 0.8, bounds.y + bounds.height / 2);
  await page.mouse.down();
  await page.mouse.move(bounds.x + bounds.width * 0.4, bounds.y + bounds.height / 2, { steps: 4 });
  await page.mouse.move(bounds.x + bounds.width * 0.4, bounds.y - 10);
  await page.mouse.up();
  const draggedVolume = await volume.inputValue();
  expect(Number(draggedVolume)).toBeLessThan(60);
  await page.keyboard.press('ArrowLeft');
  await expect.poll(position).toBeCloseTo(10, 1);
  await expect(volume).toHaveValue(draggedVolume);
  await page.keyboard.press('Space');
  await expect.poll(() => page.evaluate(() => window.__media.original.paused)).toBe(false);

  await play.click();
  await play.focus();
  await page.keyboard.press('Tab');
  const restart = page.locator('#btn-restart');
  await expect(restart).toBeFocused();
  await page.keyboard.press('Space');
  await expect.poll(position).toBeLessThan(2);
});

test('0.5倍速では左右カーソルキーで2.5秒ずつ移動する', async ({ page }) => {
  await start(page);
  await page.locator('#btn-play').click();
  await page.locator('#playback-rate').fill('0.5');
  await page.evaluate(() => { window.__media.original.currentTime = 15; });
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(15, 1);
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press('ArrowLeft');
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(12.5, 1);
  await page.keyboard.press('ArrowRight');
  await expect.poll(() => page.evaluate(() => window.__media.original.currentTime)).toBeCloseTo(15, 1);
});

const originalVolume = page => page.evaluate(() => window.__media.original?.volume);

for (const rejected of [['vocals'], ['vocals', 'drums', 'bass', 'other']]) {
  test(`${rejected.length}パートの失敗を表示し元音源へ戻り、再試行できる`, async ({ page }) => {
    let blocked = true;
    await page.route('**/stems/e2e-baseline/*', route => {
      const name = route.request().url().match(/\/(\w+)\.(?:wav|mp3)/)?.[1];
      return blocked && rejected.includes(name) ? route.fulfill({ status: 503, body: '' })
        : route.fulfill({ contentType: 'audio/wav', body: silentWav(30) });
    });
    await start(page);
    await expect(page.locator('#stem-status')).toContainText('再生できません');
    await expect.poll(() => originalVolume(page)).toBeGreaterThan(0);
    expect(await page.evaluate(() => Object.values(window.__media.stems).every(media => media.muted && media.paused))).toBe(true);
    blocked = false;
    await page.locator('#btn-retry-stems').click();
    await expect(page.locator('#stem-status')).toContainText('自動同期');
    await expect.poll(() => originalVolume(page)).toBe(0);
    expect(await page.evaluate(() => Object.values(window.__media.stems).every(media => !media.muted && !media.paused))).toBe(true);
  });
}

test('全パートミュート後の音量変更と再生再開でも元音源を鳴らさない', async ({ page }) => {
  await start(page);
  await expect(page.locator('#stem-status')).toContainText('自動同期');
  for (const name of ['vocals', 'drums', 'bass', 'other']) await page.locator(`#stem-${name}-enabled`).click();
  await page.locator('#vol-music').fill('80');
  await expect(page.locator('#stem-status')).toContainText('全パートをミュート');
  await expect.poll(() => originalVolume(page)).toBe(0);
  await page.locator('#btn-play').click();
  await page.locator('#btn-play').click();
  await expect.poll(() => originalVolume(page)).toBe(0);
  expect(await page.evaluate(() => Object.values(window.__media.stems).every(media => media.paused && media.muted))).toBe(true);
});

test('パートと元音源の読み込み復帰時に同期し直す', async ({ page }) => {
  await start(page);
  await expect(page.locator('#stem-status')).toContainText('自動同期');
  for (const target of ['drums', 'original']) {
    await expect.poll(() => page.evaluate(() => Object.values(window.__media.stems).every(media => !media.seeking))).toBe(true);
    await page.evaluate(target => {
      const media = target === 'original' ? window.__media.original : window.__media.stems[target];
      window.__readyDescriptors ??= new Map();
      window.__readyDescriptors.set(media, Object.getOwnPropertyDescriptor(media, 'readyState'));
      Object.defineProperty(media, 'readyState', { configurable: true, get: () => 2 });
      media.dispatchEvent(new Event('waiting'));
    }, target);
    await expect(page.locator('#stem-status')).toContainText('読み込み待ち');
    expect(await page.evaluate(() => Object.values(window.__media.stems).every(media => media.paused && media.muted))).toBe(true);
    await page.evaluate(target => {
      const media = target === 'original' ? window.__media.original : window.__media.stems[target];
      const descriptor = window.__readyDescriptors.get(media);
      if (descriptor) Object.defineProperty(media, 'readyState', descriptor);
      else delete media.readyState;
      media.dispatchEvent(new Event(target === 'original' ? 'playing' : 'canplay'));
    }, target);
    await expect(page.locator('#stem-status')).toContainText('自動同期');
    await expect.poll(() => page.evaluate(() => Math.max(...Object.values(window.__media.stems).map(media => Math.abs(media.currentTime - window.__media.original.currentTime))))).toBeLessThan(0.15);
  }
});

test('再生せず曲を開くだけで最後に開いた日時を保存し、練習状態を表示しない', async ({ page }) => {
  const updates = [];
  await page.route('**/results/*/library', route => {
    updates.push(route.request().postDataJSON());
    return route.fulfill({ json: { tags: [], lastOpenedAt: '2026-09-08T12:00:00Z' } });
  });
  await page.goto('/');
  await expect.poll(() => updates.length).toBe(1);
  expect(updates[0]).toEqual({ opened: true });
  await expect(page.locator('#session-filter')).toHaveCount(0);
  await expect(page.locator('#session-sort')).toHaveValue('recent');
  await expect(page.locator('.si-meta')).not.toContainText('練習');
  expect(await page.evaluate(() => window.__media.original)).toBeNull();
  await page.locator('#session-sort').selectOption('title');
  await page.reload();
  await expect(page.locator('#session-sort')).toHaveValue('title');
});

test('画面描画が停止してもクリック音が続き、停止時には止まる', async ({ page }) => {
  await start(page);
  await page.evaluate(() => { window.requestAnimationFrame = () => 0; });
  await page.locator('#btn-metro').click();
  await expect.poll(() => page.evaluate(() => window.__clickPeaks.length)).toBeGreaterThanOrEqual(3);
  await page.locator('#btn-play').click();
  await page.waitForTimeout(100);
  const count = await page.evaluate(() => window.__clickPeaks.length);
  await page.waitForTimeout(650);
  expect(await page.evaluate(() => window.__clickPeaks.length)).toBe(count);
});

for (const sectionLoop of [false, true]) {
test(`0.75倍速の${sectionLoop ? '区間' : '全曲'}ループで毎周クリック音が続く`, async ({ page }) => {
  const beats = [0.2, 0.6, 1, 1.4, 1.8];
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
    ...baselineResult, duration: 2, beats, assets: {},
    sections: [{ ...baselineResult.sections[0], start_time: 0.15, end_time: 1.9 }],
  } }));
  await page.route('**/audio/e2e-baseline.mp3', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(2) }));
  await page.addInitScript(() => {
    window.__wraps = 0;
  });
  await page.goto('/');
  await expect(page.locator('#btn-play')).toBeEnabled();
  await page.locator('#playback-rate').fill('0.75');
  await page.locator('#btn-loop').click();
  if (sectionLoop) {
    await page.getByRole('button', { name: '曲構成', exact: true }).click();
    await page.locator('.sec-row').first().click();
  }
  await page.locator('#btn-metro').click();
  if (!sectionLoop) await page.locator('#btn-play').click();
  await page.evaluate(() => {
    let previous = 0;
    window.__media.original.addEventListener('timeupdate', () => {
      const current = window.__media.original.currentTime;
      if (current < previous - 0.5) window.__wraps++;
      previous = current;
    });
  });
  await expect.poll(() => page.evaluate(() => window.__wraps), { timeout: 22000 }).toBeGreaterThanOrEqual(5);
  await page.locator('#btn-play').click();
  const clicks = await page.evaluate(() => window.__clickPeaks);
  expect(clicks.length).toBeGreaterThanOrEqual(24);
  for (const click of clicks) {
    expect(Math.min(...beats.map(beat => Math.abs(beat - click.position)))).toBeLessThan(0.12);
  }
});

}

test('モバイルではパート操作まで追加音源を読み込まず、準備中のリセットで再生しない', async ({ page }) => {
  await page.setViewportSize({ width: 480, height: 900 });
  let loads = 0;
  await page.route('**/stems/e2e-baseline/*', async route => {
    loads++;
    await new Promise(resolve => setTimeout(resolve, 150));
    await route.fulfill({ contentType: 'audio/wav', body: silentWav(30) });
  });
  await page.goto('/');
  await expect(page.locator('#btn-play')).toBeEnabled();
  expect(loads).toBe(0);
  await page.locator('#btn-play').click();
  await page.locator('#stem-drums-enabled').click();
  await expect.poll(() => loads).toBeGreaterThan(0);
  await page.locator('#btn-reset-stem-mix').click();
  await page.waitForTimeout(800);
  expect(await page.evaluate(() => Object.values(window.__media.stems).every(media => media.paused))).toBe(true);
  await expect.poll(() => originalVolume(page)).toBeGreaterThan(0);
});

for (const rate of [0.75, 1]) {
  test(`読み上げクリックを${rate}倍速で再生し停止できる`, async ({ page }) => {
    const beats = Array.from({ length: 14 }, (_, i) => .1 + i * .36);
    await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
      ...baselineResult, duration: 5.2, beats, downbeats: [beats[0], beats[4], beats[6], beats[10]], assets: {},
    } }));
    await page.route('**/audio/e2e-baseline.mp3', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(5.2) }));
    await page.addInitScript(() => localStorage.setItem('practice_lab_v1', JSON.stringify({ clickSound: 'voice', volMetro: 100, volMusic: 0 })));
    await page.goto('/');
    await expect(page.locator('#btn-play')).toBeEnabled();
    await page.locator('#playback-rate').fill(String(rate));
    await page.locator('#btn-metro').click();
    await page.locator('#btn-play').click();
    await expect.poll(() => page.evaluate(beats => new Set(window.__clickPeaks.map(peak => {
      const distances = beats.map(beat => Math.abs(beat - peak.position));
      return distances.indexOf(Math.min(...distances));
    })).size, beats)).toBeGreaterThanOrEqual(4);
    expect(await page.evaluate(() => window.__media.original.playbackRate)).toBe(rate);
    const spokenIntervals = await page.evaluate(beats => {
      const firstByBeat = new Map();
      for (const peak of window.__clickPeaks) {
        const distances = beats.map(beat => Math.abs(beat - peak.position));
        const index = distances.indexOf(Math.min(...distances));
        if (distances[index] < .12 && !firstByBeat.has(index)) firstByBeat.set(index, peak.contextTime);
      }
      const times = [...firstByBeat.entries()].sort(([a], [b]) => a - b).slice(0, 4)
        .map(([, time]) => time);
      return times.slice(1).map((time, index) => time - times[index]);
    }, beats);
    expect(spokenIntervals.reduce((sum, interval) => sum + interval, 0) / spokenIntervals.length)
      .toBeCloseTo(.36 / rate, 1);
    await page.locator('#btn-play').click();
    await page.waitForTimeout(150);
    const count = await page.evaluate(() => window.__clickPeaks.length);
    await page.waitForTimeout(400);
    expect(await page.evaluate(() => window.__clickPeaks.length)).toBe(count);
  });
}

const simulateBluetoothOutput = async page => {
  await page.addInitScript(() => {
    window.__output = { transport: 'bluetooth', name: 'Test headphones' };
    window.practiceLabDesktop = {
      onUpdateStatus: () => () => {},
      getAudioOutput: async () => window.__output,
      getSettings: async () => ({ platform: 'darwin', cloud: {}, version: 'test' }),
    };
    Object.defineProperty(AudioContext.prototype, 'outputLatency', { get: () => .28 });
    Object.defineProperty(AudioContext.prototype, 'baseLatency', { get: () => .006 });
    AudioContext.prototype.getOutputTimestamp = () => ({ contextTime: 0, performanceTime: 0 });
  });
};
const presentationGap = page => page.evaluate(() => window.__media.original.currentTime
  - Number(document.querySelector('#time-cur').dataset.seconds));

test('Bluetooth補正はカーソルと時計を遅らせ、アイコンから設定・保存・再起動できる', async ({ page }) => {
  await simulateBluetoothOutput(page);
  await start(page);
  await expect(page.locator('#bluetooth-sync-status')).toBeVisible();
  await expect.poll(() => presentationGap(page)).toBeGreaterThan(.24);
  expect(await presentationGap(page)).toBeLessThan(.34);
  const cursorGap = await page.locator('#waveform [part="cursor"]').evaluate(cursor => {
    const width = cursor.parentElement.getBoundingClientRect().width;
    const time = parseFloat(cursor.style.left) / 100 * 30;
    return { width, difference: window.__media.original.currentTime - time };
  });
  expect(cursorGap.width).toBeGreaterThan(0);
  expect(cursorGap.difference).toBeGreaterThan(.24);
  expect(cursorGap.difference).toBeLessThan(.34);
  await page.locator('#bluetooth-sync-status').hover();
  await expect(page.locator('#bluetooth-sync-tooltip')).toBeVisible();
  await expect(page.locator('#bluetooth-sync-tooltip')).toContainText('286 ms');
  await page.screenshot({ path: test.info().outputPath('bluetooth-sync-indicator.png') });
  await page.locator('#bluetooth-sync-status').click();
  await expect(page.locator('#settings-title')).toHaveText('再生・同期');
  await expect(page.locator('#settings-sync-mode')).toHaveValue('auto');
  await page.screenshot({ path: test.info().outputPath('bluetooth-sync-settings.png') });
  await page.locator('#settings-sync-mode').selectOption('manual');
  await page.locator('#settings-sync-manual').fill('400');
  await page.locator('#settings-save').click();
  await expect.poll(() => presentationGap(page)).toBeGreaterThan(.36);
  await page.reload();
  await expect(page.locator('#btn-play')).toBeEnabled();
  await page.locator('#btn-play').click();
  await expect(page.locator('#bluetooth-sync-status')).toHaveAttribute('aria-label', /400 ms/);
  await expect.poll(() => presentationGap(page)).toBeGreaterThan(.36);
  await page.locator('#bluetooth-sync-status').click();
  await page.locator('#settings-sync-mode').selectOption('off');
  await page.locator('#settings-save').click();
  await expect(page.locator('#bluetooth-sync-status')).toBeHidden();
  await expect.poll(() => presentationGap(page)).toBeLessThan(.06);
});

test('Bluetoothから内蔵出力へ戻すと自動で補正解除し、速度変更でも音声時計を変えない', async ({ page }) => {
  await simulateBluetoothOutput(page);
  await start(page);
  await page.locator('#playback-rate').evaluate(el => { el.value = '.5'; el.dispatchEvent(new Event('input')); });
  await expect.poll(() => presentationGap(page)).toBeGreaterThan(.11);
  await expect.poll(() => presentationGap(page)).toBeLessThan(.18);
  expect(await page.evaluate(() => window.__media.original.playbackRate)).toBe(.5);
  await page.evaluate(() => { window.__output = { transport: 'builtin', name: 'Internal speakers' }; window.dispatchEvent(new Event('focus')); });
  await expect(page.locator('#bluetooth-sync-status')).toBeHidden();
  await expect.poll(() => presentationGap(page)).toBeLessThan(.05);
  expect(await page.evaluate(() => window.__media.original.playbackRate)).toBe(.5);
});


test('Bluetooth補正した映像と表示が速度変更・区間ループ・停止後も一致する', async ({ page }) => {
  test.setTimeout(30000);
  const temporary = mkdtempSync(path.join(tmpdir(), 'practice-lab-sync-'));
  let movie;
  try {
    const file = path.join(temporary, 'clock.mp4');
    execFileSync(ffmpeg, ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=30',
      '-t', '8', '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', file]);
    movie = readFileSync(file);
  } finally { rmSync(temporary, { recursive: true, force: true }); }
  await page.route('**/video/**', route => {
    const range = route.request().headers().range?.match(/bytes=(\d+)-(\d*)/);
    if (!range) return route.fulfill({ contentType: 'video/mp4', headers: { 'accept-ranges': 'bytes' }, body: movie });
    const start = Number(range[1]), end = range[2] ? Math.min(Number(range[2]), movie.length - 1) : movie.length - 1;
    return route.fulfill({ status: 206, contentType: 'video/mp4', headers: {
      'accept-ranges': 'bytes', 'content-range': `bytes ${start}-${end}/${movie.length}`,
    }, body: movie.subarray(start, end + 1) });
  });
  await page.route('**/results/e2e-baseline.json', route => route.fulfill({ json: {
    ...baselineResult, duration: 8, beats: [0, .5, 1, 1.5, 2],
    sections: [{ ...baselineResult.sections[0], start_time: 1, end_time: 2.5 }],
  } }));
  await page.route('**/audio/e2e-baseline.mp3', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(8) }));
  await page.route('**/stems/e2e-baseline/*', route => route.fulfill({ contentType: 'audio/wav', body: silentWav(8) }));
  await simulateBluetoothOutput(page);
  await start(page);
  await expect.poll(() => page.evaluate(() => document.querySelector('#video-player').readyState)).toBeGreaterThanOrEqual(3);
  await expect.poll(() => presentationGap(page)).toBeGreaterThan(.24);
  const videoGap = () => page.evaluate(() => Math.abs(document.querySelector('#video-player').currentTime
    - Number(document.querySelector('#time-cur').dataset.seconds)));
  await expect.poll(videoGap).toBeLessThan(.1);
  await page.locator('#playback-rate').fill('0.75');
  await page.locator('#btn-loop').click();
  await page.getByRole('button', { name: '曲構成', exact: true }).click();
  await page.locator('.sec-row').first().click();
  const samples = await page.evaluate(async () => {
    const samples = [], start = performance.now();
    await new Promise(resolve => {
      const sample = () => {
        const video = document.querySelector('#video-player'), audio = window.__media.original;
        samples.push({ at: performance.now(), audio: audio.currentTime, view: Number(document.querySelector('#time-cur').dataset.seconds), video: video.currentTime, seeking: video.seeking, paused: video.paused, rate: video.playbackRate, ready: video.readyState });
        if (performance.now() - start < 6500) requestAnimationFrame(sample); else resolve();
      };
      sample();
    });
    return samples;
  });
  const wraps = samples.filter((item, i) => i && item.view < samples[i - 1].view - .5);
  expect(wraps.length).toBeGreaterThanOrEqual(2);
  const stable = samples.filter((item, i) => i > 30 && !item.seeking
    && wraps.every(wrap => Math.abs(item.at - wrap.at) > 200));
  expect(stable.length).toBeGreaterThan(60);
  await test.info().attach('presentation-samples', { body: JSON.stringify(samples), contentType: 'application/json' });
  expect(Math.max(...stable.map(item => Math.abs(item.video - item.view)))).toBeLessThan(.15);
  await page.locator('#btn-play').click();
  await expect.poll(() => presentationGap(page)).toBeLessThan(.03);
  await expect.poll(videoGap).toBeLessThan(.05);
  expect(await page.evaluate(() => document.querySelector('#video-player').paused)).toBe(true);
});
