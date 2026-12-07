import assert from "node:assert/strict";
import test from "node:test";

import { filterLibraryItems, sortLibraryItems } from "../src/library.js";
import { clampCustomLoopRange, moveCustomLoopRange, shouldRestartLoop, snapTimeToGrid } from "../src/loop-playback.js";
import { mutateSectionDraft, normalizeSectionDraft, splitSectionAtBar } from "../src/section-editor.js";
import { mediaSyncAction, planStemPlayback, stemGroupSyncAction } from "../src/playback-sync.js";
import { formatBytes } from "../src/storage.js";
import { extractWaveformPeaks } from "../src/waveform-peaks.js";
import { videoClickAction } from "../src/video-gestures.js";

const sessions = [
  { id: "a", title: "Beta", tags: ["ライブ"], date: "2026-01-01", lastOpenedAt: null },
  { id: "b", title: "Alpha", tags: [], date: "2026-02-01", lastOpenedAt: "2026-03-01T00:00:00Z" },
];

test("ループ開始直後のメディア時刻の丸め誤差を再シークしない", () => {
  const range = { start: 29.042, end: 38.723 };
  assert.equal(shouldRestartLoop(29.0, range), false);
  assert.equal(shouldRestartLoop(28.8, range), true);
  assert.equal(shouldRestartLoop(38.723, range), true);
});

test("ドラッグ範囲を曲内に収め、誤クリック相当の短い範囲を無視する", () => {
  assert.deepEqual(clampCustomLoopRange(-2, 12, 10), { start: 0, end: 10, kind: "custom" });
  assert.equal(clampCustomLoopRange(3, 3.05, 10), null);
});

test("ドラッグ範囲の長さを保ったまま曲端で止める", () => {
  const range = { start: 3, end: 5 };
  assert.deepEqual(moveCustomLoopRange(range, 10, 8), { start: 6, end: 8, kind: "custom" });
  assert.deepEqual(moveCustomLoopRange(range, -10, 8), { start: 0, end: 2, kind: "custom" });
});

test("ライブラリを曲名・タグで絞り込める", () => {
  assert.deepEqual(filterLibraryItems(sessions, { query: "ライブ" }).map(item => item.id), ["a"]);
  assert.deepEqual(filterLibraryItems(sessions, { query: "beta" }).map(item => item.id), ["a"]);
});

test("ライブラリを最後に開いた順と曲名順に並べられる", () => {
  assert.deepEqual(sortLibraryItems(sessions, "recent").map(item => item.id), ["b", "a"]);
  assert.deepEqual(sortLibraryItems(sessions, "title").map(item => item.id), ["b", "a"]);
});

test("セクションを連続した小節範囲のまま分割・結合できる", () => {
  const split = mutateSectionDraft([{ label: "verse", startBar: 1, endBar: 4 }], 0, "split");
  assert.deepEqual(split.map(item => [item.startBar, item.endBar]), [[1, 2], [3, 4]]);
  const merged = mutateSectionDraft(split, 0, "merge");
  assert.deepEqual(merged.map(item => [item.startBar, item.endBar]), [[1, 4]]);
});

test("自動解析の重複と末尾の空白を連続した小節範囲へ補正する", () => {
  const normalized = normalizeSectionDraft([
    { label: "start", startBar: 1, endBar: 2 },
    { label: "verse", startBar: 1, endBar: 8 },
    { label: "chorus", startBar: 9, endBar: 11 },
  ], 12);

  assert.deepEqual(normalized.map(section => [section.startBar, section.endBar]), [[1, 2], [3, 8], [9, 12]]);
});

test("容量を読みやすい単位へ変換する", () => {
  assert.equal(formatBytes(1024), "1.00 KB");
  assert.equal(formatBytes(10 * 1024 * 1024), "10.0 MB");
});

test("スマホはパート操作まで元音源1本で軽量再生する", () => {
  const stemNames = ["vocals", "drums", "bass", "other"];
  const mix = { vocals: 100, drums: 100, bass: 100, other: 100 };
  assert.deepEqual(planStemPlayback({ stemNames, mix, mobile: true, activated: false }), {
    useOriginalMix: true,
    activeStems: [],
  });
  assert.deepEqual(planStemPlayback({ stemNames, mix: { ...mix, vocals: 0 }, mobile: true, activated: true }), {
    useOriginalMix: false,
    activeStems: ["drums", "bass", "other"],
  });
});

test("動画の小さなズレは速度で滑らかに補正し、大きなズレは再シークする", () => {
  const soft = mediaSyncAction({ masterTime: 10, mediaTime: 10.08, playbackRate: 1 });
  assert.equal(soft.seekTo, null);
  assert.ok(soft.playbackRate < 1);

  const hard = mediaSyncAction({ masterTime: 10, mediaTime: 10.3, playbackRate: 1, hardDriftSeconds: 0.2 });
  assert.equal(hard.seekTo, 10);
  assert.equal(hard.playbackRate, 1);
});

test("ステムは個別に速度を変えず全パートを同時刻へ一括同期する", () => {
  const small = stemGroupSyncAction({
    masterTime: 10,
    mediaTimes: [10.03, 9.96, 10.02, 10.01],
    playbackRate: 1,
  });
  assert.equal(small.seekTo, null);
  assert.equal(small.playbackRate, 1);

  const drifted = stemGroupSyncAction({
    masterTime: 10,
    mediaTimes: [10.09, 9.98, 10.01, 10.02],
    playbackRate: 1,
  });
  assert.equal(drifted.seekTo, 10);
  assert.equal(drifted.playbackRate, 1);

  const continuousPlayback = stemGroupSyncAction({
    masterTime: 10,
    mediaTimes: [10.31, 9.98, 10.01, 10.02],
    playbackRate: 1,
    allowResync: false,
  });
  assert.equal(continuousPlayback.seekTo, null);
  assert.equal(continuousPlayback.playbackRate, 1);
});

test("実音源のサンプルから表示用波形を生成する", () => {
  const channel = Float32Array.from([0, .1, -.2, .4, -.8, .2, -.1, 0]);
  const peaks = extractWaveformPeaks({
    numberOfChannels: 1,
    length: channel.length,
    getChannelData: () => channel,
  }, 4);
  assert.equal(peaks.length, 4);
  assert.ok(peaks[2] > peaks[0]);
  assert.equal(Math.max(...peaks), 1);
});

test("動画のダブルクリックはPCで全画面、タッチ端末で左右移動にする", () => {
  assert.equal(videoClickAction({ pendingSingleClick: false, coarsePointer: false }), "wait");
  assert.equal(videoClickAction({ pendingSingleClick: true, coarsePointer: false }), "fullscreen");
  assert.equal(videoClickAction({ pendingSingleClick: true, coarsePointer: true }), "seek");
});

test("編集の区切りは小節数の比率でなく生成結果の時刻を保つ", async () => {
  const { sectionBoundaryTimes, nearestSectionBoundary } = await import('../src/section-editor.js');
  const data = { total_bars: 6, duration: 20, sections: [
    { start_bar: 1, end_bar: 1, start_time: 0, end_time: .4 },
    { start_bar: 2, end_bar: 3, start_time: .4, end_time: 12 },
    { start_bar: 4, end_bar: 6, start_time: 12, end_time: 20 },
  ] };
  const times = sectionBoundaryTimes(data);
  assert.equal(times[0], 0);
  assert.equal(times[1], .4);
  assert.equal(times[3], 12);
  assert.equal(times[6], 20);
  assert.equal(nearestSectionBoundary(times, 11.9), 3);
  assert.deepEqual(sectionBoundaryTimes({ ...data, sectionBoundaryTimes: times, sections: [] }), times);
});

test("波形ドラッグ時刻を拍または小節頭へスナップする", () => {
  const beats = [0.5, 1.0, 1.5, 2.0, 2.5];
  const downbeats = [0.5, 2.5];
  assert.equal(snapTimeToGrid(1.18, beats, downbeats), 1.0);
  assert.equal(snapTimeToGrid(1.32, beats, downbeats), 1.5);
  assert.equal(snapTimeToGrid(1.8, beats, downbeats, { snapToBar: true }), 2.5);
  assert.equal(snapTimeToGrid(10.0, beats, downbeats), 10.0);
});

test("再生位置の小節が選択セクション内ならそこで分割し、外なら中央で分割する", () => {
  const draft = [{ label: "verse", startBar: 1, endBar: 8 }];
  const atPlayhead = splitSectionAtBar(draft, 0, 3);
  assert.deepEqual(atPlayhead.map(s => [s.startBar, s.endBar]), [[1, 2], [3, 8]]);
  const fallback = splitSectionAtBar(draft, 0, 1);
  assert.deepEqual(fallback.map(s => [s.startBar, s.endBar]), [[1, 4], [5, 8]]);
});
