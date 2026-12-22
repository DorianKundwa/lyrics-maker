/**
 * Lyric Editor — Shared State, Undo/Redo Stack, Time Helpers
 * Exposes: window.LE
 */
(function () {
  'use strict';

  const MAX_UNDO = 50;

  window.LE = {
    // ── State ────────────────────────────────────────────────────────────────
    jobId:            null,
    segments:         [],     // [{index, start, end, text, y_offset, words}]
    originalSegments: null,
    totalDuration:    0,
    fontName:         'NEDO',
    fontSize:         90,
    selectedIndex:    -1,
    filterQuery:      '',

    // ── Internal ─────────────────────────────────────────────────────────────
    _undoStack:        [],
    _redoStack:        [],
    _changeListeners:  [],
    _selectListeners:  [],

    // ── Time Helpers ─────────────────────────────────────────────────────────

    /** Convert seconds to display string "m:ss.cc" */
    toDisplay(secs) {
      const s = Math.max(0, +secs || 0);
      const m = Math.floor(s / 60);
      const rem = (s - m * 60).toFixed(2).padStart(5, '0');
      return `${m}:${rem}`;
    },

    /**
     * Parse "m:ss.cc" or "ss.cc" back to seconds.
     * Returns null when the text is not a usable time: NaN would become null in
     * JSON and poison the saved alignment (nothing can render a null start).
     */
    fromDisplay(str) {
      const t = String(str || '').trim();
      if (!t) return 0;
      const parts = t.split(':');
      if (parts.length === 2) {
        const mins = parseFloat(parts[0]);
        const secs = parseFloat(parts[1]);
        if (!isFinite(mins) || !isFinite(secs)) return null;
        return Math.max(0, mins * 60 + secs);
      }
      const secs = parseFloat(t);
      if (!isFinite(secs)) return null;
      return Math.max(0, secs);
    },

    // ── Undo / Redo ──────────────────────────────────────────────────────────

    _snap() {
      return JSON.stringify(this.segments);
    },

    /** `before` lets a drag record the state it started from, once it changed. */
    pushUndo(before) {
      this._undoStack.push(before ?? this._snap());
      if (this._undoStack.length > MAX_UNDO) this._undoStack.shift();
      this._redoStack = [];
      this._syncUndoBtns();
    },

    /** Persist like any other edit; LE_Actions loads after this file. */
    _autoSave() {
      if (typeof LE_Actions !== 'undefined') LE_Actions.scheduleAutoSave();
    },

    undo() {
      if (!this._undoStack.length) return;
      this._redoStack.push(this._snap());
      this.segments = JSON.parse(this._undoStack.pop());
      this._syncUndoBtns();
      this.notify();
      this._autoSave();
    },

    redo() {
      if (!this._redoStack.length) return;
      this._undoStack.push(this._snap());
      this.segments = JSON.parse(this._redoStack.pop());
      this._syncUndoBtns();
      this.notify();
      this._autoSave();
    },

    _syncUndoBtns() {
      const u = document.getElementById('leUndo');
      const r = document.getElementById('leRedo');
      if (u) u.disabled = !this._undoStack.length;
      if (r) r.disabled = !this._redoStack.length;
    },

    // ── Event Bus ────────────────────────────────────────────────────────────

    /** Register a listener called with (segments) on any data change */
    onChange(fn) { this._changeListeners.push(fn); },

    /** Broadcast segment changes to all listeners */
    notify() {
      this.segments.forEach(s => this.rebaseWords(s));
      this._changeListeners.forEach(fn => fn(this.segments));
    },

    // ── Word Timings ─────────────────────────────────────────────────────────

    /**
     * Move a segment's words onto its current start/end.
     *
     * `orig_start`/`orig_end` record the span the word times belong to. Once the
     * words are mapped they are updated too, so neither the preview nor the
     * renderer (which does the same mapping) applies an edit twice.
     */
    rebaseWords(s) {
      const from = +(s.orig_start ?? s.start);
      const to = +(s.orig_end ?? s.end);
      const moved = from !== s.start || to !== s.end;
      if (moved && Array.isArray(s.words) && to > from && s.end > s.start) {
        const scale = (s.end - s.start) / (to - from);
        const map = t => this._clamp(s.start + (t - from) * scale, s.start, s.end);
        s.words = s.words.map(w =>
          (typeof w.start === 'number' && typeof w.end === 'number')
            ? { ...w, start: map(w.start), end: map(w.end) }
            : w);
      }
      s.orig_start = s.start;
      s.orig_end = s.end;
    },

    _clamp(t, low, high) {
      return +Math.min(high, Math.max(low, t)).toFixed(3);
    },

    /** True when the word timings still spell the (possibly edited) line. */
    wordsMatchText(s) {
      if (!Array.isArray(s.words) || !s.words.length) return false;
      const plain = v => String(v || '').replace(/\s+/g, '');
      return plain(s.words.map(w => w.word || w.text || '').join('')) === plain(s.text);
    },

    /** Register a listener called with (index) on row selection */
    onSelect(fn) { this._selectListeners.push(fn); },

    /** Select a segment; notifies all selection listeners */
    select(i) {
      this.selectedIndex = i;
      this._selectListeners.forEach(fn => fn(i));
    },

    // ── Segment CRUD ─────────────────────────────────────────────────────────

    _reindex() {
      this.segments.forEach((s, idx) => { s.index = idx; });
    },

    addSegment(atTime) {
      const start = Math.max(0, +(atTime || 0).toFixed(2));
      const end = +(start + 2.0).toFixed(2);
      this.pushUndo();
      const seg = { index: 0, start, end, text: 'New lyric', x_offset: 0, y_offset: 0 };
      this.segments.push(seg);
      this.segments.sort((a, b) => a.start - b.start);
      this._reindex();
      const idx = this.segments.indexOf(seg);
      this.selectedIndex = idx;
      this.notify();
      this.select(idx);
      this._autoSave();
    },

    deleteSegment(i) {
      if (i < 0 || i >= this.segments.length) return;
      this.pushUndo();
      this.segments.splice(i, 1);
      this._reindex();
      this.selectedIndex = Math.min(i, this.segments.length - 1);
      this.notify();
      this._autoSave();
    },

    splitSegment(i, atTime) {
      const seg = this.segments[i];
      if (!seg) return;
      const mid = (seg.start + seg.end) / 2;
      const splitAt = +((atTime > seg.start + 0.1 && atTime < seg.end - 0.1) ? atTime : mid).toFixed(2);
      if (splitAt <= seg.start + 0.05 || splitAt >= seg.end - 0.05) return;

      this.pushUndo();
      this.rebaseWords(seg);
      const words = String(seg.text || '').trim().split(/\s+/).filter(Boolean);
      const timed = this.wordsMatchText(seg) && seg.words.length === words.length;
      // With word timings the text is cut where the voice is; without them the
      // words are shared out in proportion to the time on each side.
      const before = timed
        ? seg.words.filter(w => (w.start + w.end) / 2 < splitAt).length
        : Math.round(words.length * (splitAt - seg.start) / Math.max(0.01, seg.end - seg.start));
      const cut = Math.max(1, Math.min(words.length - 1, before));
      const textA = words.length > 1 ? words.slice(0, cut).join(' ') : seg.text;
      const textB = words.length > 1 ? words.slice(cut).join(' ') : seg.text;

      const fit = (list, low, high) => list.map(w =>
        ({ ...w, start: this._clamp(w.start, low, high), end: this._clamp(w.end, low, high) }));
      const splitWords = timed && words.length > 1;

      const segB = {
        index: i + 1,
        start: splitAt,
        end: seg.end,
        orig_start: splitAt,
        orig_end: seg.end,
        text: textB,
        words: splitWords ? fit(seg.words.slice(cut), splitAt, seg.end) : [],
        x_offset: seg.x_offset || 0,
        y_offset: seg.y_offset || 0,
      };
      if (seg.outro) segB.outro = true;

      seg.words = splitWords ? fit(seg.words.slice(0, cut), seg.start, splitAt) : [];
      seg.end = splitAt;
      seg.orig_start = seg.start;
      seg.orig_end = splitAt;
      seg.text = textA;

      this.segments.splice(i + 1, 0, segB);
      this._reindex();
      this.notify();
      this.select(i + 1);
      this._autoSave();
    },

    mergeNextSegment(i) {
      if (i < 0 || i >= this.segments.length - 1) return;
      const a = this.segments[i];
      const b = this.segments[i + 1];
      this.pushUndo();
      this.rebaseWords(a);
      this.rebaseWords(b);
      const timed = this.wordsMatchText(a) && this.wordsMatchText(b);
      a.words = timed ? a.words.concat(b.words) : [];
      a.end = Math.max(a.end, b.end);
      a.orig_start = a.start;
      a.orig_end = a.end;
      a.text = [a.text, b.text].filter(Boolean).join(' ').trim();
      if (!b.outro) delete a.outro;
      this.segments.splice(i + 1, 1);
      this._reindex();
      this.notify();
      this.select(i);
      this._autoSave();
    },

    shiftAll(deltaSecs) {
      if (!deltaSecs || !this.segments.length) return;
      this.pushUndo();
      // notify() carries the words along with their lines.
      this.segments.forEach(s => {
        const dur = Math.max(0.05, s.end - s.start);
        s.start = Math.max(0, +(s.start + deltaSecs).toFixed(2));
        s.end = +(s.start + dur).toFixed(2);
      });
      this.notify();
      this._autoSave();
    },
  };
})();
