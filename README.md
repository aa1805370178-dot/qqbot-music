# qqbot-music

**English** | [简体中文](README.zh-CN.md)

A **local, zero-shot AI singing cover workbench**—give it a 10–25 second voice sample, upload any song (or let it auto-fetch tracks by title), and generate chorus previews or full-song covers in that voice. Runs completely offline on consumer hardware, including **4 GB VRAM** laptop GPUs (`GTX 1650 Ti`).

- **Zero-Shot Voice Cloning**: No training or fine-tuning required. Swap the reference clip to swap the singer.
- **Preview Before Singing (`Qwen3-TTS`)**: Type any sentence to hear your cloned speaking voice first before spending GPU time on a full song.
- **Browser Workbench**: Manage voice references, upload local songs for full covers, auto-learn songs, adjust chorus boundaries, preview, and download WAVs from a password-protected local web UI (`http://127.0.0.1:8767`).
- **4 GB VRAM Friendly**: Sequential VRAM swapping across separation, voice conversion, and TTS; automatic fp16 safeguards for GTX 16-series; full RTX 50-series (`CUDA 12.8`) support.
- **Optional Chat-Bot / HTTP API Integration**: Backed by a local HTTP service (`http://127.0.0.1:8766`) with ready-made plugins for **MaiBot**, **AstrBot**, and **DeepSeek Harness (DSH)**—or call the REST endpoints from any bot or app. Works completely standalone without any bot.

> This is a practical personal pipeline packaged into a self-contained tool. All underlying separation, conversion, and TTS models belong to their respective open-source projects (see [Credits & Licenses](#credits--licenses)). This repo focuses on wiring them together cleanly and adding the DSP/audio fixes needed to make real covers listenable.

---

## Audio Pipeline & Engineering Fixes

```text
Song request ──► Local audio upload / in library?
                   │
                   ├─ No  ──► Auto-learn: QQ Music original lookup → Bilibili audio match → download
                   │          → Full-song 3-stem separation (lead vocal / instrumental, drop backing)
                   │          → NetEase lyrics chorus detection
                   ▼
             Slice chorus (or full track) → Phrase pitch handling → Voice conversion
             → Dual de-esser / noise gate → Accompaniment-matched vocal loudness mix → WAV
```

Key processing steps (detailed engineering notes in [docs/原理与踩坑.md](docs/原理与踩坑.md)):

| Step | Problem Solved |
| --- | --- |
| **Keep instrumental pitch untouched; shift vocals only by whole octaves per phrase** | Pitch-shifting instrumentals causes severe artifacts; converting low male vocals directly into a female timbre sounds strained and nasal. |
| **Octave-jump correction** | Pitch trackers occasionally misread single frames by ±1 octave, producing harsh vocal screeches after conversion. |
| **Dual-stage de-esser (reference + converted vocal)** | Sharp sibilance in the reference recording gets amplified by voice conversion into constant hissing. |
| **Noise gate** | Residual accompaniment leaking into the vocal stem gets converted into metallic artifacts. |
| **Match vocal loudness to instrumental** | Stem separators occasionally carve away parts of the lead vocal; normalizing against the original vocal stem makes the mix too quiet. |
| **Full-song separation before slicing chorus** | Separating only a short clip degrades boundary quality. |

---

## Quick Start

### Option A: Windows One-Click Installer (NVIDIA GPU, Recommended)

No pre-installed Python or command-line setup required:

1. Click **Code → Download ZIP** and extract to an **ASCII-only path with no spaces** (e.g., `D:\qqbot-music`).
2. Double-click **`安装.bat`**. Press Enter to install in place (or enter `2` to pick another drive/folder). It downloads ~9 GB (~15 GB disk space needed; resumable if interrupted).
3. Once finished, the web workbench opens automatically (default password: **`123456`**). Follow the UI steps to change the password, upload a 10–25s voice clip, test speech cloning, and run your first cover.

Re-open anytime via **`启动管理页.bat`** (or the desktop shortcut).

> **Upgrading**: Close the workbench, download the latest ZIP, overwrite the existing folder, and re-run `安装.bat`. Already-installed components are skipped; your config, song library, voice clips, and password are not overwritten.
>
> **Isolation**: Installs a standalone Python 3.10 environment in `env\` and third-party repos/models in `third_party\`. Never modifies system Python, conda, registry, or `PATH`—delete the folder to uninstall.
>
> **Note**: Windows SmartScreen may prompt "Windows protected your PC" on `.bat` files—click *More info → Run anyway*. AMD/Intel GPUs and macOS GPU acceleration are not currently supported.

### Option B: Manual Install (Linux / Custom Environment)

Requires **Python 3.10** and **CUDA-enabled PyTorch** (CPU-only works but is very slow).

```bash
git clone https://github.com/aa1805370178-dot/qqbot-music && cd qqbot-music

# 1. Voice conversion backend: Seed-VC (set up its environment and reuse it below)
git clone https://github.com/Plachtaa/seed-vc third_party/seed-vc

# 2. Stem separator (and optional YingMusic-SVC conversion backend)
git clone https://github.com/GiantAILab/YingMusic-SVC third_party/YingMusic-SVC
#    Download bs_roformer.ckpt into third_party/YingMusic-SVC/ckpt/
#    (Optional: also download YingMusic-SVC-full.pt for the yingmusic backend)

# 3. Install qqbot-music dependencies (see requirements.txt comments for optional Qwen3-TTS deps)
pip install -r requirements.txt

# 4. Configure your voice reference
cp config.example.toml config.toml
#    Place your 10–25s voice clip at voice/reference.wav

# 5. Try the CLI or open the web workbench
python -m qqbot_music cover path/to/song.mp3 out.wav   # Direct full-song cover (works with any local song!)
python -m qqbot_music admin --open                     # Launch browser workbench (http://127.0.0.1:8767)

# Optional: auto-learn from QQ Music + Bilibili (requires Bilibili SESSDATA cookie in config/UI)
python -m qqbot_music learn 晴天 周杰伦                 # Prints song <id>
python -m qqbot_music sing <id> out.wav                # Sing chorus
```

On first run, Whisper, BigVGAN, RMVPE, and CAMPPlus (~2 GB total) are downloaded from Hugging Face (or run `python install/setup_models.py` to pull verified files from ModelScope). After downloading, set `HF_HUB_OFFLINE=1` to skip online version checks on startup.

---

## Web Workbench & HTTP API

### Browser Workbench (`http://127.0.0.1:8767`)

- **Speech Clone Preview**: Type text to preview your voice reference with `Qwen3-TTS` (supplying the transcript of a ≤20s reference enables full ICL cloning; omitting it uses x-vector timbre mode).
- **Direct Full-Song Cover**: Upload any local audio file, convert the full track, and play/download in-browser.
- **Local Library & Auto-Learn**: Import local audio files or search Chinese/Japanese tracks via QQ Music + Bilibili, inspect/adjust chorus timestamps while listening, preview chorus covers, or trigger full-song covers reusing separated stems.
- **Settings**: Manage voice reference, transcript, optional Bilibili `SESSDATA` cookie, and password (salted hash stored locally in `admin_store.json`, never committed).

The web UI holds zero VRAM—all inference runs in the background service (`http://127.0.0.1:8766`), which starts on demand and auto-exits after 10 minutes idle.

### Optional Bot Plugins & REST API

- **MaiBot**: [qqbot-music-maibot](https://github.com/aa1805370178-dot/qqbot-music-maibot)
- **AstrBot**: [astrbot_plugin_zeroshot_sing](https://github.com/aa1805370178-dot/astrbot_plugin_zeroshot_sing)
- **DeepSeek Harness (DSH)**: `dsh plugin --profile web add dsh-zeroshot-sing` ([dsh-zeroshot-sing](https://github.com/aa1805370178-dot/dsh-zeroshot-sing))
- **Any Custom Bot / App**: Run `python -m qqbot_music serve` and call the local HTTP API (`GET /ping`, `GET /find`, `GET /random`, `POST /learn`, `POST /sing`, `POST /add`, `POST /cover`, `POST /tts`, `GET /learning`). See [adapters/README.md](adapters/README.md) for schemas.

---

## Configuration Highlights

All options live in `config.toml` (fully documented in [config.example.toml](config.example.toml)):

| Key | Description |
| --- | --- |
| `[voice] reference` | Path to your 10–25s voice reference clip |
| `[convert] backend` | `seedvc` (default, faster) or `yingmusic` (closer timbre, ~4× slower) |
| `[convert] steps` | `15` for `seedvc`; `100` recommended for `yingmusic` (`30` also works) |
| `[pitch] move_semitones` | Shift a phrase by an octave when its pitch diverges by more than N semitones from the reference (default `9`) |
| `[download] bilibili_sessdata` | Optional personal Bilibili cookie for auto-learning songs (not needed for local audio `cover` / `add`) |
| `[service] free_ports` | Optional local ports to stop before inference to reclaim GPU VRAM |

---

## Speed & VRAM Benchmarks

Measured on real hardware:

| Stage | RTX 4090 | GTX 1650 Ti (4 GB Laptop) |
| --- | --- | --- |
| **3-Stem Separation (BS-Roformer)** | 25s clip in 3s · 3.8 GB VRAM | ~2× realtime (4 min song ≈ 8 min) · 2.2 GB VRAM |
| **Voice Conversion — Seed-VC (15 steps)** | 0.05× realtime · 2.7 GB VRAM | ~2.1–2.7× realtime (25s chorus ≈ 1 min; 5 min song ≈ 13 min) · 2.7 GB VRAM |
| **Voice Conversion — YingMusic (100 steps)** | 0.22× realtime · 2.7 GB VRAM | ~9–10× realtime (est.) |
| **Speech Preview — Qwen3-TTS 0.6B** | — | ~1.1× realtime (~30s cold load + first line) · 2.9 GB VRAM |

- **GTX 16-series note**: Lacking Tensor Cores, fp16 makes separation ~3.7× *slower*. `[separate] half = "auto"` disables fp16 automatically on GTX 16-series cards.
- **Seed-VC vs. YingMusic**: Controlled listening tests showed YingMusic's timbre advantage emerges around 100 steps (~4× slower than Seed-VC 15 steps). Both backends use YingMusic-SVC's `BS-Roformer` separator, which noticeably outperforms UVR models on vocal cleanliness.

---

## Release Highlights

- **v0.2.3**: Fixed `.bat` garbled encoding / command errors on Windows caused by Chinese comments + LF line endings in GitHub ZIP downloads (now English-only + enforced CRLF).
- **v0.2.2**: Added **RTX 50-series** support (`PyTorch 2.7.1 + CUDA 12.8`, requires driver ≥570), post-install live GPU self-test, cuDNN NaN fallback for Whisper fp16, and complete offline checkpoint downloads for YingMusic.
- **v0.2.1**: More accurate Bilibili version matching (`all/v2` default ranking, audio duration match preferred over MV, anti-rate-limit retry, 30-min WBI key caching) and hidden console window when launching the service from the UI.
- **v0.2.0**: Browser cover workbench, Windows one-click installer, `Qwen3-TTS` speech preview, full-song covers, and 4 GB VRAM memory optimization for full tracks.

---

## Project Structure

```text
qqbot_music/
  config.py      Configuration loader
  library.py     Song library: original lookup, download, chorus detection
  separate.py    3-stem separation (BS-Roformer: lead vocal + instrumental)
  pitch.py       Pitch processing (octave-jump fix, phrase octave shift — pure NumPy)
  convert.py     Voice conversion (shared inference loop for Seed-VC & YingMusic-SVC)
  post.py        De-esser, noise gate, effects, loudness-matched mixing
  sing.py        End-to-end cover generation with caching
  tts.py         Zero-shot speech preview (Qwen3-TTS)
  service.py     Local HTTP API service
  admin.py       Browser workbench backend & UI (admin.html)
  __main__.py    CLI entrypoint
adapters/README.md       HTTP API & bot integration guide (ZH)
docs/原理与踩坑.md        DSP rationale & troubleshooting notes (ZH)
```

---

## Credits & Licenses

This repository contains **no model weights**; all weights are downloaded from their upstream sources during installation:

- **[Seed-VC](https://github.com/Plachtaa/seed-vc)** (GPL-3.0 code & weights) — Zero-shot singing voice conversion
- **[YingMusic-SVC](https://github.com/GiantAILab/YingMusic-SVC)** (MIT code, **CC-BY-NC-4.0 weights**) — BS-Roformer 3-stem separator & optional SVC backend
- **[BigVGAN](https://huggingface.co/nvidia/bigvgan_v2_44khz_128band_512x)** (MIT), RMVPE, Whisper, CAMPPlus — Used via the two backends above
- **[Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)** (Apache-2.0) & [faster-qwen3-tts](https://pypi.org/project/faster-qwen3-tts/) — Zero-shot speech preview

**License**:
- This repository's code is licensed under **[GPL-3.0](LICENSE)** (matching Seed-VC).
- **Non-Commercial Model Restriction**: `bs_roformer.ckpt` and the YingMusic-SVC conversion weights are licensed under **CC-BY-NC-4.0 (Non-Commercial)**. Outputs and deployments using these weights are strictly for **personal, non-commercial use only**.
- Please obtain consent before cloning another person's voice, and respect copyright and platform rules for all cover audio.

## Community

QQ Group: **`426652308`** (questions, bug reports, feature ideas, or try singing requests with the group bot).
