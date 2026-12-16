# 🎵 LyricForge — Lyrics Video Maker

A self-hosted web app that takes your audio, lyrics, background image, and optional outro — and automatically renders:

- **🎬 Lyrics Video** — 1920×1080 MP4 with synced subtitles
- **🎵 Instrumental Video** — Same as above, lyrics-free
- **🖼 YouTube Thumbnail** — 1280×720 JPEG, print-ready

---

## Requirements

| Tool | Version |
|------|---------|
| Python | 3.9–3.12 |
| FFmpeg | 5.0+ (with libass, libx264) |

### Install FFmpeg

```bash
# Ubuntu / Debian
sudo apt install ffmpeg

# macOS (Homebrew)
brew install ffmpeg

# Windows — download from https://ffmpeg.org/download.html
```

---

## Installation

```bash
cd lyrics-video-maker
python -m venv venv
```

Windows:

```bat
venv\Scripts\python.exe -m pip install -r requirements.txt
```

macOS / Linux:

```bash
source venv/bin/activate
pip install -r requirements.txt
```

For the exact versions CI tests with, install `requirements.lock` instead. After
changing `requirements.txt`, rebuild it with
`uv pip compile requirements.txt requirements-dev.txt --universal --python-version 3.9 -o requirements.lock`.
The optional Aeneas fallback is separate: `pip install -r requirements-aeneas.txt`
after the line above (it needs a C compiler and eSpeak).

The alignment and stem dependencies are large: torch/torchaudio plus model
weights on first use. The default `combo` aligner downloads the ~1.2 GB MMS_FA
checkpoint; WhisperX, if you switch to it, downloads the Whisper `small` model
plus a language-specific alignment model; Demucs is ~1.3 GB. Without these, the
app falls back to Aeneas timing and FFmpeg phase cancellation.

### Optional: lyrics provider token

Lyrics search works without configuration (LRCLIB). Genius needs an access
token, which goes in a `.env` file in the project root:

```
GENIUS_ACCESS_TOKEN=your_token_here
```

Only `GENIUS_ACCESS_TOKEN` is read; the other Genius values are ignored.

---

## Running the Server

### Windows

Double-click **`run.bat`**. It runs from the project folder, checks the WhisperX
alignment stack (and offers to install `requirements.txt` if anything is
missing), picks a free port, and opens the browser.

### Any platform

```bash
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Then open **http://localhost:8000** in your browser.

The server listens on `127.0.0.1` only, so other devices on your network can't reach it. To allow access from other machines, change the host to `0.0.0.0`, but only on a trusted network: the app has no login. Also set `LYRIC_ALLOWED_HOSTS` to the name or IP address you type into the browser, or requests are refused.

---

## Usage

1. **Fill in song info** — Title and artist name (used in thumbnail and title watermark)
2. **Upload Main Audio** — MP3, WAV, M4A, OGG, or any format FFmpeg supports
3. **Upload Outro Audio** *(optional)* — Appended to the end of main audio before rendering
4. **Upload Background Image** — JPG, PNG, WEBP in any resolution (auto-cropped to 16:9)
5. **Upload Lyrics File** — see format options below
6. **Choose the vocal language** — English by default; use Auto-detect for non-English lyrics
7. **Untick Render instrumental video** if you only want the lyrics video — with already-timed lyrics it also skips stem separation
8. Click **⚡ Generate** and wait ~1–3 minutes depending on song length
9. Download your outputs: lyrics video, thumbnail, and the instrumental video when you kept it on

---

## Lyrics File Formats

### LRC (recommended — timestamps included)
```
[00:05.00]First line of the song
[00:10.50]Second line here
[01:23.40]Chorus line
```

### Plain text (auto-timed — lines evenly distributed)
```
First line of the song
Second line here
Chorus line
```

LRC files can be downloaded from sites like **lrclib.net**, **kugou.com**, or created with any text editor.

---

## Output Files

| File | Format | Resolution | Notes |
|------|--------|-----------|-------|
| `lyrics_video.mp4` | H.264 MP4 | 1920×1080 | Synced subtitles, ASS format |
| `instrumental.mp4` | H.264 MP4 | 1920×1080 | No lyrics, title watermark only. Only when **Render instrumental video** is ticked |
| `thumbnail.jpg` | JPEG | 1280×720 | Ready for YouTube upload |

All videos are YouTube-ready (yuv420p, AAC 192k, faststart flag).

---

## Project Structure

```
lyrics-video-maker/
├── app.py                 ← FastAPI server, job queue, Lyric Editor endpoints
├── previews.py            ← Style preview and preset routes, preview cache
├── processor.py           ← Lyrics parsing, FFmpeg, thumbnail
├── lyric_styles.py        ← Style presets, per-style options, ASS generation
├── fonts/                 ← OFL font licences (the .ttf files sit in the root: that is the fontsdir)
├── stem_separator.py      ← Demucs vocals/instrumental separation
├── lyrics_fetcher.py      ← LRCLIB / Genius / AZLyrics lookup
├── youtube_downloader.py  ← YouTube → MP3 (yt-dlp)
├── run.bat                ← Windows launcher (dependency check, free port, browser)
├── aligners/
│   ├── __init__.py        ← Engine cascade (WhisperX → combo → forced → Aeneas)
│   ├── alignment_combo.py ← Forced alignment + Whisper repair of flagged lines
│   ├── forced_align_mms.py← MMS_FA CTC forced alignment
│   ├── alignment_whisperx.py
│   └── alignment_aeneas.py
├── static/                ← Web UI (index.html, app.js, app.css) and Lyric Editor modules
├── tests/                 ← pytest suite
├── tools/eval_alignment.py← JamendoLyrics accuracy harness
├── uploads/               ← Temporary uploads (auto-created)
├── outputs/               ← Rendered files (auto-created, pruned after 7 days)
└── alignments/            ← Editor audio/background copies (pruned after 7 days)
```

---

## How It Works

1. Uploaded files are saved to `uploads/<job-id>/`
2. A background task is queued immediately
3. The processor:
   - Parses LRC/TXT lyrics into timed segments
   - Generates an ASS subtitle file for FFmpeg
   - Concatenates main audio + outro (if provided)
   - Separates vocals/instrumental with the chosen stem engine, skipped when timed lyrics need no vocals and the instrumental video is off
   - Renders the instrumental video with `ffmpeg -loop 1` (skipped when you untick Render instrumental video)
   - Renders the lyrics video with `subtitles=` filter
   - Creates the thumbnail with Pillow (PIL)
4. The browser polls `/api/status/<job_id>` every 1.5 seconds
5. Download links appear for the files that were actually rendered

---

## Lyric styles

Thirteen entries live in `lyric_styles.py` (twelve looks plus a **Custom**
composer). The picker and its Fine-tune panel are built from
`GET /api/style_specs`, so the UI and the renderer read one spec and cannot
drift apart.

| Style | Look | Font | Layout |
|---|---|---|---|
| Classic | Centred, sweeping word fill, 96→100 % pop-in | Arial | centre |
| Karaoke Bar | Bottom strip, dim unsung words, per-word progress rule | Arial | bar |
| Cinematic | Letterbox, serif italic, slow drift, blur-in | Georgia | drift |
| Minimal | Small tracked text, hairline rule under the line | Lato | bottom |
| Bold Pop | Kinetic per-word pop with a computed layout | Anton | word events |
| Neon Glow | Three layers (outer glow → inner glow → core), breath | Arial | glow |
| Two-Line | Accent current line, dimmed smaller next line | Arial | rows |
| Full Lyrics | 3/5/7-row teleprompter, alpha ladder, accent rule | Arial | rows |
| Word Pop | One word at a time, quick scale-in | Bebas Neue | word |
| Stacked | Left column, past lines fading back | Lato | stack |
| Quote Card | Serif italic between two rules over a scrim | Georgia | quote |
| VHS | Chromatic split, scanline bands, per-line jitter | Consolas | chroma |
| Custom | Any layout plus letterbox, glow, scanlines, chroma, scrim, bar | any | chosen |

### Fine-tuning a style

Choosing a style reveals that style's controls under the picker: Outline,
Shadow, Letter spacing, Uppercase, Word highlight, Nudge X/Y for every style,
plus style-specific ones such as glow radius and strength (Neon), bar opacity,
height and progress rule (Karaoke Bar), teleprompter rows and ladder (Full
Lyrics), pop scale and slide (Bold Pop), chroma offset and scanlines (VHS), or
scrim and rules (Quote Card).

Values are posted as a JSON `style_options` field. The server clamps them to the
style's declared ranges, drops unknown keys and replaces junk with defaults
(`lyric_styles.sanitize_style_options`), stores the sanitised dict with the job
and reuses it for the Lyric Editor re-render. Malformed JSON is rejected with a
400; everything else degrades to the defaults rather than failing a render.

### Sample previews

Choosing a style, or changing one of its controls, renders a short sample —
5.8 s, 720p, silent, two fixed lyric lines — and plays it under the picker. You
see the real FFmpeg/libass output (fonts, sweep, glow, scanlines and all), not a
CSS mock-up.

Samples are cached by a hash of every input that affects the picture: style,
font, size, colours, word highlighting and the sanitised tweaks. `POST
/api/style_preview` answers in ~30 ms for a cached clip and ~2 s for a new one,
and the file is served with `Cache-Control: immutable`.

The cache is laid out for housekeeping:

```
previews/
  _assets/sample_bg.jpg      generated once, atomically
  tmp/<key>.<rand>.mp4       renders only; never served
  v1/<key>.mp4               finished clips, version in the folder name
```

A render is published with an atomic `os.replace` only after FFmpeg exits
cleanly, so a timeout or a killed process leaves no cache entry and the next
click retries instead of serving a truncated clip. At most 8 preview renders
may be in flight or queued (`429` beyond that, which the picker shows as
“Previews are catching up…”), the per-key locks are dropped once idle, and
the 80 newest clips / 7 days are kept. Scratch work older than an hour, orphan
subtitles, clips from an older version and the legacy flat layout are pruned.
Bump `PREVIEW_VERSION` in `previews.py` to invalidate every clip when the sample
script or render settings change.

The picker annotates the sample (`aria-live`) and keeps the last successful
clip on screen while a new one renders or if a request fails. Style cards are
real radio buttons: Tab reaches them and the arrow keys move the selection.

### Custom style

The **Custom** card composes an existing layout (centre, bar, cinematic,
minimal, bold pop, two-line, teleprompter, stacked, one-word, neon, quote or
VHS) with optional decoration: letterbox, glow radius/strength, scanlines,
chromatic aberration, a dark scrim and the karaoke bar controls. It is a normal
entry in `STYLE_SPECS` with a superset of options; `lyric_styles._compose_style`
resolves those options into a concrete `LyricStyle` before rendering, so every
layout keeps its own motion, margins and safe area and there is still only one
rendering path. Invalid layout/fill values fall back to centre + sweep fill.

### Saved presets

The Fine-tune header has **★ Save as preset**. Presets store the style, its
tweaks, font and the three colours in `data/style_presets.json` (atomic writes,
max 50, names trimmed to 40 characters). They appear in a **My presets** row
above the cards: click to apply, ✎ to rename, ✕ to delete, and **Export** /
**Import** move them as JSON. Applying one restores the whole look and refreshes
the sample. The API is `GET/POST /api/style_presets` plus `PATCH/DELETE
/api/style_presets/{id}`; options are sanitised on save, exactly like a render.

### Style controls in the editor

The Lyric Editor now has a Style bar: a style selector plus the same fine-tune
controls, built by the shared `static/style_tune.js` module. Saves include
`lyric_style` and `style_options`, so a re-render can restyle the video while
keeping the corrected timings. `PATCH /alignment/{id}` validates the style and
sanitises the tweaks against it.

### Your own background

“Use my background” in the Fine-tune panel uploads an image (8 MB max, any
format Pillow reads) via `POST /api/style_preview/media`. It is normalised to
1920×1080, stored content-addressed under `previews/_media/<hash>.jpg` and
included in the sample's cache key, so the same image reuses its clips and a
different one renders new ones. **Clear** returns to the gradient. Media is
pruned to the 20 newest files / 7 days.

### Prewarm

A few seconds after startup the server renders the default sample for every
style in the background, one at a time, skipping cached ones. It stops as soon
as a real job is queued and never blocks requests; set `PREVIEW_PREWARM=0` to
turn it off.

### Restyling finished videos

**Previous jobs → Restyle finished videos** re-renders completed jobs with a
different style into a new `lyrics_video_restyled.mp4`, leaving the original
untouched. Tick videos (or **Select all**), pick a style, and **Restyle
selected**; the request goes through the normal render slots and a ⬇ Restyled
button appears when each file is ready. `POST /api/jobs/restyle` accepts up to
10 job ids and reports skipped jobs with reasons (not finished, no alignment,
already restyling); downloads are served by `/api/download_restyled/{job_id}`.
Queued jobs cannot be restyled in place — cancel and resubmit them instead.

Bundled fonts are **Bebas Neue**, **Anton** and **Lato** (SIL OFL, licences in
`fonts/`). The `.ttf` files sit in the project root because that directory is
the `fontsdir` handed to libass.

Layers are plain ASS tags, so the video encode is identical — but libass has to
composite them. Measured on an 8-second 1080p clip, four runs each: Classic
(one text layer) 2.97 s, Neon (three text layers, two blurred) 3.63 s, VHS
(three text layers plus scanline rectangles) 3.79 s. Layered styles therefore
cost roughly 20–28 % more render time for the same encode, which is worth
knowing when queueing a long song.

## Lyric alignment

When the lyrics carry no timestamps, the engines are tried in this order:

1. **Forced + Whisper repair (`combo`, default)** — places every *known* lyric
   word on the isolated vocal with MMS_FA (no transcription in the loop), then
   re-checks only the lines MMS_FA flags with a short faster-whisper window.
   Downloads a ~1.2 GB MMS_FA checkpoint on first use and needs torchaudio
   2.6–2.8 (`torchaudio.functional.forced_align` was removed in 2.9).
2. **MMS_FA only** — set `LYRIC_ALIGN_ENGINE=forced` to skip the repair pass.
3. **WhisperX** — set `LYRIC_ALIGN_ENGINE=whisperx`. It transcribes the vocal
   with Whisper, then matches the transcript words to your lyrics. Worth trying
   when the timing drifts, for example where the lyrics leave out a sung verse or
   chorus.
4. **Aeneas / heuristic** — last-resort fallbacks.

If the selected engine fails, the others are tried in turn, so a missing model
or a failed transcription does not leave you without timed lyrics.

**Vocal Language** on the form defaults to Auto-detect, which reads the language
from your lyrics. Pick one only if it guesses wrong. The hint is passed to
WhisperX and to the combo repair pass; plain MMS_FA forced alignment ignores it.

| Variable | Default | Effect |
|---|---|---|
| `LYRIC_ALIGN_ENGINE` | `combo` | `combo` (default: forced + repair), `forced`, `whisperx`, or `auto` |
| `LYRIC_WHISPER_MODEL` | `small` | faster-whisper model used by the combo repair pass |
| `LYRIC_JOB_CONCURRENCY` | `3` | Default for how many songs may render at once (1–4). The Slots control in the Concurrent jobs panel changes it while running and is saved |
| `LYRIC_STEM_CONCURRENCY` | `1` | How many Demucs stem separations may run at once, process-wide |
| `LYRIC_RENDER_TIMEOUT` | `7200` | Seconds a single FFmpeg/Demucs call may run before it is killed and the job fails with a timeout message |
| `LYRIC_ALIGN_CONCURRENCY` | `1` | How many model-based lyric alignments may run at once, process-wide |
| `LYRIC_ALLOWED_HOSTS` | empty | Extra host names (comma-separated) the server answers to. `localhost`, `127.0.0.1` and `::1` always work; add your machine's address if you open the app from another device |

Stem separation and lyric alignment have independent slots, so with the default
`LYRIC_JOB_CONCURRENCY=3` up to three songs are in progress at any moment and one
can be aligning while another separates stems.

The **Slots − / +** control in the Concurrent jobs panel changes the job count
without a restart. Raising it starts waiting songs straight away; lowering it
lets the songs already rendering finish and admits new work only below the new
count. The choice is stored in `alignments/_settings.json` and overrides
`LYRIC_JOB_CONCURRENCY` on the next start (delete that file to fall back to the
environment value). FFmpeg's thread budget follows the same number. The two ML slots stay at `1`
because each holds a set of model weights (roughly 4 GB per job on GPU); raise
them only on a machine with the VRAM or RAM to hold two or three sets, and expect
Demucs to get slower per song when the CPU is shared.

### Where the time actually goes

Stem separation, not encoding, is the throughput wall. Measured on this machine
(8 CPU threads, no GPU):

| Stage | 10-second clip |
|---|---|
| Demucs `htdemucs` separation | 21.4 s |
| Demucs `htdemucs_ft` separation | 119.2 s |
| Full pipeline, timed lyrics + instrumental video | 30 s (separation included) |
| Full pipeline, timed lyrics, no instrumental video (separation skipped) | 3 s |

Because `LYRIC_STEM_CONCURRENCY` defaults to `1`, a three-slot batch is really
"one separation at a time, then two parallel encodes": a 3.5-minute song spends
roughly seven minutes in Demucs, so songs two and three wait at that gate rather
than rendering alongside song one. The Slots control changes how many songs may
be in flight, not how many may separate stems. Raise `LYRIC_STEM_CONCURRENCY`
only when the RAM can hold another set of Demucs weights — each one is roughly
1.3 GB resident while it runs.

Each job also encodes 1080p twice (instrumental + lyrics). Unticking **Render
instrumental video** removes one full encode; with timed lyrics it removes the
separation as well.

### Vocal isolation quality

Lyric timing is only as good as the vocal track the aligner hears, so the
**Vocal Isolation Quality** control picks which Demucs model separates it:

| Level | Model | Cost | When |
|---|---|---|---|
| `standard` (default) | `htdemucs` | One pass, roughly a minute for a 4-minute song on 8 CPU threads | Everyday renders |
| `high` | `htdemucs_ft` with `--shifts 2 --overlap 0.5` | Four averaged sub-models. 21 s → 119 s on a 10-second clip; a 3.5-minute song ran past 25 minutes in one benchmark attempt, so budget minutes per song rather than a fixed multiplier. First run downloads ~320 MB of weights | Timing still drifts on a dense mix |

Both levels write float32 stems, so the aligner never reads clipped 16-bit audio.
If `htdemucs_ft` cannot be downloaded or run, the job retries `htdemucs` and
records a warning instead of silently dropping to FFmpeg phase cancellation.
There is no GPU here: high quality is opt-in because it is CPU-bound, and with
the default single stem slot several high-quality songs separate one after
another.

Measured on the full JamendoLyrics track `10._Disparan_-_criatura` (stem
separation + MMS_FA forced alignment, no video render): the full mix scored
**95.9 % of word onsets within 0.3 s (MAE 0.057 s)**; the standard Demucs vocal
stem scored **99.5 % (MAE 0.034 s)**. So clean vocals help even when the mix is
already easy to align.

Measure it yourself: `python tools/eval_alignment.py --engine forced --stems
demucs` scores the aligner against JamendoLyrics annotations using separated
stems (`--stems demucs-hq` for high quality, `--stems none` for the full mix).

`LYRIC_HEAVY_CONCURRENCY` is still accepted as an alias for the stem slot, so
existing environments keep working. FFmpeg's encoder threads are divided by
`LYRIC_JOB_CONCURRENCY` so three concurrent renders do not fight over the cores.

Share of word onsets within ±0.3 s of the JamendoLyrics reference, on the app's
Demucs vocal stem, with words paired by their text:

| English song | Combo | WhisperX |
|---|---|---|
| JASON MILLER – Crowd Pleaser (hip-hop) | 96.5% | 87.5% |
| Wordsmith – The Statement (hip-hop) | 98.6% | 89.3% |
| HILA – Give Me the Same (pop) | 92.9% | 81.3% |
| Avercage – Embers (rock) | 52.4% | 19.4% |
| Tom Orlando – The One (R&B) | 86.7% | 61.8% |

On five Spanish songs Combo placed about 93% and WhisperX about 76%. Neither is
dependable on every song: check the timing in the Lyric Editor before publishing.

Re-run the measurement:

```bash
python tools/eval_alignment.py --engine forced
python tools/eval_alignment.py --engine whisperx
```

Runtime on CPU: roughly 1–2 minutes of alignment per song for the forced engine,
several minutes for WhisperX. Details in
[docs/superpowers/specs/2026-10-24-lyrics-alignment-results.md](docs/superpowers/specs/2026-10-24-lyrics-alignment-results.md).

---

## Colab GPU (optional)

Tick **Use a free Colab GPU when online** on the upload form to separate the
vocals and align the lyrics on a Google Colab T4 instead of this computer. Video
rendering stays local. If there is no internet, no GPU, no sign-in or anything
else goes wrong, the song is processed here as usual and the job shows why.

**Each song sent this way is uploaded to your Google account's Colab VM.** Free
GPUs are limited and not guaranteed, and Google's Colab terms for automated use
on the free tier are not clear: read them before relying on it.

Setup, once. Google's Colab CLI runs on Linux and macOS only, so Windows needs
WSL (`wsl --install -d Ubuntu`, then open it and create your user):

```bash
sudo apt-get update && sudo apt-get install -y pipx
pipx install google-colab-cli
pipx inject google-colab-cli keyrings.alt   # remembers the sign-in
~/.local/bin/colab usage                    # opens the Google sign-in
```

`keyrings.alt` stores the sign-in token **unencrypted** in
`~/.local/share/python_keyring/`, and the sign-in covers your Google Cloud
resources, not only Colab. `colab logout` deletes it.

| Variable | Default | Effect |
|---|---|---|
| `LYRIC_COLAB_TIMEOUT` | `900` | Seconds a song may take on Colab before it is done locally instead |
| `LYRIC_COLAB_DISTRO` | `Ubuntu` | WSL distribution holding the Colab CLI (Windows) |

One song uses Colab at a time; others wait for it. Re-aligning in the Lyric
Editor always runs on this computer, and `LYRIC_ALIGN_ENGINE=whisperx` keeps
alignment local (only the separation is sent).

---

## Animations

Pick an **Animation** in a style's fine-tune panel (Effects): snow, rain,
floating particles, bokeh lights, fireflies, twinkling stars, confetti,
bubbles, rising embers, hearts or blossom petals. **Amount** and **Speed**
adjust it. Effects are drawn behind the lyrics in the lyrics video (not the
instrumental video). The style preview shows them; in the Lyric Editor they
appear after **Re-render**.

---

## Publishing with RepostFlow

**Send to RepostFlow** (on a finished song, and in the Lyric Editor after a
re-render) copies the newest lyrics video, its thumbnail and a small details
file into `repostflow_outbox/`. Set `LYRIC_REPOSTFLOW_DIR` to use another
folder.

In RepostFlow, add that folder once under **Settings → Watched Folders**, and do
not use it as the source of an automation rule. Each video then appears in the
library; choose it under **Publish**. Nothing is uploaded until you publish.

---

## Tips

- For long songs (4+ minutes) rendering takes 2–5 minutes. This is normal — FFmpeg is encoding 1080p video.
- Editor audio/background copies and alignment JSONs are kept for 7 days for re-renders, then pruned on the next submission. Rendered files in `outputs/` are also pruned after 7 days.
- Use a **high-resolution background** (at least 1920×1080) for the sharpest results.
- The **outro audio** is great for fade-out tracks, copyright-free outros, or branding sounds.
- LRC timestamps from the web may need slight adjustment if the song has a long intro.

---

## License

MIT — do whatever you want with it. Attribution appreciated but not required.
