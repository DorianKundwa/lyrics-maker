/**
 * Lyric Editor — Save, Re-render, Auto-save (4 s debounce), Reset
 * Exposes: window.LE_Actions
 *
 * API endpoints used:
 *   GET  /alignment/<job_id>            → load segments
 *   PATCH /alignment/<job_id>           → save corrected segments
 *   POST  /rerender/<job_id>            → trigger re-render
 *   GET   /rerender_status/<rerender_id>→ poll progress
 */
(function () {
  'use strict';

  let _autoSaveTimer = null;
  let _rerenderJobId = null;
  let _pollActive    = false;
  let _editCount     = 0;   // bumped by every edit
  let _savedCount    = 0;   // edit count covered by the last successful save

  // ── Auto-save (4 s debounce) ─────────────────────────────────────────────────

  function scheduleAutoSave() {
    _editCount++;
    clearTimeout(_autoSaveTimer);
    _setStatus('Unsaved changes…', 'pending');
    _autoSaveTimer = setTimeout(save, 4000);
  }

  // ── Save → PATCH /alignment/<job_id> ─────────────────────────────────────────

  function _payload() {
    return JSON.stringify({
      segments:       LE.segments,
      active_color:   LE.activeColor   || '#FFFFFF',
      upcoming_color: LE.upcomingColor || '#FF0000',
      sung_color:     LE.sungColor     || '#FFFFFF',
      lyric_style:    LE.lyricStyle    || 'classic',
      style_options:  LE.styleOptions  || {},
    });
  }

  function _patch(extra) {
    return fetch(`/alignment/${LE.jobId}`, {
      method:  'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body:    _payload(),
      ...extra,
    });
  }

  /** Resolves to true only when the server has the current segments. */
  async function save() {
    clearTimeout(_autoSaveTimer);
    if (!LE.jobId) return false;
    if (!LE.segments.length) {
      _setStatus('Nothing to save: add at least one line', 'err');
      return false;
    }

    const covered = _editCount;
    _setStatus('Saving…', 'pending');
    try {
      const res = await _patch();
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      _savedCount = covered;
      if (_editCount === covered) {
        _setStatus('Saved ✓', 'ok');
        setTimeout(() => { if (_editCount === covered) _setStatus('', ''); }, 3000);
      }
      return true;
    } catch (err) {
      _setStatus('Save failed ✗', 'err');
      console.error('[LE] save:', err);
      return false;
    }
  }

  // Closing the tab inside the 4 s debounce used to drop the last edits.
  function _flushOnLeave() {
    if (_editCount === _savedCount || !LE.jobId || !LE.segments.length) return false;
    // keepalive requests survive the page, but only up to 64 KB.
    _patch({ keepalive: true }).catch(() => {});
    return true;
  }

  window.addEventListener('pagehide', _flushOnLeave);
  window.addEventListener('beforeunload', e => {
    if (_flushOnLeave() && _payload().length > 60000) {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  // ── Re-render → POST /rerender/<job_id> ──────────────────────────────────────

  async function rerender() {
    if (!LE.jobId) return;

    const btn = document.getElementById('leRerender');
    if (btn) btn.disabled = true;

    _showRerenderPanel();
    // Re-rendering after a failed save would quietly use the old lines.
    if (!(await save())) {
      _setRerenderProgress(0, '⚠ Could not save your changes, so nothing was re-rendered.');
      if (btn) btn.disabled = false;
      return;
    }
    _setRerenderProgress(5, 'Queuing re-render…');

    try {
      const res = await fetch(`/rerender/${LE.jobId}`, { method: 'POST' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const { rerender_id } = await res.json();
      _rerenderJobId = rerender_id;
      _pollActive    = true;
      _pollRerender();
    } catch (err) {
      _setRerenderProgress(0, `⚠ Error: ${err.message}`);
      if (btn) btn.disabled = false;
    }
  }

  async function _pollRerender() {
    while (_pollActive) {
      await _sleep(1500);
      if (!_pollActive) break;
      try {
        const res  = await fetch(`/rerender_status/${_rerenderJobId}`);
        if (res.status === 404) {
          _pollActive = false;
          _setRerenderProgress(0, '⚠ The server no longer knows this re-render. Start it again.');
          const btn = document.getElementById('leRerender');
          if (btn) btn.disabled = false;
          return;
        }
        const data = await res.json();

        _setRerenderProgress(data.progress || 0, data.step || 'Working…');

        if (data.status === 'complete') {
          _pollActive = false;
          _setRerenderProgress(100, '✅ Re-render complete!');
          const dl = document.getElementById('leRerenderDl');
          if (dl && data.download_url) {
            dl.href = data.download_url;
            dl.style.display = 'inline-flex';
          }
          const repost = document.getElementById('leRepost');
          if (repost) {
            repost.dataset.repost = LE.jobId;
            repost.style.display = 'inline-flex';
          }
          const btn = document.getElementById('leRerender');
          if (btn) btn.disabled = false;
          return;
        }
        if (data.status === 'error') {
          _pollActive = false;
          _setRerenderProgress(0, `⚠ ${data.error || 'Re-render failed'}`);
          const btn = document.getElementById('leRerender');
          if (btn) btn.disabled = false;
          return;
        }
      } catch (_) { /* transient — keep polling */ }
    }
  }

  // ── Re-align → POST /api/realign/<job_id> ────────────────────────────────────

  async function realign() {
    if (!LE.jobId || !LE.segments.length) return;
    const engine = document.getElementById('leAlignEngine')?.value || 'auto';
    const btn = document.getElementById('leRealign');
    if (btn) btn.disabled = true;
    _setStatus(`Aligning (${engine})…`, 'pending');
    clearTimeout(_autoSaveTimer);   // an older draft must not land on the result
    try {
      const res = await fetch(`/api/realign/${LE.jobId}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engine, segments: LE.segments }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      if (!data.segments?.length) throw new Error('no lines came back; nothing was changed');
      LE.pushUndo();
      LE.segments = data.segments || [];
      LE.selectedIndex = LE.segments.length ? 0 : -1;
      LE.notify();
      _savedCount = _editCount;   // the server stored this result itself
      _setStatus(`Aligned (${engine}) ✓`, 'ok');
      setTimeout(() => _setStatus('', ''), 3000);
    } catch (err) {
      if (_editCount !== _savedCount) await save();
      _setStatus(`Align failed: ${err.message}`, 'err');
      console.error('[LE] realign:', err);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ── Reset ─────────────────────────────────────────────────────────────────────

  function reset() {
    if (!LE.originalSegments) return;
    if (!confirm('Discard all edits and restore the original alignment?')) return;
    LE.pushUndo();
    LE.segments = JSON.parse(JSON.stringify(LE.originalSegments));
    LE.notify();
    scheduleAutoSave();
  }

  // ── Init (called by showResults after a job completes) ───────────────────────

  async function initEditor(jobId) {
    LE.jobId = jobId;

    // Clear stale listeners from a previous job
    LE._changeListeners = [];
    LE._selectListeners = [];
    LE._undoStack       = [];
    LE._redoStack       = [];
    LE.selectedIndex    = -1;
    LE._syncUndoBtns();
    _editCount = _savedCount = 0;

    // Hide re-render panel from previous run
    const rrPanel = document.getElementById('leRerenderPanel');
    if (rrPanel) rrPanel.style.display = 'none';
    const dl = document.getElementById('leRerenderDl');
    if (dl) dl.style.display = 'none';

    try {
      const res = await fetch(`/alignment/${jobId}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();

      LE.segments         = data.segments || [];
      LE.totalDuration    = data.total_duration || 0;
      LE.fontName         = data.font_name  || 'NEDO';
      LE.fontSize         = data.font_size  || 90;
      LE.activeColor      = data.active_color   || '#FFFFFF';
      LE.upcomingColor    = data.upcoming_color || '#FF0000';
      LE.sungColor        = data.sung_color     || '#FFFFFF';
      LE.lyricStyle       = data.lyric_style    || 'classic';
      LE.styleOptions     = data.style_options  || {};
      LE.originalSegments = JSON.parse(JSON.stringify(LE.segments));

      // Sync color pickers to loaded values
      const _cp = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
      _cp('leActiveColor',   LE.activeColor);
      _cp('leUpcomingColor', LE.upcomingColor);
      _cp('leSungColor',     LE.sungColor);

      // Register sub-module listeners fresh
      LE_Table.init();
      LE_Timeline.init();

      // Show panel and populate UI
      const panel = document.getElementById('editorPanel');
      if (panel) {
        panel.style.display = 'block';
        setTimeout(() => panel.scrollIntoView({ behavior: 'smooth', block: 'start' }), 150);
      }

      LE.notify();
      _setStatus('', '');

    } catch (err) {
      console.warn('[LE] Could not load alignment:', err);
      ['leSave', 'leRerender', 'leReset', 'leRealign', 'leAddSeg', 'leSplitSeg',
       'leMergeSeg', 'leDelSeg', 'leShiftBack', 'leShiftFwd']
        .forEach(id => { const b = document.getElementById(id); if (b) b.disabled = true; });
      const table = document.getElementById('leTable');
      if (table) {
        table.innerHTML = '<p class="le-empty">No lyrics to edit for this song yet. '
          + 'If it is still rendering, reload this page when it finishes. '
          + '<a href="/" style="color:inherit">Back to all songs</a></p>';
      }
    }
  }

  // ── UI helpers ────────────────────────────────────────────────────────────────

  function _setStatus(msg, cls) {
    const el = document.getElementById('leAutoSaveStatus');
    if (!el) return;
    el.textContent = msg;
    el.className   = `le-status${cls ? ' le-status--' + cls : ''}`;
  }

  function _showRerenderPanel() {
    const panel = document.getElementById('leRerenderPanel');
    if (panel) panel.style.display = 'block';
    const bar = document.getElementById('leRerenderBar');
    if (bar) { bar.style.width = '0%'; bar.style.background = ''; }
  }

  function _setRerenderProgress(pct, msg) {
    const bar  = document.getElementById('leRerenderBar');
    const step = document.getElementById('leRerenderStep');
    if (bar)  bar.style.width    = pct + '%';
    if (step) step.textContent   = msg;
  }

  function _sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

  // ── Button wiring (runs after DOM is ready) ───────────────────────────────────

  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('leUndo')    ?.addEventListener('click', () => LE.undo());
    document.getElementById('leRedo')    ?.addEventListener('click', () => LE.redo());
    document.getElementById('leReset')   ?.addEventListener('click', reset);
    document.getElementById('leSave')    ?.addEventListener('click', save);
    document.getElementById('leRerender')?.addEventListener('click', rerender);
    document.getElementById('leRealign') ?.addEventListener('click', realign);

    // Color picker change listeners
    const _colorMap = {
      leActiveColor:   v => { LE.activeColor   = v; },
      leUpcomingColor: v => { LE.upcomingColor = v; },
      leSungColor:     v => { LE.sungColor     = v; },
    };
    Object.keys(_colorMap).forEach(id => {
      document.getElementById(id)?.addEventListener('input', e => {
        _colorMap[id](e.target.value);
        scheduleAutoSave();
      });
    });

    // Keyboard shortcuts
    document.addEventListener('keydown', e => {
      const tag = document.activeElement?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      const key = e.key.toLowerCase();
      if ((e.ctrlKey || e.metaKey) && key === 'z' && !e.shiftKey) {
        e.preventDefault(); LE.undo();
      }
      if ((e.ctrlKey || e.metaKey) && (key === 'y' || (key === 'z' && e.shiftKey))) {
        e.preventDefault(); LE.redo();
      }
      if ((e.ctrlKey || e.metaKey) && key === 's') {
        e.preventDefault(); save();
      }
    });
  });

  // ── Public API ────────────────────────────────────────────────────────────────

  window.LE_Actions = { initEditor, save, reset, realign, scheduleAutoSave };
})();
