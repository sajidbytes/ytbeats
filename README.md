<div class="image-container" align="center">
  <img width="256" height="256" alt="ytbeats" src="https://github.com/user-attachments/assets/742345e9-af49-4293-8504-aca7f9ad87dd" />
</div>

# YTBeats: Phone-Hosted Discord Audio Bot

A Discord audio bot that runs entirely on an Android phone inside [Termux](https://termux.dev) and is managed from a Linux laptop over USB. It plays audio from YouTube links or plain search text, with a per-server queue, and doubles as a short-answer AI chatbot that uses free API tiers.

Built as a low-cost, no-VPS hosting experiment: an old phone as the server.

## Features

- **Audio:** `/play`, `/skip`, `/queue`, `/nowplaying`, `/loop`, `/pause`, `/resume`, `/stop`
- Accepts YouTube URLs **or** plain search text
- Per-server queue with loop modes (off, song, queue) and skip-by-number
- `/nowplaying` embed with the video title, description, thumbnail, and a side bar colored from the thumbnail
- **AI chat:** mention the bot or reply to it and it answers in 1 to 2 short paragraphs, with code in code blocks
- Free AI providers with automatic failover (Groq, Gemini, Cerebras, OpenRouter, Mistral); current model IDs are discovered automatically
- `/model` and `/printmodel` to see and switch the AI models
- Runs on a phone: no cloud server, no monthly cost
- Managed over SSH tunneled through USB (no Wi-Fi address needed)

## How it works

```
Laptop                               Phone (Termux)
  ssh / scp --- adb forward 8022 --->  sshd
                   (USB cable)         bot.py (discord.py) <--> Discord
                                         |-- yt-dlp  -> YouTube (audio stream URL)
                                         |-- ffmpeg  -> decodes the stream
                                         |-- libopus + PyNaCl + davey -> Discord voice
                                         '-- chat.py -> free AI APIs, tried in order
```

| Component | Role |
|---|---|
| `bot.py` | Slash commands, queue, voice playback |
| `chat.py` | AI chat, provider failover, `/model` and `/printmodel` |
| `discord.py` | Discord API, slash commands, voice |
| `yt-dlp` | Resolves a URL or search to a direct audio stream |
| `ffmpeg` | Streams and decodes audio, and computes the embed color |
| `PyNaCl`, `libopus`, `davey` | Voice encryption and codec (`davey` is required by discord.py 2.7+) |
| `aiohttp` | HTTP client for the AI APIs (installed with discord.py) |
| `nodejs` | JavaScript runtime that yt-dlp needs for YouTube |
| `sshd`, `tmux` | Remote access, and persistent sessions for the long `davey` build |

## Requirements

- Android phone with USB debugging and [Termux from F-Droid](https://f-droid.org/packages/com.termux/) (not the Play Store build)
- Linux laptop with `adb`, `scrcpy`, `ssh`, `scp`
- A Discord bot token ([Developer Portal](https://discord.com/developers/applications))
- A **spare** Google account for YouTube cookies (never your main account)
- Optional, for AI chat: a free API key from at least one provider ([Groq](https://console.groq.com), [Google AI Studio](https://aistudio.google.com), [OpenRouter](https://openrouter.ai), Cerebras, or Mistral)

Tested with Python 3.13, discord.py 2.7.1 and yt-dlp 2026.8.19 on Termux.

## Quick start

**1. Create the Discord bot.** In the Developer Portal, create an application, open **Bot**, and reset the token (copy it). Then:

- Turn **Message Content Intent** on (the bot requests it, and won't connect without it)
- Turn **Public Bot** off, so only you can add it to servers
- Under **OAuth2 > URL Generator**, choose the scopes `bot` and `applications.commands`, and the permissions View Channels, Send Messages, Read Message History, Connect and Speak. Open the generated URL to add the bot to your server.

**2. Prepare the phone.** Enable USB debugging (and, on Xiaomi, *USB debugging (Security settings)* plus a reboot). Set Termux to **No restrictions** under battery settings and lock it in the recents screen.

**3. Start SSH in Termux** (type it in the phone, or mirror it with `scrcpy`):

```bash
pkg update -y && pkg install -y openssh
passwd
sshd
whoami
```

**4. Connect from the laptop:**

```bash
adb forward tcp:8022 tcp:8022
ssh -p 8022 <termux-user>@localhost
```

**5. Install dependencies** (in the SSH session):

```bash
pkg upgrade -y && pkg install -y python ffmpeg libsodium libopus libffi clang make binutils nodejs tmux
SODIUM_INSTALL=system pip install pynacl
pip install -U discord.py yt-dlp
```

**6. Build `davey`** (Rust; takes 10 to 20 minutes, so keep the phone plugged in):

```bash
pkg install -y rust
export ANDROID_API_LEVEL=$(getprop ro.build.version.sdk)
pip install maturin
pip install -U --no-build-isolation davey
python -c "import discord, nacl, yt_dlp, davey; print('ok')"
```

**7. Save the secrets and create the start script:**

```bash
mkdir -p ~/musicbot
read -rs -p "Discord bot token: " T; echo; echo "export DISCORD_TOKEN='$T'" > ~/musicbot/env.sh; chmod 600 ~/musicbot/env.sh; unset T
```

Optional, for AI chat. Add one line per provider you have a key for (supported variables: `GROQ_API_KEY`, `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`). Providers without a key are skipped, and without any key only the AI chat is unavailable:

```bash
read -rs -p "Groq key: " K; echo; echo "export GROQ_API_KEY='$K'" >> ~/musicbot/env.sh; unset K
read -rs -p "Gemini key: " K; echo; echo "export GEMINI_API_KEY='$K'" >> ~/musicbot/env.sh; unset K
```

Then the start script. It keeps the phone awake and restarts the bot 10 seconds after a crash:

```bash
cat > ~/musicbot/start.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
# exit if another copy of this script is already running
[ "$(pgrep -fc '[s]tart.sh')" -gt 1 ] && exit 0
termux-wake-lock
sshd 2>/dev/null
source ~/musicbot/env.sh
cd ~/musicbot
while true; do
  python bot.py
  echo "[start.sh] bot exited, restarting in 10s"
  sleep 10
done
EOF
chmod +x ~/musicbot/start.sh
```

**8. Add YouTube cookies** (from a throwaway account, exported in a private window that you then close):

```bash
scp -P 8022 cookies.txt <termux-user>@localhost:musicbot/
ssh -p 8022 <termux-user>@localhost "chmod 600 ~/musicbot/cookies.txt"
```

**9. Deploy and run** (from the laptop, in this repo's folder):

```bash
scp -P 8022 bot.py chat.py <termux-user>@localhost:musicbot/
ssh -p 8022 <termux-user>@localhost "setsid nohup ~/musicbot/start.sh >> ~/musicbot/bot.log 2>&1 < /dev/null &"
ssh -p 8022 <termux-user>@localhost "tail -5 ~/musicbot/bot.log"
```

The log should show `connected to Gateway`. Join a voice channel and run `/play <song or link>`. New slash commands can take a minute to appear; restart the Discord app if they don't.

## Commands

| Command | Description |
|---|---|
| `/play <query>` | Play a YouTube URL or search text; queues if something is playing |
| `/skip [number]` | Skip the current song, or remove song N from the queue |
| `/queue` | Show the next 10 queued songs |
| `/nowplaying` | Embed with the title, description, thumbnail and a thumbnail-colored bar |
| `/loop <off\|song\|queue>` | Repeat the current song, or cycle the whole queue |
| `/pause`, `/resume` | Pause or resume playback |
| `/stop` | Clear the queue and leave the channel |
| `/model [provider] [model]` | List the AI models you can switch to. With both options, switch that provider's model (needs Manage Server); `auto` resets it |
| `/printmodel` | Show which AI model each provider is using, and which one answered last |

`/skip`, `/loop`, `/pause`, `/resume` and `/stop` only work for people in the bot's voice channel.

## AI chat

The bot answers only when it is **mentioned** or when someone **replies to one of its messages**. Answers are short (1 to 2 paragraphs, under Discord's message limit), code goes in code blocks, and each channel keeps a short memory so follow-up replies make sense.

- Providers are tried in the order Groq, Gemini, Cerebras, OpenRouter, Mistral. If one fails or hits its free-tier limit, the bot moves to the next and skips the failed one for a short rest period.
- Model IDs go stale quickly, so the bot reads each provider's current model list and picks a sensible chat model. Use `/model` to see the options or pin one, and `/printmodel` to see what is active. Pinned choices reset when the bot restarts.
- Limits: 8 seconds between requests per user, 20 AI requests per minute across all users, and 1500 characters per message sent to the AI.
- Free tiers have no guaranteed quota. If every provider is exhausted, the bot says it is out of free AI quota and the music commands keep working.

## Operation

| Task | Command (over SSH) |
|---|---|
| Logs | `tail -30 ~/musicbot/bot.log` |
| Restart (loads new `bot.py` or `chat.py`) | `pkill -f '[b]ot.py'`; `start.sh` brings it back after about 10 seconds |
| Stop completely | `pkill -f '[s]tart.sh'` first, then `pkill -f '[b]ot.py'` |
| Start | `setsid nohup ~/musicbot/start.sh >> ~/musicbot/bot.log 2>&1 < /dev/null &` |
| Fix broken playback | `pip install -U yt-dlp`, then restart |
| Expired cookies | Re-export `cookies.txt` and `scp` it over (no restart needed) |
| After a phone reboot | Open Termux, run `sshd`, then start the bot (or use Termux:Boot below) |

Use `>>`, not `>`, when redirecting the log. Truncating a log the running bot still has open leaves a huge sparse file.

### Optional: start on boot

Install **Termux:Boot** from F-Droid (same source as Termux) and open it once. Then:

```bash
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/start-bot <<'EOF'
#!/data/data/com.termux/files/usr/bin/bash
termux-wake-lock
sshd
nohup ~/musicbot/start.sh >> ~/musicbot/bot.log 2>&1 &
EOF
chmod +x ~/.termux/boot/start-bot
```

On Xiaomi/HyperOS, also enable **Autostart** for Termux and Termux:Boot in the Security app.

## Common problems

| Symptom | Fix |
|---|---|
| scrcpy ignores clicks | Enable *USB debugging (Security settings)* on Xiaomi and reboot |
| `Connection refused` on 8022 | Rerun `adb forward tcp:8022 tcp:8022` |
| `Connection closed by 127.0.0.1` | `sshd` is down; run `sshd` in Termux |
| `davey library needed in order to use voice` | Build `davey` (step 6) |
| Bot won't connect, mentions privileged intents | Turn on **Message Content Intent** in the Developer Portal |
| `Sign in to confirm you're not a bot` | Add cookies (step 8) and make sure Node is installed |
| `HTTP Error 429` | YouTube is rate-limiting your IP; stop retrying and wait |
| `/play` says "application did not respond" | The bot isn't running; check the log |
| "Only YouTube links or search text" | `/play` rejects any link that isn't YouTube |
| "I'm out of free AI quota" | Check the `[chat]` lines in the log: `HTTP 401` is a bad key, `404` a bad model (use `/model`), `429` a rate limit |
| Commands don't show up | Wait a minute, fully restart Discord, and check the bot was invited with the `applications.commands` scope |
| `bot.log` is huge but `du` is small | The log was truncated under a running bot; stop it, delete the log, and restart with `>>` |

## Limitations

- Availability depends on the phone: keep it plugged in, on Wi-Fi, with Termux unrestricted. With Wi-Fi off the bot is offline and reconnects when it returns.
- The queue is in memory and is lost on restart. Stream URLs expire after a few hours, so very long queues can fail late.
- Playlists are not supported (one song per command), and the bot does not auto-leave when idle.
- Videos over 3 hours and live streams are rejected. The queue is capped at 50 songs per server and 10 per user.
- Free AI tiers can run out, and model names and limits change; `/model` helps when a pick goes stale.
- YouTube changes often; keep `yt-dlp` up to date.

## Security

**Accounts and secrets**
- Use a spare Google account for cookies; automated use can get an account flagged.
- Keep `env.sh` and `cookies.txt` at `chmod 600`, never commit them, and reset any token or API key that leaks.
- Check `bot.log` before sharing it. AI error lines can include part of a provider's reply.

**What the bot enforces**
- `/play` accepts only YouTube links or plain text (always searched on YouTube), so it can't be pointed at other sites or your home network.
- Playback controls need you to be in the bot's voice channel; queue size, lookups and AI requests are rate-limited.
- The bot never pings anyone, and titles and descriptions are escaped so they can't render as links.
- `/model` changes need the Manage Server permission.

**Lock down SSH (recommended).** Do this in order, and don't change the phone's config until key login works:

```bash
# 1. On the laptop: install your key and confirm it works
ssh-copy-id -p 8022 <termux-user>@localhost
ssh -p 8022 -o PasswordAuthentication=no <termux-user>@localhost "echo key login works"

# 2. On the phone (SSH session): key-only login, listening on loopback only
cp $PREFIX/etc/ssh/sshd_config $PREFIX/etc/ssh/sshd_config.bak
sed -i '/^#\?PasswordAuthentication/d; /^ListenAddress/d; /^MaxAuthTries/d' $PREFIX/etc/ssh/sshd_config
printf 'PasswordAuthentication no\nListenAddress 127.0.0.1\nListenAddress ::1\nMaxAuthTries 3\n' >> $PREFIX/etc/ssh/sshd_config
sshd -t && echo "config ok"
setsid bash -c 'sleep 2; pkill -x sshd; sleep 1; sshd' > /dev/null 2>&1 &
```

Reconnect after a few seconds; `adb forward` keeps working because it connects from inside the phone. If you get locked out, restore `sshd_config.bak` from Termux on the phone and run `sshd` again.

## Disclaimer

Streaming YouTube audio through a bot violates YouTube's Terms of Service. This project is intended for personal, educational use on a small private server. You are responsible for how you use it.

Messages that mention the bot or reply to it are sent to third-party AI providers, so tell your server members and don't use it for private conversations. Check each provider's free-tier data terms.
