/**
 * Shared fine-tune controls for lyric styles.
 *
 * Used by the main picker (index.html) and the Lyric Editor, so both build the
 * same controls from /api/style_specs instead of duplicating the markup.
 *
 * Exposes window.LF_STYLE_TUNE:
 *   defaults(styleSpec) -> {key: default}
 *   build(container, styleSpec, values, onChange) -> void
 */
(function () {
  'use strict';

  function defaults(styleSpec) {
    const out = {};
    ((styleSpec && styleSpec.options) || []).forEach(spec => { out[spec.key] = spec.default; });
    return out;
  }

  function control(spec, values, onChange) {
    const row = document.createElement('div');
    row.className = 'tune-row' + (spec.kind === 'toggle' ? ' tune-toggle' : '');
    const id = 'tune-' + (spec.key || 'option');

    if (spec.kind === 'toggle') {
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.id = id;
      input.checked = !!values[spec.key];
      input.addEventListener('change', () => onChange(spec.key, input.checked));
      const label = document.createElement('label');
      label.htmlFor = id;
      label.textContent = spec.label;
      row.append(input, label);
      return row;
    }

    if (spec.kind === 'select') {
      const label = document.createElement('label');
      label.htmlFor = id;
      label.textContent = spec.label;
      const select = document.createElement('select');
      select.id = id;
      (spec.choices || []).forEach(choice => {
        const option = document.createElement('option');
        option.value = choice.value;
        option.textContent = choice.label;
        select.appendChild(option);
      });
      select.value = String(values[spec.key]);
      select.addEventListener('change', () => onChange(spec.key, select.value));
      row.append(label, select);
      return row;
    }

    const label = document.createElement('label');
    label.htmlFor = id;
    const name = document.createElement('span');
    name.textContent = spec.label;
    const output = document.createElement('output');
    const input = document.createElement('input');
    input.type = 'range';
    input.id = id;
    input.min = spec.min;
    input.max = spec.max;
    input.step = spec.step;
    input.value = values[spec.key];
    const render = () => { output.textContent = input.value + (spec.unit || ''); };
    render();
    input.addEventListener('input', () => {
      const value = Number(input.value);
      render();
      onChange(spec.key, value);
    });
    label.append(name, output);
    row.append(label, input);
    return row;
  }

  function build(container, styleSpec, values, onChange) {
    if (!container) return;
    container.innerHTML = '';
    const groups = new Map();
    ((styleSpec && styleSpec.options) || []).forEach(spec => {
      const group = spec.group || 'Style';
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push(spec);
    });
    groups.forEach((specs, group) => {
      const heading = document.createElement('div');
      heading.className = 'tune-group';
      heading.textContent = group;
      container.appendChild(heading);
      specs.forEach(spec => container.appendChild(control(spec, values, onChange)));
    });
  }

  window.LF_STYLE_TUNE = { defaults, build };
})();
