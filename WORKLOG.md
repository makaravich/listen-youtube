# WORKLOG

## 2026-11-08
- Done:
  - Bot written (aiogram 3 + yt-dlp + ffmpeg, long polling) and deployed to oracle-arm `/opt/listen-youtube`,
    systemd `listen-youtube`; daily yt-dlp update timer `listen-youtube-update.timer` (~04:30).
  - deno installed to /usr/local/bin (yt-dlp JS runtime). Without it YouTube refused right away.
  - Fixed: handler crashed on "message is not modified" (status edit to the same text) -> bot hung on "Скачиваю…".
  - Oracle IP got flagged after a few requests ("not a bot" on 2 of 3 videos even with deno) ->
    cookies of a secondary Google account in `var/cookies.txt` (`deploy/deploy.sh --cookies`).
    Cookies replaced once more the same day (`cookies2.txt` -> `cookies.txt`, previous kept as `var/cookies.prev.txt`).
  - Progress in the status message: metadata stage, download bar with MB/speed/ETA, encode bar, part N/M; refresh every 2 s.
  - Daily cookie check at 10:00 Europe/Warsaw (test video, no download), notifies ALLOWED_IDS on failure;
    `/check` command; `/check` + `/start` registered in the bot menu at startup.
  - Verified in Telegram by the user: short video, 28-min video (13 s, no re-encode), 66-min video (re-encoded to 96 kbps, progress shown).
  - Repo github.com/makaravich/listen-youtube; `main` fast-forwarded to `vibecoding` (49c1052). gh logged in as makaravich.
- In progress: —
- Next step: nothing required. Untested yet: very long video (> ~2 h, split into parts), Shorts, music.youtube links.
- Blockers: cookies expire (weeks to months) -> the daily check warns; re-export in incognito, drop the file into
  the project, `deploy/deploy.sh --cookies`.

## 2026-11-18
- Done: разбор сбоя 17.11 — Telegram Bot API лежал ~20:19–21:25 UTC, sendAudio упал с Gateway Timeout. Добавлены повторы отправки (30/60/120/300 с) на 5xx/таймауты/flood control; ошибки теперь отдельным сообщением-ответом (с уведомлением), а не правкой статуса.
- In progress: —
- Next step: — (проверено на реальной ссылке 18.11, аудио пришло)
- Blockers: —

## 2026-12-17
- Done:
  - Audio track choice: if a video has several audio languages (dubs), the bot shows inline buttons
    (original ⭐ first, then RU/EN/BE/UK/PL, the rest behind "Другие языки (N)…"). The queue is free while waiting;
    choices live in memory 24 h, probe info reused for 3 h (stream URLs expire), then re-probed.
  - Speed: format choice now avoids re-encoding — 140 as is if it fits, else 139 (~48 kbps HE-AAC, fits ~2 h 15 min),
    longer → 139 cut into parts with `-c copy`. Re-encoding only when 139 is missing: one ffmpeg per CPU on slices
    + concat copy (~4× faster locally), mono 24 kHz below 64 kbps, `nice -n 10`.
  - Gotcha: re-processing an already *processed* extract_info result in a new YoutubeDL → 403 on stream URLs.
    probe() keeps the raw (`process=False`) result in info["_raw"] and downloads from it.
  - Tested locally: RU track of a 24-dub video, 139 split by copy, parallel encode (duration preserved).
- In progress: deploy to oracle-arm (`deploy/deploy.sh`) was blocked by the permission check — needs the user's OK.
- Next step: deploy, then test in Telegram: the EN/RU video from 16.12, a 2–3 h lecture (should be ~download time only).
- Blockers: —
