# HIVE-Social engine

Stream recording in, captioned 9:16 clips out, a review note in Obsidian, then Postiz. Nothing goes public until a person sets `status: approved` in the note.

## Daily use
1. Double-click `HIVE-Social.cmd` (leave it open). It watches `C:\hive-social\staging`, OBS recordings and review notes.
2. Drop a video into `C:\hive-social\staging\<channel>\` (`alian_myr5`, `hexgenie_dev`, `haunt_ar`, `pantheon`), or just stop an OBS recording.
3. Open `06 - Streaming & Content/SocialQueue/<date>.md` in the vault. Watch the clips, edit the copy, untick what you don't want.
4. Set `status: approved`. Ticked items are scheduled in Postiz. TikTok, X and Reddit copy is under "Post by hand".

Mark a moment live: Touch Portal HTTP action `http://127.0.0.1:8797/marker/clip_now` keeps the last 45 s, always. `marker/character:DJ_Scratch` and so on just tag it. Needs OBS > Tools > WebSocket Server Settings > Enable.

One file by hand: `C:\envs\hive-social\Scripts\python.exe mcp_server\server.py run "<video>" [channel]`

## Parts
| Package | Job |
|---|---|
| `hive_ingest` | staging + OBS watcher, markers, verified Google Drive archive (`gdrive-archive:hive-social/raw`) and staging clean-up after 3 days |
| `hive_cut` | faster-whisper, scene cuts, face/motion reframing, local LLM scoring (LM Studio), `.otio` |
| `hive_render` | `fast` = FFmpeg NVENC, `studio` = DaVinci Resolve Studio headless (Resolve must be closed) |
| `hive_distribute` | platform copy, review notes, Postiz over MCP |
| `hive_pulse` | metrics at 1h/24h/7d/30d, Monday report in `SocialQueue/pulse`, retunes `config/scoring_weights.yaml` |
| `mcp_server` | `ingest_vod generate_cuts render_clip queue_review schedule_post query_analytics pipeline_status` |

## Setup from scratch
`uv venv --python 3.12 C:/envs/hive-social`, then the install line in `pyproject.toml`; copy `.env.example` to `.env`; `docker compose up -d` in the `MOM-Postiz` WSL distro; `server.py migrate`.
Supabase: put its connection string in `HIVE_DB_URL` and run `migrate`. Same SQL.

## Tests
`pytest` = fast suite. `pytest -m live` = gates on this PC (GPU, Postiz read-only, LM Studio, Resolve, OBS). `tests/drive_mcp.py` = whole pipeline over MCP.

## Known limits
- No speaker names: diarisation needs a gated Hugging Face token.
- Postiz here has YouTube, Mastodon, Bluesky and Tumblr. X and TikTok stay manual under the studio's zero-paid policy.
- Views and likes come from YouTube and whatever Postiz reports. Retention (`avg_view_s`, `hold_3s_rate`) has columns but no source yet: YouTube only gives it through the separate Analytics API.
- The Studio lane pans once per shot; Resolve's API has no keyframes.
