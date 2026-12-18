// ── Drop-zone interactivity ────────────────────────────────────────────────
function updateAudioPreview(inputId, wrapId, audioId) {
  const input = document.getElementById(inputId);
  const wrap = document.getElementById(wrapId);
  const player = document.getElementById(audioId);
  if (!input || !wrap || !player) return;
  const file = input.files && input.files[0];
  if (file && (file.type.startsWith('audio/') || file.type.startsWith('video/') || /\.(mp3|wav|m4a|ogg|flac|aac)$/i.test(file.name))) {
    if (player._blobUrl) {
      URL.revokeObjectURL(player._blobUrl);
    }
    const url = URL.createObjectURL(file);
    player._blobUrl = url;
    player.src = url;
    wrap.style.display = 'block';
  } else {
    player.pause();
    if (player._blobUrl) {
      URL.revokeObjectURL(player._blobUrl);
      player._blobUrl = null;
    }
    player.removeAttribute('src');
    wrap.style.display = 'none';
  }
}

function fileMatchesAccept(file, accept) {
  const rules = (accept || '').split(',').map(r => r.trim().toLowerCase()).filter(Boolean);
  if (!rules.length) return true;
  const name = file.name.toLowerCase();
  const type = (file.type || '').toLowerCase();
  return rules.some(rule =>
    rule.startsWith('.') ? name.endsWith(rule)
    : rule.endsWith('/*') ? type.startsWith(rule.slice(0, -1))
    : type === rule);
}

// Every drop zone now feeds the single-song form.
document.querySelectorAll('.drop-zone').forEach(zone => {
  const input = zone.querySelector('input[type="file"]');
  if (!input) return;

  const fnEl = zone.querySelector('.dz-filename');

  input.addEventListener('change', () => {
    const file = input.files[0];
    if (file) {
      zone.classList.add('filled');
      if (fnEl) fnEl.textContent = file.name;
    }
  });

  zone.addEventListener('dragover', e => { e.preventDefault(); zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', e => {
    e.preventDefault();
    zone.classList.remove('dragover');
    if (e.dataTransfer.files.length && input) {
      // Dropping skips the file dialog's filter, so apply it here.
      if (!fileMatchesAccept(e.dataTransfer.files[0], input.accept)) {
        if (fnEl) fnEl.textContent = 'That file type does not fit here';
        return;
      }
      const dt = new DataTransfer();
      dt.items.add(e.dataTransfer.files[0]);
      input.files = dt.files;
      zone.classList.add('filled');
      if (fnEl) fnEl.textContent = e.dataTransfer.files[0].name;
      input.dispatchEvent(new Event('change'));
    }
  });
});

document.getElementById('audio').addEventListener('change', () => {
  updateAudioPreview('audio', 'prev-wrap-audio', 'audio-preview-audio');
});
document.getElementById('outro').addEventListener('change', () => {
  updateAudioPreview('outro', 'prev-wrap-outro', 'audio-preview-outro');
});

// ── Form submit ────────────────────────────────────────────────────────────
const form       = document.getElementById('mainForm');
const btnProcess = document.getElementById('btnProcess');
const btnCancel  = document.getElementById('btnCancel');
const progressPanel = document.getElementById('progressPanel');
const progressBar   = document.getElementById('progressBar');
const progressStep  = document.getElementById('progressStep');
const progressTitle = document.getElementById('progressTitle');
const spinner       = document.getElementById('spinner');
const errorBanner   = document.getElementById('errorBanner');
const btnResume     = document.getElementById('btnResume');
const resultsPanel  = document.getElementById('resultsPanel');
const resultsGrid   = document.getElementById('resultsGrid');

let currentJobId = null;
let pollActive = false;
// Incremented for every new watcher, so an older poll loop stops by itself.
let _watchToken = 0;
let resumeJobId = null;
let _originalTitle = document.title;
let _titleFlashInterval = null;

// ── Previous jobs panel ────────────────────────────────────────────────────────
const jobsControls = document.getElementById('jobsControls');
const jobsGrid     = document.getElementById('jobsGrid');
const jobsStatus   = document.getElementById('jobsStatus');
const btnRefreshJobs = document.getElementById('btnRefreshJobs');
const liveStatus   = document.getElementById('liveStatus');
const liveLimit    = document.getElementById('liveLimit');
const slotStepper  = document.getElementById('slotStepper');
const slotStepperValue = document.getElementById('slotStepperValue');

let jobsLoaded = false;

function fmtTime(ts) {
  if (!ts) return '';
  try {
    return new Date(Number(ts) * 1000).toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    });
  } catch (e) {
    return '';
  }
}

function cardStatusLabel(status) {
  return {
    queued:   'Queued',
    running:  'Processing…',
    complete: 'Finished',
    error:    'Stopped',
  }[status] || status || '';
}

function dotClass(status, resumable) {
  if (status === 'complete') return 'done';
  if (status === 'queued') return 'queued';
  if (status === 'running') return 'active';
  if (status === 'error') {
    return resumable ? 'resumable' : 'interrupted';
  }
  return '';
}

function cardClasses(status, resumable) {
  const parts = ['job-card'];
  if (['queued', 'running'].includes(status)) parts.push(status);
  else if (status === 'complete') parts.push('finished');
  else if (status === 'error') {
    parts.push('error');
    if (resumable) parts.push('resumable-card');
  }
  return parts.join(' ');
}

const STYLE_LABELS = {
  classic: 'Classic', karaoke_bar: 'Karaoke Bar', cinematic: 'Cinematic',
  minimal: 'Minimal', bold: 'Bold Pop', neon: 'Neon Glow',
  two_line: 'Two-Line', full_lyrics: 'Full Lyrics', word_pop: 'Word Pop',
  stacked: 'Stacked', quote: 'Quote Card', vhs: 'VHS',
};

function renderJobs(jobs) {
  if (!jobs || typeof jobs !== 'object') {
    jobsGrid.innerHTML = '';
    return;
  }
  // Finished jobs whose outputs were cleaned up are dropped by the server; this
  // guard keeps stale payloads from painting dead "Files expired" cards too.
  const entries = Object.entries(jobs).filter(([, job]) => {
    if (!job || typeof job !== 'object') return false;
    if (job.status !== 'complete') return true;
    return Array.isArray(job.available_files) && job.available_files.length > 0;
  });
  const restyleBarEl = document.getElementById('restyleBar');
  if (restyleBarEl) {
    restyleBarEl.hidden = !entries.some(([, job]) => job.status === 'complete'
      && Array.isArray(job.available_files) && job.available_files.includes('lyrics_video'));
  }

  const navJobsBadge = document.getElementById('navJobsBadge');
  if (navJobsBadge) {
    navJobsBadge.textContent = entries.length;
    navJobsBadge.style.display = entries.length ? 'inline-flex' : 'none';
  }

  if (!entries.length) {
    jobsGrid.innerHTML = `<div style="grid-column:1/-1; display:flex; flex-direction:column; align-items:center; gap:14px; padding:48px 24px; color:var(--muted); text-align:center;">
      <div style="font-size:2.5rem; opacity:.35;">📂</div>
      <div style="font-size:.9rem; font-weight:600; color:var(--text); opacity:.6;">No previous jobs yet</div>
      <div style="font-size:.8rem; opacity:.5;">Submit a song and your jobs will appear here.</div>
    </div>`;
    return;
  }

  // Sort: completed with downloads first, then resumable, then newest-first.
  const ordered = entries.slice().sort((a, b) => {
    const aDone = a[1].has_downloads ? 0 : (a[1].resumable ? 1 : 2);
    const bDone = b[1].has_downloads ? 0 : (b[1].resumable ? 1 : 2);
    if (aDone !== bDone) return aDone - bDone;
    const aT = a[1].created_at || 0;
    const bT = b[1].created_at || 0;
    return bT - aT;
  });

  jobsGrid.innerHTML = ordered.map(([jid, job]) => {
    const status    = job.status || 'unknown';
    const finished  = status === 'complete';
    const running   = ['queued', 'running'].includes(status);
    const resumable = Boolean(job.resumable);
    const artist    = (job.artist || '').trim();
    const songTitle = (job.title  || '').trim();
    const displayTitle  = songTitle || (artist ? '' : 'Untitled');
    const displayArtist = artist;
    const ts        = job.created_at || job.last_update_at;
    const styleName = STYLE_LABELS[job.lyric_style] || '';
    const avail     = Array.isArray(job.available_files) ? job.available_files : [];
    const hasThumb  = avail.includes('thumbnail');
    const hasVideo  = avail.includes('lyrics_video');
    const hasInst   = avail.includes('instrumental');
    const eid       = escapeHtml(jid);

    // ── Media thumbnail strip ───────────────────────────────────────────────
    let thumbHtml;
    if (finished && hasThumb) {
      thumbHtml = `
        <div class="job-thumb" onclick="toggleCardVideo(this,'${eid}')">
          <img id="thumb-img-${eid}" src="/api/download/${eid}/thumbnail" alt="Thumbnail" loading="lazy">
          ${hasVideo ? `<video id="card-video-${eid}" src="/api/download/${eid}/lyrics_video" onclick="event.stopPropagation()" style="display:none;position:absolute;inset:0;width:100%;height:100%;object-fit:cover;z-index:2;" preload="none" controls></video><button type="button" class="video-close-btn" onclick="event.stopPropagation(); closeCardVideo('${eid}')" style="display:none; position:absolute; top:8px; right:8px; z-index:4; background:rgba(0,0,0,0.85); color:#fff; border:1px solid rgba(255,255,255,0.25); border-radius:50%; width:24px; height:24px; cursor:pointer; font-size:12px; line-height:22px; text-align:center;">✕</button>` : ''}
          ${styleName ? `<div class="job-style-badge">${escapeHtml(styleName)}</div>` : ''}
          ${hasVideo ? `<div class="play-overlay">▶</div>` : ''}
        </div>`;
    } else if (finished && hasVideo) {
      thumbHtml = `
        <div class="job-thumb" style="cursor:default;">
          <video src="/api/download/${eid}/lyrics_video" onclick="event.stopPropagation()" style="width:100%;height:100%;object-fit:cover;display:block;z-index:2;" preload="none" controls></video>
          ${styleName ? `<div class="job-style-badge">${escapeHtml(styleName)}</div>` : ''}
        </div>`;
    } else if (status === 'queued') {
      thumbHtml = `
        <div class="job-thumb-placeholder">
          <div class="ph-icon">⏳</div>
          <div>Waiting for a slot</div>
        </div>`;
    } else if (running) {
      thumbHtml = `
        <div class="job-thumb-placeholder">
          <div class="ph-icon">⚙️</div>
          <div>Rendering…</div>
        </div>`;
    } else {
      thumbHtml = `
        <div class="job-thumb-placeholder">
          <div class="ph-icon">🎵</div>
          <div>${finished ? 'Files expired' : (resumable ? 'Paused' : 'Failed')}</div>
        </div>`;
    }

    // ── Status row ──────────────────────────────────────────────────────────
    const statusDot = `<span class="dot ${dotClass(status, resumable)}"></span>`;
    let statusExtra = '';
    if (finished && job.has_downloads) {
      statusExtra = `<span class="job-chip job-chip--ok">Downloads ready</span>`;
    } else if (resumable) {
      statusExtra = `<span class="job-chip job-chip--warn">▶ Resumable</span>`;
    } else if (status === 'queued') {
      statusExtra = job.queue_position
        ? `<span class="job-chip job-chip--warn">#${Number(job.queue_position)} in queue</span>`
        : `<span class="job-chip job-chip--warn">Waiting for a slot</span>`;
    } else if (running && typeof job.progress === 'number') {
      statusExtra = `<span class="job-chip job-chip--progress">${job.progress}%</span>`;
    }

    // ── Progress bar (actually rendering only) ──────────────────────────────
    const progressBarHtml = status === 'running'
      ? `<div class="job-progress-bar"><div class="job-progress-fill" style="width:${job.progress || 0}%"></div></div>`
      : '';

    // ── Action buttons ──────────────────────────────────────────────────────
    const actions = [];
    if (finished && hasVideo) {
      actions.push(`<button type="button" class="btn-sm btn-sm-editor" data-action="editor" data-jid="${eid}">✏️ Edit</button>`);
    }
    if (finished && (hasVideo || hasInst)) {
      actions.push(`<button type="button" class="btn-sm btn-sm-dl" data-action="download" data-jid="${eid}">⬇ Download</button>`);
    }
    if (finished && hasVideo) {
      actions.push(`<label class="job-pick" title="Select this video for restyling"><input type="checkbox" data-action="pick" data-jid="${eid}"> Restyle</label>`);
    }
    if (finished && job.restyled) {
      actions.push(`<button type="button" class="btn-sm btn-sm-dl" data-action="restyled" data-jid="${eid}">⬇ Restyled</button>`);
    }
    if (resumable) {
      actions.push(`<button type="button" class="btn-sm btn-ghost" data-action="resume" data-jid="${eid}">↻ Resume</button>`);
    }

    return `
      <div class="${cardClasses(status, resumable)}" data-job-id="${eid}">
        ${thumbHtml}
        <div class="job-body">
          <div class="job-header">
            ${displayTitle ? `<div class="job-title">${escapeHtml(displayTitle)}</div>` : ''}
            ${displayArtist ? `<div class="job-artist">by ${escapeHtml(displayArtist)}</div>` : ''}
            ${!displayTitle && !displayArtist ? `<div class="job-title" style="opacity:.5;">Untitled</div>` : ''}
            ${ts ? `<div class="job-time">${escapeHtml(fmtTime(ts))}</div>` : ''}
          </div>
          <div class="job-status">
            ${statusDot}
            <span>${escapeHtml(cardStatusLabel(status))}</span>
            ${statusExtra}
          </div>
          ${progressBarHtml}
        </div>
        ${actions.length ? `<div class="job-actions">${actions.join('')}</div>` : ''}
      </div>`;
  }).join('');
  startJobsAutoPollingIfNeeded(jobs);
}

function attachJobCardHandlers() {
  jobsGrid.addEventListener('click', (e) => {
    const btn = e.target.closest ? e.target.closest('button[data-action]') : null;
    if (!btn) return;
    const action = btn.getAttribute('data-action');
    const jid = btn.getAttribute('data-jid') ||
      (btn.closest && btn.closest('.job-card') ? btn.closest('.job-card').getAttribute('data-job-id') : null);
    if (action === 'resume') {
      if (jid) onResumeJob(jid);
    } else if (action === 'editor') {
      if (jid) window.open(`/editor?job_id=${encodeURIComponent(jid)}`, '_blank');
    } else if (action === 'download') {
      if (jid) window.open(`/api/jobs/${encodeURIComponent(jid)}/download-all`, '_blank');
    } else if (action === 'restyled') {
      if (jid) window.open(`/api/download_restyled/${encodeURIComponent(jid)}`, '_blank');
    } else if (action === 'Resume') {
      // Legacy cards
      if (jid) onResumeJob(jid);
    } else if (action === 'Open Editor') {
      if (jid) window.open(`/editor?job_id=${encodeURIComponent(jid)}`, '_blank');
    } else if (action === 'Download All') {
      if (jid) window.open(`/api/jobs/${encodeURIComponent(jid)}/download-all`, '_blank');
    } else if (action === 'Re-run') {
      onRebuildJob();
    }
  });
}

// ── Batch restyle of finished videos ────────────────────────────────────
const restyleStyle = document.getElementById('restyleStyle');
const restyleStatus = document.getElementById('restyleStatus');

function setRestyleStatus(text) {
  if (!restyleStatus) return;
  restyleStatus.textContent = text;
  clearTimeout(setRestyleStatus._timer);
  setRestyleStatus._timer = setTimeout(() => { restyleStatus.textContent = ''; }, 6000);
}

async function restyleSelected() {
  const ids = Array.from(jobsGrid.querySelectorAll('input[data-action="pick"]:checked'))
    .map(input => input.dataset.jid);
  if (!ids.length) {
    setRestyleStatus('Select at least one finished video.');
    return;
  }
  const button = document.getElementById('restyleApply');
  if (button) button.disabled = true;
  try {
    const res = await fetch('/api/jobs/restyle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_ids: ids, lyric_style: restyleStyle ? restyleStyle.value : 'classic' }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Could not start the restyle.');
    const skipped = Array.isArray(data.skipped) ? data.skipped.length : 0;
    setRestyleStatus(`Restyling ${data.queued.length}${skipped ? ` · skipped ${skipped}` : ''} — download links appear when done.`);
    setTimeout(() => { refreshJobs().catch(() => {}); }, 2000);
    setTimeout(() => { refreshJobs().catch(() => {}); }, 12000);
  } catch (err) {
    setRestyleStatus(err.message);
  } finally {
    if (button) button.disabled = false;
  }
}

document.getElementById('restyleSelectAll')?.addEventListener('click', () => {
  jobsGrid.querySelectorAll('input[data-action="pick"]').forEach(input => { input.checked = true; });
});
document.getElementById('restyleApply')?.addEventListener('click', restyleSelected);

async function onResumeJob(jobId) {
  btnResume.disabled = true;
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/resume`, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || 'Could not resume this job.');

    jobsLoaded = false;
    await refreshJobs();

    // Move the resumed job into the active render flow.
    hideResults();
    hideError();
    currentJobId = jobId;
    pollActive = true;
    btnCancel.style.display = 'block';
    btnProcess.disabled = true;
    btnProcess.textContent = '⏳ Processing…';
    progressPanel.classList.add('visible');
    spinner.style.display = '';
    progressTitle.textContent = 'Processing…';
    setProgress(0, 'Queued to resume…');
    await pollStatus(jobId);
  } catch (err) {
    showError(err.message);
  } finally {
    btnResume.disabled = false;
  }
}

async function onRebuildJob() {
  showError('Re-running a finished job whose outputs expired is not yet supported from the panel. Submit the song again to regenerate it.');
}

function hideResults() {
  resultsPanel.classList.remove('visible');
}

function hideError() {
  errorBanner.classList.remove('visible');
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

let lastJobsPayload = { jobs: {}, slots: null };

/** Accept either {jobs, slots} (current API) or a bare jobs map. */
function applyJobsPayload(data) {
  const payload = (data && typeof data === 'object') ? data : {};
  const jobs = (payload.jobs && typeof payload.jobs === 'object') ? payload.jobs : payload;
  lastJobsPayload = { jobs, slots: payload.slots || null };
  renderJobs(jobs);
  renderConcurrent(jobs, payload.slots || null);
}

/** m:ss for elapsed and waiting labels. */
function fmtDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

function boardTitle(job) {
  return (job.title || '').trim() || (job.artist || '').trim() || 'Untitled';
}

/** Live board: one card per render slot, then the waiting queue. */
function renderConcurrent(jobs, slots) {
  const grid = document.getElementById('slotsGrid');
  const queueBlock = document.getElementById('queueBlock');
  const pills = document.getElementById('livePills');
  if (!grid || !queueBlock || !pills) return;

  const all = Object.entries(jobs || {}).filter(([, j]) => j && typeof j === 'object');
  const running = all.filter(([, j]) => j.status === 'running');
  const queued = all
    .filter(([, j]) => j.status === 'queued')
    .sort((a, b) => (Number(a[1].queue_position) || 0) - (Number(b[1].queue_position) || 0));

  const limit = Math.max(1, Number(slots && slots.limit) || 3);
  const minSlots = Math.max(1, Number(slots && slots.min) || 1);
  const maxSlots = Math.max(limit, Number(slots && slots.max) || 4);

  // Lowering the limit while songs render leaves more runners than slots; draw a
  // card for each, so no active song disappears from the board.
  const highestSlot = running.reduce((top, [, job]) => Math.max(top, Number(job.slot) || 0), 0);
  const slotCount = Math.max(limit, highestSlot);

  // Real slot ids come from the server; older records without one fill the gaps.
  const bySlot = new Map();
  const unassigned = [];
  running.forEach(entry => {
    const slot = Number(entry[1].slot);
    if (slot >= 1 && slot <= slotCount && !bySlot.has(slot)) bySlot.set(slot, entry);
    else unassigned.push(entry);
  });
  for (let slot = 1; slot <= slotCount && unassigned.length; slot++) {
    if (!bySlot.has(slot)) bySlot.set(slot, unassigned.shift());
  }

  const now = Date.now() / 1000;
  const cards = [];
  for (let slot = 1; slot <= slotCount; slot++) {
    const entry = bySlot.get(slot);
    if (!entry) {
      cards.push(`
        <article class="slot-card is-idle">
          <div class="slot-head">
            <span class="slot-num">Slot ${slot}</span>
            <span class="job-chip">Idle</span>
          </div>
          <div class="slot-idle">Free — the next queued song starts here.</div>
        </article>`);
      continue;
    }

    const [jid, job] = entry;
    const pct = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const startedAt = Number(job.started_at) || null;
    const styleName = STYLE_LABELS[job.lyric_style] || '';
    const artist = (job.artist || '').trim();
    const attempts = Number(job.attempts) || 1;
    const elapsed = startedAt ? fmtDuration(now - startedAt) : '—';
    cards.push(`
      <article class="slot-card is-busy">
        <div class="slot-head">
          <span class="slot-num">Slot ${slot}</span>
          <span class="job-chip job-chip--progress">${pct}%</span>
        </div>
        <div class="slot-title">${escapeHtml(boardTitle(job))}</div>
        ${artist ? `<div class="slot-artist">by ${escapeHtml(artist)}</div>` : ''}
        <div class="slot-step">${escapeHtml(job.step || 'Working…')}</div>
        <div class="job-progress-bar"><div class="job-progress-fill" style="width:${pct}%"></div></div>
        <div class="slot-meta">
          <span data-since="${startedAt || ''}">⏱ ${elapsed}</span>
          ${styleName ? `<span class="slot-tag">${escapeHtml(styleName)}</span>` : ''}
          ${attempts > 1 ? `<span class="slot-tag">attempt ${attempts}</span>` : ''}
          <button type="button" class="btn-sm btn-ghost" data-action="cancel" data-jid="${escapeHtml(jid)}">■ Stop</button>
        </div>
      </article>`);
  }
  grid.innerHTML = cards.join('');

  const overLimit = running.length > limit;
  pills.innerHTML =
    `<span class="pill run">▶ ${overLimit
      ? `${running.length} rendering · limit ${limit}`
      : `${running.length} of ${limit} slots rendering`}</span>` +
    (queued.length ? `<span class="pill wait">⏳ ${queued.length} waiting</span>` : '') +
    (!running.length && !queued.length ? '<span class="pill">All slots free</span>' : '');
  if (liveLimit) liveLimit.textContent = String(limit);
  syncSlotStepper(limit, minSlots, maxSlots);
  // Songs that can start right away when a slot is raised.
  if (overLimit && queued.length === 0) {
    pills.innerHTML += '<span class="pill wait">Lowered — current songs finish first</span>';
  }

  if (!queued.length) {
    queueBlock.innerHTML = '';
    return;
  }
  const rows = queued.map(([jid, job], i) => {
    const position = Number(job.queue_position) || i + 1;
    const since = Number(job.queued_at) || Number(job.created_at) || null;
    const artist = (job.artist || '').trim();
    const detail = [
      artist ? `by ${artist}` : '',
      since ? `waiting ${fmtDuration(now - since)}` : '',
    ].filter(Boolean).join(' · ');
    return `
      <div class="queue-row">
        <span class="queue-pos">#${position}</span>
        <div class="queue-main">
          <div class="queue-title">${escapeHtml(boardTitle(job))}</div>
          <div class="queue-sub">${escapeHtml(detail || 'Waiting for a free slot')}</div>
        </div>
        <button type="button" class="btn-sm btn-ghost" data-action="cancel" data-jid="${escapeHtml(jid)}">Remove</button>
      </div>`;
  }).join('');
  queueBlock.innerHTML = `<div class="queue-block">
    <div class="queue-head">Waiting · ${queued.length}</div>
    ${rows}
  </div>`;
}

/** Keep the elapsed counter moving between the 3 s job polls. */
function tickSince() {
  const now = Date.now() / 1000;
  document.querySelectorAll('#slotsGrid [data-since]').forEach(el => {
    const startedAt = Number(el.dataset.since);
    el.textContent = startedAt ? `⏱ ${fmtDuration(now - startedAt)}` : '⏱ —';
  });
}
setInterval(tickSince, 1000);

/** Say where the new song landed and invite the next one. */
function announceQueued(jobId) {
  const job = (lastJobsPayload.jobs || {})[jobId] || {};
  const limit = Math.max(1, Number(lastJobsPayload.slots && lastJobsPayload.slots.limit) || 3);
  const where = job.slot
    ? `Slot ${job.slot} of ${limit}`
    : (job.queue_position ? `#${job.queue_position} in the queue` : 'Queued');
  liveStatus.className = 'inline-status ok';
  liveStatus.textContent = `${where} — fill the form again to use the remaining slots.`;
}

/** Clear the per-song fields after queueing, keeping the render settings. */
function clearSongFields() {
  ['title', 'artist', 'ytUrl'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
  const lyricsText = document.getElementById('lyrics_text');
  if (lyricsText) lyricsText.value = '';
  ['audio', 'outro', 'background', 'lyrics'].forEach(id => {
    const input = document.getElementById(id);
    if (!input) return;
    input.value = '';
    const zone = input.closest('.drop-zone');
    if (zone) {
      zone.classList.remove('filled');
      const fn = zone.querySelector('.dz-filename');
      if (fn) fn.textContent = '';
    }
  });
  updateAudioPreview('audio', 'prev-wrap-audio', 'audio-preview-audio');
  updateAudioPreview('outro', 'prev-wrap-outro', 'audio-preview-outro');
  ['lyricsStatus', 'ytStatus'].forEach(id => {
    const el = document.getElementById(id);
    if (el) { el.textContent = ''; el.className = 'inline-status'; }
  });
  const title = document.getElementById('title');
  if (title) title.focus({ preventScroll: true });
}

/** Show the current slot count and disable the arrows at either end. */
function syncSlotStepper(limit, minSlots, maxSlots) {
  if (!slotStepper || !slotStepperValue) return;
  slotStepperValue.textContent = String(limit);
  slotStepper.querySelectorAll('button[data-step]').forEach(btn => {
    const step = Number(btn.dataset.step);
    btn.disabled = step < 0 ? limit <= minSlots : limit >= maxSlots;
  });
  slotStepper.title = `Songs rendering at once (${limit} of ${maxSlots})`;
}

// − / + change how many songs render at once, even while songs are running.
if (slotStepper) {
  slotStepper.addEventListener('click', async (event) => {
    const btn = event.target.closest('button[data-step]');
    if (!btn) return;
    const step = Number(btn.dataset.step);
    const current = Number(slotStepperValue.textContent) || 3;
    const maxSlots = Number(lastJobsPayload.slots && lastJobsPayload.slots.max) || 4;
    const next = Math.max(1, Math.min(maxSlots, current + step));
    if (next === current) return;

    slotStepper.querySelectorAll('button[data-step]').forEach(b => { b.disabled = true; });
    try {
      const res = await fetch('/api/settings/concurrency', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ slots: next }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || 'Could not change the slot count.');
      liveStatus.className = 'inline-status ok';
      liveStatus.textContent = next > current
        ? `Now rendering up to ${next} songs at once.`
        : `Limit set to ${next} — songs already rendering finish first.`;
      await refreshJobs();
    } catch (err) {
      liveStatus.className = 'inline-status err';
      liveStatus.textContent = err.message || 'Could not change the slot count.';
      syncSlotStepper(current, 1, maxSlots);
    }
  });
}

// Jump from the board back to the form to queue the next song.
document.getElementById('btnQueueAnother').addEventListener('click', () => {
  form.scrollIntoView({ behavior: 'smooth', block: 'start' });
  const title = document.getElementById('title');
  if (title) setTimeout(() => title.focus({ preventScroll: true }), 350);
});

// Stop a running song or drop a queued one straight from the board.
document.getElementById('livePanel').addEventListener('click', async (event) => {
  const btn = event.target.closest('button[data-action="cancel"]');
  if (!btn) return;
  const jid = btn.dataset.jid;
  const status = liveStatus;
  btn.disabled = true;
  status.className = 'inline-status';
  status.textContent = 'Stopping…';
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jid)}`, { method: 'DELETE' });
    if (!res.ok && res.status !== 409) throw new Error('Could not stop that job.');
    status.className = 'inline-status ok';
    status.textContent = res.status === 409 ? 'That job already finished.' : 'Stopped.';
    await refreshJobs();
  } catch (err) {
    btn.disabled = false;
    status.className = 'inline-status err';
    status.textContent = err.message || 'Could not stop that job.';
  }
});

async function refreshJobs() {
  jobsStatus.textContent = '';  try {
    const res = await fetch('/api/jobs');
    if (!res.ok) throw new Error('Could not load job history.');
    applyJobsPayload(await res.json());
    jobsLoaded = true;
  } catch (err) {
    jobsStatus.textContent = err.message;
    jobsStatus.className = 'inline-status err';
  }
}

function showJobs() {
  jobsPanel.classList.add('visible');
}

function hideJobs() {
  jobsPanel.classList.remove('visible');
}

function scrollToJobs(event) {
  if (event && event.preventDefault) event.preventDefault();
  showJobs();
  const el = document.getElementById('jobsPanel');
  if (el) {
    el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    el.classList.add('highlight-panel');
    setTimeout(() => el.classList.remove('highlight-panel'), 1200);
  }
}

btnRefreshJobs.addEventListener('click', async () => {
  btnRefreshJobs.disabled = true;
  try {
    await refreshJobs();
  } finally {
    btnRefreshJobs.disabled = false;
  }
});

// Show the history panel once a job finishes and we have results on screen.
function showHistoryAfterCompletion() {
  showJobs();
}

// Initial load (fire-and-forget; the panel may appear empty until the user clicks Refresh).
refreshJobs().then(() => {
  if (!jobsLoaded) {
    // No server yet, or the server is being started for the first time: still try once more
    // after a short pause so a freshly-started app can populate the list.
    setTimeout(refreshJobs, 1500);
  }
});

attachJobCardHandlers();

// Toggle between thumbnail preview and inline video player in job cards.
function toggleCardVideo(thumbEl, jid) {
  const img      = thumbEl.querySelector('img');
  const video    = thumbEl.querySelector('video');
  const closeBtn = thumbEl.querySelector('.video-close-btn');
  if (!video) return;
  const isShowing = video.style.display !== 'none';
  if (isShowing) {
    video.pause();
    video.style.display = 'none';
    if (closeBtn) closeBtn.style.display = 'none';
    if (img) img.style.display = '';
    const po = thumbEl.querySelector('.play-overlay');
    if (po) po.style.display = '';
  } else {
    if (img) img.style.display = 'none';
    video.style.display = 'block';
    video.style.position = 'absolute';
    video.style.inset = '0';
    if (closeBtn) closeBtn.style.display = 'block';
    const po = thumbEl.querySelector('.play-overlay');
    if (po) po.style.display = 'none';
    video.play().catch(() => {});
  }
}

function closeCardVideo(jid) {
  const video = document.getElementById(`card-video-${jid}`);
  if (!video) return;
  const thumbEl = video.closest('.job-thumb');
  if (thumbEl) toggleCardVideo(thumbEl, jid);
}

// Auto-poll job history while any job is active in the background
let _jobsPollTimer = null;
function startJobsAutoPollingIfNeeded(jobs) {
  clearInterval(_jobsPollTimer);
  const hasActive = jobs && Object.values(jobs).some(j => j && ['queued', 'running'].includes(j.status));
  if (hasActive) {
    _jobsPollTimer = setInterval(async () => {
      try {
        const res = await fetch('/api/jobs');
        if (res.ok) {
          applyJobsPayload(await res.json());
        }
      } catch (e) {}
    }, 3000);
  }
}

// ── Completion notification helpers ──────────────────────────────────────────

/** Play a pleasant 3-note chime using the Web Audio API (no file needed). */
function playCompletionChime() {
  try {
    const ctx  = new (window.AudioContext || window.webkitAudioContext)();
    const notes = [523.25, 659.25, 783.99]; // C5 – E5 – G5  (major chord arpeggiated)
    notes.forEach((freq, i) => {
      const osc  = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.type = 'sine';
      osc.frequency.value = freq;
      const t0 = ctx.currentTime + i * 0.18;
      gain.gain.setValueAtTime(0, t0);
      gain.gain.linearRampToValueAtTime(0.35, t0 + 0.04);
      gain.gain.exponentialRampToValueAtTime(0.001, t0 + 0.55);
      osc.start(t0);
      osc.stop(t0 + 0.6);
    });
    // Auto-close context after chime finishes
    setTimeout(() => ctx.close(), 2000);
  } catch (e) {
    // Web Audio not available — silently skip
  }
}

/** Flash the browser tab title to catch the user's attention. */
function flashTabTitle(message) {
  if (_titleFlashInterval) clearInterval(_titleFlashInterval);
  let show = true;
  let count = 0;
  _titleFlashInterval = setInterval(() => {
    document.title = show ? `🎬 ${message}` : _originalTitle;
    show = !show;
    if (++count >= 10) {           // flash 5 times then stay on message
      clearInterval(_titleFlashInterval);
      document.title = `🎬 ${message}`;
    }
  }, 600);
}

/** Show a browser desktop notification (requests permission if needed). */
async function showDesktopNotification(title, body) {
  if (!('Notification' in window)) return;
  if (Notification.permission === 'denied') return;
  if (Notification.permission !== 'granted') {
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') return;
  }
  const n = new Notification(title, {
    body,
    icon: '/favicon.ico',
    badge: '/favicon.ico',
    tag: 'lyrics-done',
    requireInteraction: false,
  });
  setTimeout(() => n.close(), 8000);
}

/**
 * Master completion notifier — call when a video finishes.
 * Plays chime + desktop notification + tab flash.
 */
function notifyDone(jobId) {
  playCompletionChime();
  flashTabTitle('Video Ready!');
  showDesktopNotification(
    '🎬 Lyrics Video Ready!',
    'Your video has finished processing. Click to view and download.'
  );
}

/** Request notification permission proactively when a job starts. */
function requestNotificationPermission() {
  if ('Notification' in window && Notification.permission === 'default') {
    Notification.requestPermission();
  }
}


btnCancel.addEventListener('click', async () => {
  if (!currentJobId) return;
  let res = null;
  try {
    res = await fetch(`/api/jobs/${currentJobId}`, { method: 'DELETE' });
  } catch (e) {}
  if (res && res.status === 409) {
    // The job finished before the cancel arrived; the poll loop shows its result.
    return;
  }
  pollActive = false; // Stop polling

  stopPolling('Job cancelled by user.', null);
});

btnResume.addEventListener('click', async () => {
  const jobId = resumeJobId;
  if (!jobId) return;
  btnResume.disabled = true;
  try {
    const res = await fetch(`/api/jobs/${jobId}/resume`, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || 'Could not resume this job.');

    resumeJobId = null;
    btnResume.style.display = 'none';
    errorBanner.classList.remove('visible');
    resultsPanel.classList.remove('visible');
    currentJobId = jobId;
    pollActive = true;
    btnCancel.style.display = 'block';
    btnProcess.disabled = true;
    btnProcess.textContent = '⏳ Processing…';
    progressPanel.classList.add('visible');
    spinner.style.display = '';
    progressTitle.textContent = 'Processing…';
    setProgress(0, 'Queued to resume…');
    await pollStatus(jobId);
  } catch (err) {
    showError(err.message);
  } finally {
    btnResume.disabled = false;
  }
});


// ── Download YouTube audio as MP3 into Main Audio ──────────────────────────────────────────────────
async function downloadYoutube() {
  const url    = document.getElementById('ytUrl').value.trim();
  const btn    = document.getElementById('btnYoutube');
  const status = document.getElementById('ytStatus');
  const setStatus = (msg, cls = '') => {
    status.className = 'inline-status ' + cls;
    status.textContent = msg;
  };
  if (!url) {
    setStatus('Paste a YouTube link first.', 'err');
    return;
  }
  btn.disabled = true;
  setStatus('Starting download…');
  try {
    const body = new FormData();
    body.append('url', url);
    const startRes = await fetch('/api/youtube', { method: 'POST', body });
    const startData = await startRes.json();
    if (!startRes.ok) throw new Error(startData.error || 'Could not start download.');
    const jobId = startData.job_id;

    // Poll until the server finishes (give up after 10 minutes).
    const deadline = Date.now() + 10 * 60 * 1000;
    let job;
    do {
      await new Promise(r => setTimeout(r, 1500));
      const res = await fetch(`/api/youtube/${jobId}`);
      if (!res.ok) throw new Error('Download job was lost. Please try again.');
      job = await res.json();
      if (job.status === 'complete' || job.status === 'error') break;
      setStatus(job.step || 'Downloading…');
    } while (Date.now() < deadline);
    if (job.status === 'error') throw new Error(job.error || 'Download failed.');
    if (job.status !== 'complete') throw new Error('Download timed out.');

    const fileRes = await fetch(`/api/youtube/${jobId}/file`);
    if (!fileRes.ok) throw new Error('Could not fetch the MP3.');
    const file = new File([await fileRes.blob()], job.filename, { type: 'audio/mpeg' });
    const audioInput = document.getElementById('audio');
    const dt = new DataTransfer();
    dt.items.add(file);
    audioInput.files = dt.files;
    audioInput.dispatchEvent(new Event('change'));

    const titleEl  = document.getElementById('title');
    const artistEl = document.getElementById('artist');
    if (!titleEl.value.trim() && job.title) titleEl.value = job.title;
    if (!artistEl.value.trim() && job.artist) artistEl.value = job.artist;
    setStatus(`✓ Loaded "${job.filename}" into Main Audio.`, 'ok');
  } catch (err) {
    setStatus(err.message || 'Download failed.', 'err');
  } finally {
    btn.disabled = false;
  }
}

// ── Fetch lyrics (LRCLIB first, then Genius and AZLyrics) ──────────────────
async function fetchLyrics() {
  const title  = document.getElementById('title').value.trim();
  const artist = document.getElementById('artist').value.trim();
  const btn    = document.getElementById('btnFetchLyrics');
  const status = document.getElementById('lyricsStatus');
  if (!title) {
    status.className = 'inline-status err';
    status.textContent = 'Enter a song title first.';
    return;
  }
  btn.disabled = true;
  status.className = 'inline-status';
  status.textContent = 'Searching lyrics…';
  try {
    const res  = await fetch('/api/lyrics?' + new URLSearchParams({ title, artist }));
    const data = await res.json();
    if (!res.ok || !data.found) {
      status.className = 'inline-status err';
      status.textContent = 'No lyrics found. Paste them under Type instead.';
      return;
    }
    document.querySelector('input[name="lyrics_mode"][value="text"]').checked = true;
    toggleLyricsMode();
    document.getElementById('lyrics_text').value = data.text;
    status.className = 'inline-status ok';
    status.textContent = `✓ ${data.synced ? 'Synced' : 'Plain'} lyrics from ${data.source}. Review before generating.`;
  } catch (err) {
    status.className = 'inline-status err';
    status.textContent = 'Lyrics lookup failed. Check the server connection.';
  } finally {
    btn.disabled = false;
  }
}

function toggleLyricsMode() {
  const mode = document.querySelector('input[name="lyrics_mode"]:checked').value;
  document.getElementById('lyrics-file-ui').style.display = mode === 'file' ? 'flex' : 'none';
  document.getElementById('lyrics-text-ui').style.display = mode === 'text' ? 'block' : 'none';
  const dzLyrics = document.getElementById('dz-lyrics');
  if (mode === 'text') {
    dzLyrics.classList.remove('dragover');
    dzLyrics.style.cursor = 'default';
  } else {
    dzLyrics.style.cursor = 'pointer';
  }
}

// The quality choice only applies to Demucs; grey it out for the other engines.
const stemEngineSelect = document.getElementById('stem_engine');
const stemQualitySelect = document.getElementById('stem_quality');
function syncStemQualityState() {
  const usesDemucs = stemEngineSelect.value === 'demucs';
  stemQualitySelect.disabled = !usesDemucs;
  stemQualitySelect.style.opacity = usesDemucs ? '1' : '.45';
}
stemEngineSelect.addEventListener('change', syncStemQualityState);
syncStemQualityState();

// Off until chosen, then remembered on this computer.
const useColabBox = document.getElementById('use_colab');
useColabBox.checked = localStorage.getItem('useColab') === '1';
useColabBox.addEventListener('change', () => localStorage.setItem('useColab', useColabBox.checked ? '1' : '0'));

// Say before submitting whether the song would really reach Colab.
const colabStatus = document.getElementById('colabStatus');
async function checkColab() {
  colabStatus.textContent = '';
  if (!useColabBox.checked) return;
  colabStatus.className = 'inline-status';
  colabStatus.textContent = 'Checking Colab…';
  try {
    const res = await fetch('/api/colab/status');
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (!useColabBox.checked) return;
    colabStatus.className = `inline-status ${data.ready ? 'ok' : 'err'}`;
    colabStatus.textContent = data.command ? `${data.message} To sign in, run: ${data.command}` : data.message;
  } catch {
    colabStatus.textContent = '';
  }
}
useColabBox.addEventListener('change', checkColab);
checkColab();

form.addEventListener('submit', async e => {
  e.preventDefault();
  errorBanner.classList.remove('visible');
  resultsPanel.classList.remove('visible');
  btnResume.style.display = 'none';
  resumeJobId = null;

  // Persist the fine-tune values: the hidden input is what the server reads.
  styleOptionsInput.value = JSON.stringify(styleValues);
  const fd = new FormData(form);
  // Unchecked checkboxes are absent from FormData, which would fall back to
  // the server's True default, so send the choice explicitly.
  fd.set('render_instrumental', document.getElementById('render_instrumental').checked ? 'true' : 'false');

  // Don't append empty outro
  const outroFile = document.getElementById('outro').files[0];
  if (!outroFile) fd.delete('outro');

  const lyricsMode = document.querySelector('input[name="lyrics_mode"]:checked').value;
  if (lyricsMode === 'file') {
    fd.delete('lyrics_text');
    const lyricsFile = document.getElementById('lyrics').files[0];
    if (!lyricsFile) {
      showError('Please upload a lyrics file.');
      return;
    }
  } else {
    fd.delete('lyrics');
    if (!fd.get('lyrics_text').trim()) {
      showError('Please type or paste lyrics.');
      return;
    }
  }

  // Reset title flash from any previous job
  if (_titleFlashInterval) { clearInterval(_titleFlashInterval); _titleFlashInterval = null; }
  document.title = _originalTitle;

  btnProcess.disabled = true;
  btnProcess.textContent = '⏳ Processing…';
  progressPanel.classList.add('visible');
  setProgress(5, 'Uploading files…');

  try {
    const res = await fetch('/api/process', { method: 'POST', body: fd });
    const { job_id, error } = await res.json();
    if (error || !job_id) throw new Error(error || 'Unknown error');
    
    // The job belongs to the board now. Free the form straight away so the next
    // song can be submitted while this one renders — that is what fills the slots.
    currentJobId = job_id;
    pollActive = true;
    btnCancel.style.display = 'block';
    requestNotificationPermission(); // ask for desktop notification permission
    btnProcess.disabled = false;
    btnProcess.textContent = '⚡ Queue another song';
    await refreshJobs();
    announceQueued(job_id);
    clearSongFields();
    pollStatus(job_id); // not awaited: the board shows every slot meanwhile
  } catch (err) {
    showError(err.message);
    btnCancel.style.display = 'none';
    btnResume.style.display = 'none';
    resumeJobId = null;
  }
});


const MAX_POLL_FAILURES = 5;

// Ends polling, clears the job, and shows the message. Used for every failure path.
function stopPolling(message, resumeId = null, resumable = false) {
  pollActive = false;
  _watchToken += 1;   // any other poll loop notices and exits
  currentJobId = null;
  btnCancel.style.display = 'none';
  // A cancelled job that is still resumable should surface the Resume control when
  // the poll loop detects it; cancelled jobs also remain visible in the history panel.
  if (resumable) {
    resumeJobId = resumeId || null;
    btnResume.style.display = 'inline-block';
  } else {
    resumeJobId = null;
    btnResume.style.display = 'none';
  }
  showError(message, resumable);
}

async function pollStatus(jobId, token = ++_watchToken) {
  let failures = 0;
  while (token === _watchToken && pollActive) {
    await sleep(1500);
    if (token !== _watchToken || !pollActive) break;

    let res = null;
    let data = null;
    try {
      res = await fetch(`/api/status/${jobId}`);
      data = await res.json();
    } catch (err) {
      data = null; // network error or a body that is not JSON
    }

    if (!res || !res.ok || !data || typeof data !== 'object') {
      if (res && res.status === 404) {
        stopPolling('The server no longer knows this job. Start the render again.');
        return;
      }
      failures += 1;
      if (failures >= MAX_POLL_FAILURES) {
        stopPolling('Lost contact with the server while rendering. Check that LyricForge is still running, then try again.');
        return;
      }
      continue;
    }
    failures = 0;

    if (data.status === 'error') {
      stopPolling(data.error || 'Processing failed', data.resumable ? jobId : null, Boolean(data.resumable));
      return;
    }
    if (data.status === 'complete') {
      pollActive = false;
      setProgress(100, 'Done!');
      spinner.style.display = 'none';
      progressTitle.textContent = '✅ Processing complete';
      notifyDone(jobId);          // 🔔 chime + desktop notification + tab flash
      showResults(jobId, data.files);
      if (Array.isArray(data.warnings) && data.warnings.length) {
        // Stages that failed quietly (for example, stem separation fell back) are reported here.
        errorBanner.textContent = '⚠ ' + data.warnings.join(' ');
        errorBanner.classList.add('visible');
      }
      btnProcess.disabled = false;
      btnProcess.textContent = '⚡ Generate Again';
      btnCancel.style.display = 'none';
      btnResume.style.display = 'none';
      currentJobId = null;
      resumeJobId = null;
      showHistoryAfterCompletion();
      return;
    }
    setProgress(data.progress || 0, data.step || 'Working…');
  }
}

function setProgress(pct, step) {
  progressBar.style.width = pct + '%';
  progressStep.textContent = step;
}

function showResults(jobId, fileKeys) {
  resultsPanel.classList.add('visible');
  showJobs();
  const meta = {
    lyrics_video:  { icon:'🎬', label:'Lyrics Video',      hint:'MP4 · 1920×1080 · H.264' },
    instrumental:  { icon:'🎵', label:'Instrumental Video', hint:'MP4 · 1920×1080 · H.264' },
    thumbnail:     { icon:'🖼', label:'YouTube Thumbnail',  hint:'JPEG · 1280×720' },
    alignment_json:{ icon:'📄', label:'Alignment Data', hint:'JSON · Word timestamps' },
    lyrics_srt:    { icon:'📝', label:'SRT Subtitles', hint:'SubRip format' },
    lyrics_lrc:    { icon:'📝', label:'LRC Lyrics', hint:'Synced Lyrics file' },
  };
  resultsGrid.innerHTML = fileKeys.map(key => {
    const m = meta[key] || { icon:'📁', label:key, hint:'' };
    const fileUrl = `/api/download/${jobId}/${key}`;
    let previewHtml = '';
    if (key === 'thumbnail') {
      previewHtml = `<img src="${fileUrl}" style="width: 100%; border-radius: 8px; margin-top: 4px; border: 1px solid var(--border);" alt="Thumbnail Preview">`;
    } else if (key === 'lyrics_video' || key === 'instrumental') {
      previewHtml = `<video controls src="${fileUrl}" style="width: 100%; border-radius: 8px; margin-top: 4px; border: 1px solid var(--border);"></video>`;
    }
    
    return `
      <div class="result-card" style="height: 100%;">
        <div class="result-icon">${m.icon}</div>
        <div class="result-name">${m.label}</div>
        <div class="result-meta">${m.hint}</div>
        ${previewHtml}
        <a class="btn-dl" href="${fileUrl}" download style="margin-top: auto;">
          ⬇ Download
        </a>
      </div>`;
  }).join('');

  if (fileKeys.includes('lyrics_video')) {
    resultsGrid.innerHTML += `
      <div class="result-card" style="height: 100%; display: flex; flex-direction: column; justify-content: center; align-items: center;">
        <div class="result-icon">📤</div>
        <div class="result-name">RepostFlow</div>
        <div class="result-meta">Publish to your YouTube channels</div>
        <button type="button" class="btn-dl" data-repost="${jobId}" style="margin-top: auto;">Send to RepostFlow</button>
        <div class="result-meta" role="status"></div>
      </div>`;
  }

  // Add the Edit button card
  resultsGrid.innerHTML += `
      <div class="result-card" style="height: 100%; display: flex; flex-direction: column; justify-content: center; align-items: center; border-color: var(--accent2);">
        <div class="result-icon">✏️</div>
        <div class="result-name">Lyric Editor</div>
        <div class="result-meta">Fix timings & reposition lines</div>
        <a class="btn-dl" href="/editor?job_id=${jobId}" target="_blank" style="margin-top: auto; background: var(--accent2); color: #fff; border-color: var(--accent2);">
          Open Editor in New Tab
        </a>
      </div>`;
}

// ── Style picker, built from /api/style_specs ────────────────────────────
const styleGrid = document.getElementById('styleCards');
const tunePanel = document.getElementById('styleTune');
const tuneGrid = document.getElementById('styleTuneGrid');
const tuneTitle = document.getElementById('styleTuneTitle');
const tuneReset = document.getElementById('styleReset');
const styleOptionsInput = document.getElementById('style_options');
const fontSelect = document.getElementById('font_name');

let styleSpecs = [];
let activeStyle = null;
let styleValues = {};

function previewMarkup(layout) {
  switch (layout) {
    case 'bar':
      return '<div class="sp-bar"><div class="sp-bar-strip"><span class="sp-text"><span class="sp-hl">Lyrics</span> here</span></div></div>';
    case 'two':
      return '<div class="sp-two"><div class="sp-cur">Current line</div><div class="sp-next">Next line here</div></div>';
    case 'teleprompter':
      return '<div class="sp-teleprompter"><div class="sp-fl-line sp-fl-past">Earlier line</div><div class="sp-fl-line sp-fl-past">Previous line</div><div class="sp-fl-line sp-fl-cur">Current line</div><div class="sp-fl-line sp-fl-next">Next line</div></div>';
    case 'stack':
      return '<div class="sp-stack"><div class="sp-row">earlier line</div><div class="sp-row">previous line</div><div class="sp-row cur">current line</div></div>';
    case 'word':
      return '<span class="sp-text">WORD</span>';
    case 'vhs':
    case 'kinetic':
      return '<span class="sp-text">LYRICS</span>';
    case 'quote':
      return '<span class="sp-text">a quiet line</span>';
    default:
      return '<span class="sp-text">Lyrics here</span>';
  }
}

function optionDefaults(style) {
  return window.LF_STYLE_TUNE.defaults(style);
}

function syncStyleOptions() {
  if (styleOptionsInput) styleOptionsInput.value = JSON.stringify(styleValues);
  scheduleStylePreview(450);
}

function activePreview() {
  if (!activeStyle) return null;
  return styleGrid.querySelector('.style-card[data-style="' + activeStyle.id + '"] .style-preview');
}

function applyPreviewVars() {
  const preview = activePreview();
  if (!preview) return;
  const value = (key, fallback) => Number(styleValues[key] ?? fallback);
  preview.style.setProperty('--pv-tracking', value('tracking', 0.5) + 'px');
  preview.style.setProperty('--pv-scale', String(1 + (value('pop_scale', 100) - 100) / 400));
  preview.style.setProperty('--pv-glow', value('glow', 18) + 'px');
  preview.style.setProperty('--pv-bar', String(value('bar_opacity', 82) / 100));
  preview.classList.toggle('pv-upper', !!styleValues.uppercase);
}

function replayPreview() {
  const preview = activePreview();
  if (!preview) return;
  preview.querySelectorAll('.sp-text').forEach(node => {
    node.style.animation = 'none';
    void node.offsetWidth;
    node.style.animation = '';
  });
}

// ── Named presets ───────────────────────────────────────────────────────
const presetsWrap = document.getElementById('stylePresets');
const presetsList = document.getElementById('stylePresetsList');
const presetStatus = document.getElementById('presetStatus');
const presetSave = document.getElementById('styleSavePreset');
let stylePresets = [];

function setPresetStatus(text) {
  if (!presetStatus) return;
  presetStatus.textContent = text;
  clearTimeout(setPresetStatus._timer);
  setPresetStatus._timer = setTimeout(() => { presetStatus.textContent = ''; }, 4000);
}

async function loadPresets() {
  try {
    const res = await fetch('/api/style_presets');
    const data = await res.json();
    stylePresets = Array.isArray(data.presets) ? data.presets : [];
  } catch (err) {
    console.warn('Presets unavailable:', err);
    stylePresets = [];
  }
  renderPresets();
}

function renderPresets() {
  if (!presetsWrap || !presetsList) return;
  presetsWrap.hidden = !stylePresets.length;
  presetsList.innerHTML = stylePresets.map(preset => `
    <span class="preset-chip">
      <button type="button" class="preset-apply" data-preset-apply="${escapeHtml(preset.id)}" title="Apply ${escapeHtml(preset.name)}">${escapeHtml(preset.name)}</button>
      <button type="button" class="preset-mini" data-preset-rename="${escapeHtml(preset.id)}" title="Rename">✎</button>
      <button type="button" class="preset-mini" data-preset-delete="${escapeHtml(preset.id)}" title="Delete">✕</button>
    </span>`).join('');
}

function applyPreset(preset) {
  const style = styleSpecs.find(item => item.id === preset.style_id);
  if (!style) {
    setPresetStatus('That style is no longer available.');
    return;
  }
  selectStyle(style.id);
  styleValues = { ...optionDefaults(style), ...(preset.style_options || {}) };
  if (fontSelect && preset.font_name) fontSelect.value = preset.font_name;
  [['active_color', preset.active_color], ['upcoming_color', preset.upcoming_color], ['sung_color', preset.sung_color]]
    .forEach(([id, value]) => {
      const el = document.getElementById(id);
      if (el && value) el.value = value;
    });
  const active = document.getElementById('active_color');
  const upcoming = document.getElementById('upcoming_color');
  if (active) styleGrid.style.setProperty('--pv-active', active.value || '#ff3c64');
  if (upcoming) styleGrid.style.setProperty('--pv-upcoming', upcoming.value || '#8b8b96');
  onTuneChange('uppercase', !!styleValues.uppercase);
  setPresetStatus('Applied ' + preset.name);
}

async function saveCurrentPreset() {
  if (!activeStyle) return;
  const suggested = activeStyle.label + ' custom';
  const name = (window.prompt('Name this preset', suggested) || '').trim();
  if (!name) return;
  const body = {
    name: name.slice(0, 40),
    style_id: activeStyle.id,
    style_options: styleValues,
    font_name: fontSelect ? fontSelect.value : 'NEDO',
    font_size: Number(document.getElementById('font_size').value || 90),
    active_color: document.getElementById('active_color').value,
    upcoming_color: document.getElementById('upcoming_color').value,
    sung_color: document.getElementById('sung_color').value,
  };
  try {
    const res = await fetch('/api/style_presets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.id) throw new Error(data.error || 'Could not save the preset.');
    await loadPresets();
    setPresetStatus('Saved “' + data.name + '”');
  } catch (err) {
    setPresetStatus(err.message);
  }
}

async function deletePreset(preset) {
  if (!window.confirm('Delete preset “' + preset.name + '”?')) return;
  try {
    const res = await fetch('/api/style_presets/' + encodeURIComponent(preset.id), { method: 'DELETE' });
    if (!res.ok) throw new Error('Could not delete the preset.');
    await loadPresets();
    setPresetStatus('Deleted');
  } catch (err) {
    setPresetStatus(err.message);
  }
}

async function renamePreset(preset) {
  const name = (window.prompt('Rename preset', preset.name) || '').trim();
  if (!name || name === preset.name) return;
  try {
    const res = await fetch('/api/style_presets/' + encodeURIComponent(preset.id), {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name.slice(0, 40) }),
    });
    if (!res.ok) throw new Error('Could not rename the preset.');
    await loadPresets();
    setPresetStatus('Renamed');
  } catch (err) {
    setPresetStatus(err.message);
  }
}

function exportPresets() {
  if (!stylePresets.length) {
    setPresetStatus('Nothing to export yet.');
    return;
  }
  const blob = new Blob([JSON.stringify({ version: 1, presets: stylePresets }, null, 2)],
    { type: 'application/json' });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = 'lyric-presets.json';
  link.click();
  URL.revokeObjectURL(link.href);
}

async function importPresets(file) {
  if (!file) return;
  let data;
  try {
    data = JSON.parse(await file.text());
  } catch (err) {
    setPresetStatus('That file is not valid JSON.');
    return;
  }
  const list = Array.isArray(data) ? data : (Array.isArray(data.presets) ? data.presets : []);
  if (!list.length) {
    setPresetStatus('No presets in that file.');
    return;
  }
  let saved = 0;
  let skipped = 0;
  for (const item of list.slice(0, 50)) {
    try {
      const res = await fetch('/api/style_presets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...item, name: item.name || 'Imported preset' }),
      });
      if (res.ok) saved += 1;
      else skipped += 1;
    } catch (err) {
      skipped += 1;
    }
  }
  await loadPresets();
  setPresetStatus(`Imported ${saved}${skipped ? ` · skipped ${skipped}` : ''}`);
}

if (presetsList) {
  presetsList.addEventListener('click', event => {
    const apply = event.target.closest('[data-preset-apply]');
    const rename = event.target.closest('[data-preset-rename]');
    const remove = event.target.closest('[data-preset-delete]');
    const id = (apply && apply.dataset.presetApply) || (rename && rename.dataset.presetRename)
      || (remove && remove.dataset.presetDelete);
    const preset = stylePresets.find(item => item.id === id);
    if (!preset) return;
    if (apply) applyPreset(preset);
    else if (rename) renamePreset(preset);
    else if (remove) deletePreset(preset);
  });
}
if (presetSave) presetSave.addEventListener('click', saveCurrentPreset);
document.getElementById('presetExport')?.addEventListener('click', exportPresets);
document.getElementById('presetImportBtn')?.addEventListener('click', () => {
  document.getElementById('presetImport')?.click();
});
document.getElementById('presetImport')?.addEventListener('change', event => {
  importPresets(event.target.files && event.target.files[0]);
  event.target.value = '';
});

function onTuneChange(key, value) {
  styleValues[key] = value;
  syncStyleOptions();
  applyPreviewVars();
  replayPreview();
}

function buildTune(style) {
  if (!tunePanel) return;
  tunePanel.hidden = false;
  tuneTitle.textContent = 'Fine-tune ' + style.label;
  window.LF_STYLE_TUNE.build(tuneGrid, style, styleValues, onTuneChange);
}

function keptEffects() {
  return Object.fromEntries(
    Object.entries(styleValues || {}).filter(([key]) => key.startsWith('effect')));
}

function selectStyle(id) {
  const style = styleSpecs.find(item => item.id === id) || styleSpecs[0];
  if (!style) return;
  activeStyle = style;
  // Carry over every setting the new style also has, so switching style
  // keeps the user's tuning.
  const defaults = optionDefaults(style);
  const carried = Object.fromEntries(
    Object.entries(styleValues || {}).filter(([key]) => key in defaults));
  styleValues = { ...defaults, ...carried, ...keptEffects() };
  styleGrid.querySelectorAll('.style-card').forEach(card => {
    card.classList.toggle('sc-selected', card.dataset.style === style.id);
  });
  const radio = styleGrid.querySelector('input[value="' + style.id + '"]');
  if (radio) radio.checked = true;
  buildTune(style);
  syncStyleOptions();
  applyPreviewVars();
  replayPreview();
  scheduleStylePreview(0);
}

async function loadStyles() {
  try {
    const res = await fetch('/api/style_specs');
    const data = await res.json();
    styleSpecs = Array.isArray(data.styles) ? data.styles : [];
  } catch (err) {
    console.warn('Style catalogue unavailable:', err);
    styleSpecs = [];
  }
  if (!styleSpecs.length) {
    styleGrid.innerHTML = '<div class="style-desc">Style catalogue unavailable — the Classic preset will be used.</div>';
    return;
  }
  styleGrid.innerHTML = styleSpecs.map(style => `
    <label class="style-card${style.id === 'classic' ? ' sc-selected' : ''}" data-style="${escapeHtml(style.id)}">
      <input type="radio" name="lyric_style" value="${escapeHtml(style.id)}"${style.id === 'classic' ? ' checked' : ''}>
      <div class="style-preview sp-${escapeHtml(style.layout)}">${previewMarkup(style.layout)}</div>
      <div class="style-info">
        <div class="style-name">${escapeHtml(style.label)}</div>
        <div class="style-desc">${escapeHtml(style.desc)}</div>
      </div>
    </label>`).join('');
  styleGrid.querySelectorAll('.style-card').forEach(card => {
    card.addEventListener('click', () => selectStyle(card.dataset.style));
  });
  selectStyle('classic');
  loadPresets();
  if (restyleStyle) {
    restyleStyle.innerHTML = styleSpecs
      .map(style => `<option value="${escapeHtml(style.id)}">${escapeHtml(style.label)}</option>`)
      .join('');
  }
}

if (tuneReset) {
  tuneReset.addEventListener('click', () => {
    if (!activeStyle) return;
    styleValues = optionDefaults(activeStyle);
    buildTune(activeStyle);
    syncStyleOptions();
    applyPreviewVars();
    replayPreview();
    scheduleStylePreview(0);
  });
}

// ── Live sample render (server-rendered, cached by content hash) ─────────
const previewLive = document.getElementById('stylePreviewLive');
const previewVideo = document.getElementById('stylePreviewVideo');
const previewNote = document.getElementById('stylePreviewNote');
let previewTimer = null;
let previewToken = 0;
let lastPreviewUrl = '';
let previewMediaHash = '';

function scheduleStylePreview(delay = 450) {
  if (!previewLive) return;
  clearTimeout(previewTimer);
  previewTimer = setTimeout(fetchStylePreview, delay);
}

const triedBackdrops = new WeakSet();
async function fetchStylePreview() {
  if (!activeStyle) return;
  // Pick up an already-chosen background the sample hasn't used yet.
  const chosen = document.getElementById('background')?.files?.[0];
  if (chosen && !previewMediaHash && !triedBackdrops.has(chosen)) {
    triedBackdrops.add(chosen);
    await uploadPreviewMedia(chosen);
    return;                                        // upload re-schedules the render
  }
  const token = ++previewToken;
  const colour = id => document.getElementById(id)?.value || '';
  const body = {
    lyric_style: activeStyle.id,
    font_name: fontSelect ? fontSelect.value : 'NEDO',
    font_size: Number(document.getElementById('font_size')?.value || 90),
    active_color: colour('active_color'),
    upcoming_color: colour('upcoming_color'),
    sung_color: colour('sung_color'),
    word_highlight: !!document.getElementById('word_highlight')?.checked,
    style_options: styleValues,
    media_hash: previewMediaHash || undefined,
  };

  previewLive.hidden = false;
  previewLive.classList.add('loading');
  previewNote.textContent = 'Rendering sample…';
  previewNote.classList.add('busy');

  try {
    const res = await fetch('/api/style_preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (token !== previewToken) return;
    if (res.status === 429) {
      previewNote.textContent = 'Previews are catching up…';
      return;
    }
    if (!res.ok || !data.url) throw new Error(data.error || 'Preview unavailable');
    // Only reload when the clip actually changed; re-assigning the same src can
    // stall playback instead of restarting it.
    if (data.url !== lastPreviewUrl) {
      lastPreviewUrl = data.url;
      previewVideo.src = data.url;
      previewVideo.load();
    }
    const started = previewVideo.play();
    if (started && started.catch) started.catch(() => {});
    previewNote.textContent = data.cached ? 'Sample render · cached' : 'Sample render';
  } catch (err) {
    if (token !== previewToken) return;
    // Keep the last successful clip on screen rather than a black box.
    previewNote.textContent = lastPreviewUrl
      ? 'Preview unavailable — showing the last sample'
      : (err.message || 'Preview unavailable');
  } finally {
    if (token === previewToken) {
      previewLive.classList.remove('loading');
      previewNote.classList.remove('busy');
    }
  }
}

// Arrow keys move through the style radio group like a native radio row.
if (styleGrid) {
  styleGrid.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
    const cards = Array.from(styleGrid.querySelectorAll('.style-card'));
    const index = cards.findIndex(card => activeStyle && card.dataset.style === activeStyle.id);
    if (index < 0) return;
    event.preventDefault();
    const step = (event.key === 'ArrowRight' || event.key === 'ArrowDown') ? 1 : -1;
    const next = cards[(index + step + cards.length) % cards.length];
    selectStyle(next.dataset.style);
    const radio = next.querySelector('input[type="radio"]');
    if (radio) radio.focus();
  });
}

['font_size', 'active_color', 'upcoming_color', 'sung_color', 'word_highlight']
  .forEach(id => document.getElementById(id)?.addEventListener('change', () => scheduleStylePreview(0)));
if (fontSelect) fontSelect.addEventListener('change', () => scheduleStylePreview(0));

// Optional background image for the samples.
const previewMediaToggle = document.getElementById('previewUseMedia');
const previewMediaInput = document.getElementById('previewMediaFile');
const previewMediaName = document.getElementById('previewMediaName');
const previewMediaClear = document.getElementById('previewMediaClear');

async function uploadPreviewMedia(file) {
  if (!file) return;
  const form = new FormData();
  form.append('file', file);
  previewMediaName.textContent = 'Uploading…';
  try {
    const res = await fetch('/api/style_preview/media', { method: 'POST', body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.hash) throw new Error(data.error || 'Could not use that image.');
    previewMediaHash = data.hash;
    previewMediaName.textContent = file.name;
    previewMediaClear.hidden = false;
    if (previewMediaToggle) previewMediaToggle.checked = true;
    scheduleStylePreview(0);
  } catch (err) {
    previewMediaHash = '';
    previewMediaName.textContent = err.message || 'Could not use that image.';
    if (previewMediaToggle) previewMediaToggle.checked = false;
    scheduleStylePreview(0);
  }
}

previewMediaToggle?.addEventListener('change', () => {
  if (previewMediaToggle.checked && !previewMediaHash) {
    previewMediaInput?.click();
    return;
  }
  if (!previewMediaToggle.checked) {
    previewMediaHash = '';
    previewMediaName.textContent = 'Gradient backdrop';
    previewMediaClear.hidden = true;
  }
  scheduleStylePreview(0);
});
previewMediaInput?.addEventListener('change', event => {
  uploadPreviewMedia(event.target.files && event.target.files[0]);
  event.target.value = '';
});
previewMediaClear?.addEventListener('click', () => {
  previewMediaHash = '';
  previewMediaName.textContent = 'Gradient backdrop';
  previewMediaClear.hidden = true;
  if (previewMediaToggle) previewMediaToggle.checked = false;
  scheduleStylePreview(0);
});
// The artwork chosen in step 3 (upload or gallery) becomes the sample backdrop
// and sets the upcoming-word colour from its dominant hue.
function dominantAccent(file) {
  return new Promise(resolve => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      const canvas = document.createElement('canvas');
      canvas.width = 64; canvas.height = 36;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(img, 0, 0, 64, 36);
      const px = ctx.getImageData(0, 0, 64, 36).data;
      const bins = Array.from({ length: 12 }, () => ({ w: 0, x: 0, y: 0 }));
      for (let i = 0; i < px.length; i += 4) {
        const r = px[i] / 255, g = px[i + 1] / 255, b = px[i + 2] / 255;
        const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
        const sat = max ? d / max : 0;
        if (d < 0.08 || max < 0.2) continue;       // skip greys and near-black
        let h = max === r ? ((g - b) / d) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
        h = ((h * 60) + 360) % 360;
        const weight = sat * max;
        const bin = bins[Math.floor(h / 30) % 12];
        bin.w += weight;
        bin.x += Math.cos(h * Math.PI / 180) * weight;
        bin.y += Math.sin(h * Math.PI / 180) * weight;
      }
      const best = bins.reduce((a, b) => (b.w > a.w ? b : a));
      if (best.w < 1) { resolve(null); return; }    // greyscale art: keep current colour
      const hue = (Math.atan2(best.y, best.x) * 180 / Math.PI + 360) % 360;
      // Fixed vivid, light tone so words stay readable over the artwork.
      const s = 0.85, l = 0.62;
      const k = n => (n + hue / 30) % 12;
      const a = s * Math.min(l, 1 - l);
      const f = n => Math.round(255 * (l - a * Math.max(-1, Math.min(k(n) - 3, 9 - k(n), 1))));
      resolve('#' + [f(0), f(8), f(4)].map(v => v.toString(16).padStart(2, '0')).join(''));
    };
    img.onerror = () => { URL.revokeObjectURL(url); resolve(null); };
    img.src = url;
  });
}

document.getElementById('background')?.addEventListener('change', async event => {
  const file = event.target.files && event.target.files[0];
  if (!file) return;
  const accent = await dominantAccent(file);
  const upcoming = document.getElementById('upcoming_color');
  if (accent && upcoming) {
    upcoming.value = accent;
    upcoming.dispatchEvent(new Event('input'));    // refreshes the style-card swatches
  }
  uploadPreviewMedia(file);                        // also re-renders the sample
});

['active_color', 'upcoming_color', 'sung_color']
  .forEach(id => document.getElementById(id)?.addEventListener('input', () => scheduleStylePreview(700)));

(function bindPreviewColours() {
  [
    ['active_color', '--pv-active', '#ff3c64'],
    ['upcoming_color', '--pv-upcoming', '#8b8b96'],
  ].forEach(([id, variable, fallback]) => {
    const input = document.getElementById(id);
    if (!input || !styleGrid) return;
    styleGrid.style.setProperty(variable, input.value || fallback);
    input.addEventListener('input', () => {
      styleGrid.style.setProperty(variable, input.value || fallback);
    });
  });
})();

loadStyles();

function showError(msg, resumable = false) {
  progressPanel.classList.remove('visible');
  errorBanner.textContent = '⚠ ' + msg;
  errorBanner.classList.add('visible');
  if (resumable) {
    resumeJobId = null; // keep previous behavior: resume button is wired by onResumeJob, not here
    btnResume.style.display = 'none';
  } else {
    btnResume.style.display = 'none';
    resumeJobId = null;
  }
  btnProcess.disabled = false;
  btnProcess.textContent = '⚡ Generate Lyrics Video, Instrumental & Thumbnail';
  spinner.style.display = '';
  showJobs();
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }
