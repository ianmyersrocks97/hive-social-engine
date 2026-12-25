# HIVE-Social engine

Stream recording in, captioned 9:16 clips out, a review note in Obsidian, then Postiz. Nothing goes public until a person sets `status: approved` in the note.

## Daily use
1. Double-click `HIVE-Social.cmd` (leave it open). It watches `C:\hive-social\staging`, OBS recordings and review notes.
2. Drop a video into `C:\hive-social\staging\<channel>\` (`alian_myr5`, `hexgenie_dev`, `haunt_ar`, `pantheon`), or just stop an OBS recording.
3. Open `06 - Streaming & Content/SocialQueue/<date>.md` in the vault. Watch the clips, edit the copy, untick what you don't want.
   To move the start or end of a clip, press **Trim this clip** under it. The clip is made again, the note's picture and version are updated and its ticks are cleared: watch it and tick it again.
4. Set `status: approved`. Ticked items are scheduled in Postiz. TikTok, X and Reddit copy is under "Post by hand".

Mark a moment live: Touch Portal HTTP action `http://127.0.0.1:8797/marker/clip_now` keeps the last 45 s, always. `marker/character:DJ_Scratch` and so on just tag it. Needs OBS > Tools > WebSocket Server Settings > Enable.

## Looks
Each channel has a default look (`style:` in `config/channels.yaml`). To pick another for one moment, press a Touch Portal button that calls `marker/style:horror_teaser`. If a look fails, the clip is still rendered plain and `pipeline_status` says why.

| Look | Default for | What happens |
|---|---|---|
| `retro_broadcast` | `alian_myr5` | auto-editor, 90s captions (pycaps), VHS pass (ntsc-rs) |
| `devlog_motion` | `hexgenie_dev`, `pantheon` | auto-editor, title card + callouts + zooms (HyperFrames), terminal captions |
| `horror_teaser` | `haunt_ar` | voices isolated and the rest ducked (Demucs), eerie b-roll with GLSL glitches (Editly), horror captions |
| `explainer_diag` | marker only | auto-editor, step diagram that lights up as it is said (Manim), terminal captions |
| `fast` / `studio` | marker only | plain FFmpeg / DaVinci Resolve |

Settings: `config/styles.yaml`. Caption CSS and templates: `packages/hive_render/assets/`. Callouts and diagram steps come from the local model and only appear on words that were really said.
B-roll comes from `C:\hive-social\broll\<channel>\*.mp4`: drop in your own, or `server.py broll haunt_ar` makes one per prompt with the local LTX (about 40 GB of free memory, so close big apps first).
Every look also gets memes, emoji bursts and full-screen words (`memes:` in `config/styles.yaml` sets how many, or delete the line to turn them off). The local model finds the joke lines, picks the meme whose usual meaning fits, and it lands on the spoken word. Why each one was picked: `C:\hive-social\plans\<clip>.<look>.json`. To add a meme, put the image in `D:\MOM Rig\image-bank\<emotion>\` and add a row to `manifest.tsv`; it is learned on the next render. If LM Studio is off, the look renders without memes.

## Trimming a clip
`HIVE-Social.cmd` must be open, or `HIVE-Social Edit.cmd` for the trim page alone (it watches, uploads and posts nothing). The link opens `http://127.0.0.1:8797/edit/<clip id>` on this PC. Drag the two ends, tap a word, or use the arrow keys; ends snap to words. A clip can grow past its old ends, 3 to 180 s, inside the recording. Save makes it again. An approved, scheduled or posted clip is locked and the page says why.
Only the changed parts are drawn again (about 3 s each, joined without re-encoding). Finished parts are kept in `C:\hive-social\cache`, at most 4 GB, oldest removed first (`HIVE_CACHE_GB` changes the limit). Deleting that folder is safe: the next render is a full one. Jokes, callouts and b-roll are picked once per clip and look and kept in `C:\hive-social\plans`; delete a clip's file there to have new ones picked.
From a phone: not switched on. The page only answers this PC and has no login, so do not bind it to the network or forward the port. The safe way is an SSH tunnel from the phone (`ssh -L 8797:127.0.0.1:8797 <this PC>`, key login only, over a private network such as Tailscale), then open the same 127.0.0.1 address on the phone.

Many memes are film stills or real people: a platform can still claim or limit a monetised post.

One file by hand: `C:\envs\hive-social\Scripts\python.exe mcp_server\server.py run "<video>" [channel]`

## Parts
| Package | Job |
|---|---|
| `hive_ingest` | staging + OBS watcher, markers, verified Google Drive archive (`gdrive-archive:hive-social/raw`) and staging clean-up after 3 days |
| `hive_cut` | faster-whisper, scene cuts, face/motion reframing, local LLM scoring (LM Studio), `.otio` |
| `hive_render` | `fast` = FFmpeg NVENC, `studio` = DaVinci Resolve Studio headless (Resolve must be closed) |
| `hive_edit` | the trim page |
| `hive_distribute` | platform copy, review notes, Postiz over MCP |
| `hive_pulse` | metrics at 1h/24h/7d/30d, Monday report in `SocialQueue/pulse`, retunes `config/scoring_weights.yaml` |
| `mcp_server` | `ingest_vod generate_cuts render_clip queue_review schedule_post query_analytics pipeline_status` |

## Setup from scratch
`uv venv --python 3.12 C:/envs/hive-social`, then the install line in `pyproject.toml`; copy `.env.example` to `.env`; `docker compose up -d` in the `MOM-Postiz` WSL distro; `server.py migrate`.
Looks: `uv pip install playwright auto-editor==31.13.0 demucs==4.1.0 manim==0.22.1 "pycaps @ git+https://github.com/francozanardi/pycaps@e2d36edfa08e3307d65b15bb20f17399dc2c9b40"` (never plain `pycaps`: on PyPI that is another project), `playwright install chromium`, copy `tools/node/` to `C:/hive-social/tools/node` and run `npm ci` there, unzip ntsc-rs v0.9.7 standalone to `C:/hive-social/tools/ntsc-rs`.
Supabase: put its connection string in `HIVE_DB_URL` and run `migrate`. Same SQL.

## Tests
`pytest` = fast suite. `pytest -m live` = gates on this PC (GPU, Postiz read-only, LM Studio, Resolve, OBS). `tests/drive_mcp.py` = whole pipeline over MCP.

## Known limits
- No speaker names: diarisation needs a gated Hugging Face token.
- Postiz here has YouTube, Mastodon, Bluesky and Tumblr. X and TikTok stay manual under the studio's zero-paid policy.
- Views and likes come from YouTube and whatever Postiz reports. Retention (`avg_view_s`, `hold_3s_rate`) has columns but no source yet: YouTube only gives it through the separate Analytics API.
- MatAnyone2 is left out: its licence forbids commercial use. Captions and effects therefore sit in front of the subject, not behind.
- The ntsc-rs OpenFX plugin crashes DaVinci Resolve 21 at start on this PC (tested twice, v0.9.7), so it is not installed. The VHS look uses the ntsc-rs command line instead.
- `devlog_motion` has no animated code diffs: a recording carries no diff to draw.
- The Studio lane pans once per shot; Resolve's API has no keyframes.
