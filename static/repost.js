/**
 * "Send to RepostFlow" buttons, on the results panel and in the Lyric Editor.
 * Any button with data-repost="<job id>" works; the message goes in the
 * element right after it.
 */
(function () {
  'use strict';

  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-repost]');
    if (!button) return;
    const status = button.nextElementSibling;
    const say = text => { if (status) status.textContent = text; };

    button.disabled = true;
    say('Copying…');
    try {
      const res = await fetch('/api/repostflow/' + encodeURIComponent(button.dataset.repost),
        { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || 'Could not send the video.');
      say((data.already ? 'Already sent. ' : 'Sent. ') +
        'Publish it in RepostFlow. Folder: ' + data.folder);
    } catch (error) {
      say(error.message);
    } finally {
      button.disabled = false;
    }
  });
})();
