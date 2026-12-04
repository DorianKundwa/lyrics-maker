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

    pushUndo() {
      this._undoStack.push(this._snap());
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
    notify() { this._changeListeners.forEach(fn => fn(this.segments)); },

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
      const splitAt = (atTime > seg.start + 0.1 && atTime < seg.end - 0.1) ? atTime : mid;
      if (splitAt <= seg.start + 0.05 || splitAt >= seg.end - 0.05) return;

      this.pushUndo();
      const words = String(seg.text || '').trim().split(/\s+/).filter(Boolean);
      const ratio = (splitAt - seg.start) / Math.max(0.01, seg.end - seg.start);
      const cut = Math.max(1, Math.min(words.length - 1, Math.round(words.length * ratio)));
      const textA = words.length > 1 ? words.slice(0, cut).join(' ') : seg.text;
      const textB = words.length > 1 ? words.slice(cut).join(' ') : seg.text;

      const origEnd = seg.end;
      seg.end = +splitAt.toFixed(2);
      seg.text = textA;
      if (Array.isArray(seg.words)) {
        seg.words = seg.words.filter(w => (w.start ?? 0) < splitAt);
      }

      const segB = {
        index: i + 1,
        start: +splitAt.toFixed(2),
        end: origEnd,
        text: textB,
        x_offset: seg.x_offset || 0,
        y_offset: seg.y_offset || 0,
      };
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
      a.end = Math.max(a.end, b.end);
      a.text = [a.text, b.text].filter(Boolean).join(' ').trim();
      if (Array.isArray(a.words) && Array.isArray(b.words)) {
        a.words = a.words.concat(b.words);
      }
      this.segments.splice(i + 1, 1);
      this._reindex();
      this.notify();
      this.select(i);
      this._autoSave();
    },

    shiftAll(deltaSecs) {
      if (!deltaSecs || !this.segments.length) return;
      this.pushUndo();
      this.segments.forEach(s => {
        const dur = Math.max(0.05, s.end - s.start);
        s.start = Math.max(0, +(s.start + deltaSecs).toFixed(2));
        s.end = +(s.start + dur).toFixed(2);
        if (Array.isArray(s.words)) {
          s.words.forEach(w => {
            if (typeof w.start === 'number') w.start = Math.max(0, +(w.start + deltaSecs).toFixed(2));
            if (typeof w.end === 'number') w.end = Math.max(0, +(w.end + deltaSecs).toFixed(2));
          });
        }
      });
      this.notify();
      this._autoSave();
    },
  };
})();
