(() => {
  const dialog = document.getElementById('galleryDialog');
  const body = document.getElementById('galleryBody');
  const status = document.getElementById('galleryStatus');
  const input = document.getElementById('background');
  let loaded = false;

  async function load() {
    const res = await fetch('/static/backgrounds/index.json');
    if (!res.ok) throw new Error('Could not load the gallery.');
    const grids = {};
    for (const item of await res.json()) {
      if (!grids[item.group]) {
        const heading = document.createElement('h4');
        heading.textContent = item.group;
        grids[item.group] = document.createElement('div');
        grids[item.group].className = 'gallery-grid';
        body.append(heading, grids[item.group]);
      }
      const button = document.createElement('button');
      button.type = 'button';
      button.dataset.file = item.file;
      button.title = `Photo by ${item.author}`;
      const img = document.createElement('img');
      img.loading = 'lazy';
      img.src = `/static/backgrounds/thumbs/${item.file}`;
      img.alt = `${item.group} background by ${item.author}`;
      button.append(img);
      grids[item.group].append(button);
    }
    loaded = true;
  }

  async function open() {
    status.textContent = '';
    dialog.showModal();
    if (loaded) return;
    try { await load(); } catch (err) { status.textContent = err.message; }
  }

  // Put the picture into the normal upload box, so every upload path works unchanged.
  async function pick(button) {
    status.textContent = 'Loading…';
    try {
      const res = await fetch(`/static/backgrounds/${button.dataset.file}`);
      if (!res.ok) throw new Error('Could not load that picture.');
      const files = new DataTransfer();
      const name = `gallery-${button.dataset.file}`;
      files.items.add(new File([await res.blob()], name, { type: 'image/jpeg' }));
      input.files = files.files;
      input.closest('.drop-zone').classList.add('filled');
      document.getElementById('fn-bg').textContent = name;
      input.dispatchEvent(new Event('change'));
      body.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b === button)));
      dialog.close();
    } catch (err) {
      status.textContent = err.message;
    }
  }

  document.getElementById('btnGallery').addEventListener('click', open);
  document.getElementById('galleryClose').addEventListener('click', () => dialog.close());
  body.addEventListener('click', event => {
    const button = event.target.closest('button[data-file]');
    if (button) pick(button);
  });
})();
