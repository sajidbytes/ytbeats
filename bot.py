import asyncio
import os
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import discord
import yt_dlp
from discord import app_commands

import chat

TOKEN = os.environ["DISCORD_TOKEN"]

# Termux can't auto-find libopus, so load it by path.
if not discord.opus.is_loaded():
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    for name in (os.path.join(prefix, "lib", "libopus.so"), "libopus.so", "opus"):
        try:
            discord.opus.load_opus(name)
            break
        except OSError:
            continue

YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "cookiefile": os.path.expanduser("~/musicbot/cookies.txt"),
    "quiet": True,
    "default_search": "ytsearch",
    "js_runtimes": {"node": {}},  # yt-dlp needs a JS runtime for YouTube
}
FFMPEG_OPTS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

MAX_QUEUE = 50          # songs per server
MAX_PER_USER = 10       # queued songs per user
MAX_SECONDS = 3 * 3600  # longer videos and live streams are rejected
YT_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
NOT_WITH_BOT = "Join the bot's voice channel first."
esc = discord.utils.escape_markdown      # stops titles from rendering as links/formatting
extract_slots = asyncio.Semaphore(2)     # at most 2 yt-dlp lookups at once


class UserError(Exception):
    """Message is safe to show in the channel."""


@dataclass
class Track:
    title: str
    stream: str
    page: str | None
    thumb: str | None
    desc: str | None
    color: discord.Color | None = None  # filled lazily by /nowplaying
    requester: int = 0


@dataclass
class GuildState:
    queue: list[Track] = field(default_factory=list)
    current: Track | None = None
    loop: str = "off"  # off | song | queue
    skipping: bool = False
    started: float = 0.0


states: dict[int, GuildState] = {}


def get_state(guild_id: int) -> GuildState:
    return states.setdefault(guild_id, GuildState())


class MusicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # enable in the Developer Portal too
        # Never ping anyone, whatever a title or message contains.
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()

    async def on_message(self, message: discord.Message):
        await chat.maybe_reply(self, message)


client = MusicBot()
tree = client.tree
chat.register(tree)


def clean_query(q: str) -> str | None:
    """Return a safe yt-dlp input, or None for a link that isn't YouTube."""
    q = q.strip()[:200]
    if not q:
        return None
    if q.lower().startswith(("www.", "youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be")):
        q = "https://" + q
    if "://" not in q:
        return f"ytsearch1:{q}"  # plain text is always a YouTube search
    try:
        u = urlparse(q)
    except ValueError:
        return None
    host = (u.hostname or "").removeprefix("www.")
    return q if u.scheme in ("http", "https") and host in YT_HOSTS else None


def in_my_channel(inter: discord.Interaction) -> bool:
    """True if the user is in the same voice channel as the bot."""
    vc = inter.guild.voice_client
    user_voice = inter.user.voice
    return bool(vc and user_voice and user_voice.channel and user_voice.channel.id == vc.channel.id)


def extract(query: str) -> Track:
    """Blocking: resolve a YouTube URL or search into a Track."""
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info:
            if not info["entries"]:
                raise UserError("No results found.")
            info = info["entries"][0]
    if info.get("is_live") or (info.get("duration") or 0) > MAX_SECONDS:
        raise UserError("Live streams and videos over 3 hours aren't allowed.")
    return Track(
        info["title"],
        info["url"],
        info.get("webpage_url"),
        info.get("thumbnail"),
        info.get("description"),
    )


async def thumb_color(url: str | None) -> discord.Color:
    """Average thumbnail color: ffmpeg scales the image down to one pixel."""
    default = discord.Color.blurple()
    if not url:
        return default
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "quiet", "-i", url, "-vf", "scale=1:1",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
        return discord.Color.from_rgb(*out[:3]) if len(out) >= 3 else default
    except Exception:
        return default


def play_next(guild: discord.Guild, vc: discord.VoiceClient):
    s = get_state(guild.id)

    # A track that ended within 3s without being skipped means the stream
    # failed. Turn looping off so a dead URL isn't replayed forever.
    if s.loop != "off" and not s.skipping and time.monotonic() - s.started < 3:
        s.loop = "off"

    repeat = s.loop == "song" and s.current and not s.skipping
    s.skipping = False
    if not repeat:
        if s.loop == "queue" and s.current:
            s.queue.append(s.current)  # finished song goes to the back
        s.current = s.queue.pop(0) if s.queue else None

    if not s.current or not vc.is_connected():
        s.current = None
        return
    s.started = time.monotonic()
    source = discord.FFmpegPCMAudio(s.current.stream, **FFMPEG_OPTS)
    vc.play(source, after=lambda err: play_next(guild, vc))


@tree.command(name="play", description="Play a YouTube link or search YouTube")
async def play(inter: discord.Interaction, query: str):
    user_channel = inter.user.voice.channel if inter.user.voice else None
    if not user_channel:
        return await inter.response.send_message("Join a voice channel first.", ephemeral=True)
    vc = inter.guild.voice_client
    if vc and vc.channel.id != user_channel.id:
        return await inter.response.send_message("I'm already in another voice channel.", ephemeral=True)

    safe = clean_query(query)
    if not safe:
        return await inter.response.send_message("Only YouTube links or search text, please.", ephemeral=True)

    s = get_state(inter.guild.id)
    if len(s.queue) >= MAX_QUEUE:
        return await inter.response.send_message("The queue is full.", ephemeral=True)
    if sum(t.requester == inter.user.id for t in s.queue) >= MAX_PER_USER:
        return await inter.response.send_message(
            f"You already have {MAX_PER_USER} songs queued.", ephemeral=True
        )

    await inter.response.defer()  # yt-dlp can exceed Discord's 3s reply limit
    loop = asyncio.get_running_loop()
    try:
        async with extract_slots:
            track = await loop.run_in_executor(None, extract, safe)
    except UserError as e:
        return await inter.followup.send(str(e))
    except Exception as e:
        print(f"[play] {str(e)[:300]}", flush=True)  # details stay in the log
        return await inter.followup.send("Couldn't play that. Try another link or search.")

    track.requester = inter.user.id
    vc = inter.guild.voice_client or await user_channel.connect()
    s.queue.append(track)
    if vc.is_playing() or vc.is_paused():
        await inter.followup.send(f"Queued: **{esc(track.title)}**")
    else:
        play_next(inter.guild, vc)
        await inter.followup.send(f"Now playing: **{esc(track.title)}**")


@tree.command(name="skip", description="Skip the current song, or remove song N from the queue")
@app_commands.describe(number="Queue position to remove (leave empty to skip the current song)")
async def skip(inter: discord.Interaction, number: int = 0):
    if not in_my_channel(inter):
        return await inter.response.send_message(NOT_WITH_BOT, ephemeral=True)
    s = get_state(inter.guild.id)
    if number:
        if not 1 <= number <= len(s.queue):
            return await inter.response.send_message("No song at that position.", ephemeral=True)
        removed = s.queue.pop(number - 1)
        return await inter.response.send_message(f"Removed: **{esc(removed.title)}**")

    vc = inter.guild.voice_client
    if vc.is_playing() or vc.is_paused():
        s.skipping = True  # makes play_next move on even in song-loop mode
        vc.stop()
        await inter.response.send_message("Skipped.")
    else:
        await inter.response.send_message("Nothing is playing.", ephemeral=True)


@tree.command(name="loop", description="Set loop mode")
@app_commands.choices(mode=[app_commands.Choice(name=m, value=m) for m in ("off", "song", "queue")])
async def loop_cmd(inter: discord.Interaction, mode: app_commands.Choice[str]):
    if not in_my_channel(inter):
        return await inter.response.send_message(NOT_WITH_BOT, ephemeral=True)
    get_state(inter.guild.id).loop = mode.value
    await inter.response.send_message(f"Loop: **{mode.value}**")


@tree.command(name="nowplaying", description="Show the current song")
async def nowplaying(inter: discord.Interaction):
    track = get_state(inter.guild.id).current
    if not track:
        return await inter.response.send_message("Nothing is playing.", ephemeral=True)
    await inter.response.defer()
    if track.color is None:
        track.color = await thumb_color(track.thumb)
    embed = discord.Embed(
        title=track.title[:256],
        url=track.page,
        description=esc((track.desc or "")[:1500]),
        color=track.color,
    )
    if track.thumb:
        embed.set_image(url=track.thumb)
    await inter.followup.send(embed=embed)


@tree.command(name="pause", description="Pause playback")
async def pause(inter: discord.Interaction):
    if not in_my_channel(inter):
        return await inter.response.send_message(NOT_WITH_BOT, ephemeral=True)
    vc = inter.guild.voice_client
    if vc.is_playing():
        vc.pause()
        await inter.response.send_message("Paused.")
    else:
        await inter.response.send_message("Nothing is playing.", ephemeral=True)


@tree.command(name="resume", description="Resume playback")
async def resume(inter: discord.Interaction):
    if not in_my_channel(inter):
        return await inter.response.send_message(NOT_WITH_BOT, ephemeral=True)
    vc = inter.guild.voice_client
    if vc.is_paused():
        vc.resume()
        await inter.response.send_message("Resumed.")
    else:
        await inter.response.send_message("Nothing is paused.", ephemeral=True)


@tree.command(name="queue", description="Show the queue")
async def show_queue(inter: discord.Interaction):
    s = get_state(inter.guild.id)
    if not s.queue:
        return await inter.response.send_message("The queue is empty.")
    lines = [f"{i}. {esc(t.title)}" for i, t in enumerate(s.queue[:10], 1)]
    more = f"\n...and {len(s.queue) - 10} more" if len(s.queue) > 10 else ""
    await inter.response.send_message("\n".join(lines) + more)


@tree.command(name="stop", description="Stop, clear the queue and leave")
async def stop(inter: discord.Interaction):
    if not in_my_channel(inter):
        return await inter.response.send_message(NOT_WITH_BOT, ephemeral=True)
    states.pop(inter.guild.id, None)  # resets queue, current song and loop
    await inter.guild.voice_client.disconnect()
    await inter.response.send_message("Stopped.")


client.run(TOKEN)
