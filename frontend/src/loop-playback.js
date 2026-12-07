// Media backends can report a slightly earlier time immediately after a seek,
// especially below 1x. Without this tolerance that rounding error seeks to the
// loop start again on every timeupdate and playback never advances.
export const LOOP_START_TOLERANCE_SECONDS = 0.1;
export const MIN_CUSTOM_LOOP_SECONDS = 0.1;

/**
 * Clamp a dragged loop to the media duration.
 * Very short ranges are treated as accidental clicks instead of playable loops.
 */
export const clampCustomLoopRange = (start, end, duration) => {
  const mediaDuration = Number(duration);
  const rangeStart = Number(start);
  const rangeEnd = Number(end);
  if (!(mediaDuration > 0) || !Number.isFinite(rangeStart) || !Number.isFinite(rangeEnd)) return null;
  const clampedStart = Math.min(mediaDuration, Math.max(0, rangeStart));
  const clampedEnd = Math.min(mediaDuration, Math.max(clampedStart, rangeEnd));
  if (clampedEnd - clampedStart < MIN_CUSTOM_LOOP_SECONDS) return null;
  return { start: clampedStart, end: clampedEnd, kind: "custom" };
};

/** Move a custom loop without changing its length, pinning it at media edges. */
export const moveCustomLoopRange = (range, delta, duration) => {
  const rangeDuration = range.end - range.start;
  if (!(rangeDuration > 0) || !(duration > 0) || !Number.isFinite(delta)) return null;
  const start = Math.min(
    Math.max(0, range.start + delta),
    Math.max(0, duration - rangeDuration),
  );
  return { start, end: start + rangeDuration, kind: "custom" };
};

export const shouldRestartLoop = (time, range) => {
  if (!range || !Number.isFinite(time)) return false;
  const start = Number(range.start);
  const end = Number(range.end);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return false;
  return time < start - LOOP_START_TOLERANCE_SECONDS || time >= end;
};

const nearestSortedValue = (values, target) => {
  let left = 0;
  let right = values.length - 1;
  while (left < right) {
    const mid = (left + right) >>> 1;
    if (values[mid] < target) left = mid + 1;
    else right = mid;
  }
  const hi = values[left];
  if (left === 0) return hi;
  const lo = values[left - 1];
  return Math.abs(target - lo) <= Math.abs(hi - target) ? lo : hi;
};

/**
 * Snap a waveform drag timestamp to the nearest beat (or downbeat when snapToBar is true).
 * Returns the original time when no nearby grid point exists.
 */
export const snapTimeToGrid = (time, beats, downbeats, { snapToBar = false, maxSnapSeconds = 2.5 } = {}) => {
  const value = Number(time);
  if (!Number.isFinite(value)) return time;
  const grid = snapToBar && downbeats?.length
    ? downbeats
    : beats?.length
      ? beats
      : downbeats?.length
        ? downbeats
        : null;
  if (!grid) return value;
  const candidate = Number(nearestSortedValue(grid, value));
  if (!Number.isFinite(candidate) || Math.abs(candidate - value) > maxSnapSeconds) return value;
  return candidate;
};
