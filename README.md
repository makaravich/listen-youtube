# Listen YouTube (@listen_yt_bot)

Personal Telegram bot: send a YouTube link → get the audio track (m4a/AAC) back.

- Python 3.12, aiogram 3, yt-dlp (+ deno as JS runtime), ffmpeg, long polling.
- Access limited by `ALLOWED_IDS` in `.env`; strangers get their id on /start and nothing else.
- Videos with several audio tracks (dubs): the bot asks which one, original first, then RU/EN/BE/UK/PL,
  the rest behind "Другие языки". One track: no question.
- Format choice avoids re-encoding: m4a 140 (~128 kbps) as is when it fits 48 MB (Bot API limit is 50 MB),
  else m4a 139 (~48 kbps HE-AAC, up to ~2 h 15 min in one file), longer ones are cut into parts
  from 139 without re-encoding.
- Only when the video has no 139: re-encode to AAC at a bitrate that fits (128 → down to 48 kbps,
  mono 24 kHz below 64), one ffmpeg per CPU on slices glued without re-encoding (~4× faster);
  if even 48 kbps is too big, split into parts.
- One job at a time, next links wait in a queue.

## Run locally
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    cp .env.example .env   # BOT_TOKEN, ALLOWED_IDS
    .venv/bin/python -m listen_youtube

## Production
Server `ssh oracle-arm` (ubuntu-arm-01), `/opt/listen-youtube`, systemd unit `listen-youtube`.

    deploy/deploy.sh             # code
    deploy/deploy.sh --env       # + .env.prod as .env
    deploy/deploy.sh --cookies   # + var/cookies.txt
    deploy/deploy.sh --install   # first-time setup (apt, deno, venv, units)
    ssh oracle-arm journalctl -fu listen-youtube

Cookies are checked daily at 10:00 Europe/Warsaw (a 19 s test video, nothing downloaded); on failure the bot
messages everyone in `ALLOWED_IDS`. Manual check: `/check` in the chat.

Timer `listen-youtube-update.timer` updates yt-dlp daily at ~04:30 and restarts the bot.

## If YouTube starts asking "Sign in to confirm you're not a bot"
Datacenter IPs get flagged from time to time. Fix:
1. In a private browser window log in to a **secondary** Google account, open youtube.com.
2. Export cookies in Netscape format (extension "Get cookies.txt LOCALLY") to `var/cookies.txt`, close the window
   without logging out on youtube.com (otherwise cookies get rotated).
3. `deploy/deploy.sh --cookies` — the bot picks it up via `YTDLP_COOKIES=var/cookies.txt`.
Alternative: `YTDLP_PROXY=socks5://...` through a residential IP.
