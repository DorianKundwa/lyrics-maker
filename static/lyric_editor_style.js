/**
 * Lyric Editor — style selector and fine-tune controls.
 *
 * Builds the controls from /api/style_specs with the shared LF_STYLE_TUNE
 * module, then keeps LE.lyricStyle / LE.styleOptions in sync so the normal
 * editor save (PATCH /alignment/<job_id>) persists them for the re-render.
 */
(function () {
  'use strict';

  const select = document.getElementById('leStyleSelect');
  const tune = document.getElementById('leTune');
  if (!select || !tune) return;

  let specs = [];
  let active = null;
  let values = {};

  function syncLE() {
    if (!window.LE || !active) return;
    LE.lyricStyle = active.id;
    LE.styleOptions = values;
  }

  function renderTune() {
    window.LF_STYLE_TUNE.build(tune, active, values, (key, value) => {
      values[key] = value;
      syncLE();
      if (window.LE_Actions) LE_Actions.scheduleAutoSave();
    });
  }

  function choose(style) {
    active = style;
    const effects = Object.fromEntries(
      Object.entries(values).filter(([key]) => key.startsWith('effect')));
    values = { ...window.LF_STYLE_TUNE.defaults(style), ...effects };
    select.value = style.id;
    renderTune();
    syncLE();
    if (window.LE_Actions) LE_Actions.scheduleAutoSave();
  }

  async function init() {
    const jobId = new URLSearchParams(window.location.search).get('job_id');
    if (!jobId) return;
    try {
      const [specsRes, alignRes] = await Promise.all([
        fetch('/api/style_specs'),
        fetch(`/alignment/${encodeURIComponent(jobId)}`),
      ]);
      const specData = await specsRes.json().catch(() => ({}));
      const align = await alignRes.json().catch(() => ({}));
      specs = Array.isArray(specData.styles) ? specData.styles : [];
      if (!specs.length) return;

      select.innerHTML = specs
        .map(style => `<option value="${style.id}">${style.label}</option>`)
        .join('');
      active = specs.find(style => style.id === align.lyric_style) || specs[0];
      values = {
        ...window.LF_STYLE_TUNE.defaults(active),
        ...(align.style_options || {}),
      };
      select.value = active.id;
      renderTune();
      syncLE();

      select.addEventListener('change', () => {
        const style = specs.find(item => item.id === select.value);
        if (style) choose(style);
      });
    } catch (err) {
      console.warn('[LE] Style panel unavailable:', err);
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
