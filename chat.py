import os
import time
from collections import defaultdict, deque

import aiohttp
import discord
from discord import app_commands

# Free providers, tried in order: (name, OpenAI-compatible base URL, env var with the key).
# A provider is skipped if its key isn't set in env.sh.
PROVIDERS = [
    ("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    ("cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ("mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
]
PROVIDER_BY_NAME = {n: (base, env) for n, base, env in PROVIDERS}

# Model IDs go stale quickly, so the bot asks each provider for its current
# model list and uses the first model matching these keywords, in order.
PREFER = {
    "groq": ("gpt-oss-20b", "llama-3.1-8b", "llama-3.3", "gpt-oss-120b", "qwen", "llama"),
    "gemini": ("flash-lite", "flash"),
    "cerebras": ("llama", "gpt-oss", "qwen"),
    "openrouter": ("llama", "gemma", "mistral", "qwen"),  # free (:free) models only
    "mistral": ("mistral-small", "ministral", "mistral-medium"),
}
# Non-chat models to ignore.
SKIP = ("embed", "whisper", "tts", "audio", "image", "imagen", "veo", "guard", "moderation",
        "orpheus", "live", "transcribe", "vision", "robotics", "aqa", "computer", "ocr", "voxtral")

SYSTEM = (
    "You are a casual, friendly chatbot in a Discord server. "
    "Answer in 1-2 short paragraphs, under 1200 characters. "
    "Put any code in fenced code blocks. If you don't know, say so."
)
MAX_CHARS = 1900      # Discord's limit is 2000
USER_COOLDOWN = 8     # seconds between requests per user
GLOBAL_PER_MIN = 20   # AI requests per minute, all users combined
MAX_INPUT = 1500      # characters of a user's message sent to the AI
LIST_TTL = 600        # seconds to cache a provider's model list

history = defaultdict(lambda: deque(maxlen=8))   # channel_id -> recent turns
models: dict[str, str] = {}                      # provider -> model in use
pinned: dict[str, str] = {}                      # provider -> model chosen with /model
model_lists: dict[str, tuple[float, list[str]]] = {}  # provider -> (fetched at, ids)
blocked_until: dict[str, float] = {}             # provider -> monotonic time
last_used: dict[int, float] = {}                 # user_id -> monotonic time
last_answer: dict[str, str] = {}                 # provider/model of the latest reply
recent: deque[float] = deque()                   # timestamps of recent AI requests


def session(total: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=total))


async def fetch_models(http: aiohttp.ClientSession, name: str, base: str, key: str) -> list[str]:
    """Chat-capable model IDs offered by a provider (cached for LIST_TTL seconds)."""
    cached = model_lists.get(name)
    if cached and time.monotonic() - cached[0] < LIST_TTL:
        return cached[1]
    async with http.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"}) as r:
        if r.status != 200:
            raise RuntimeError(f"model list HTTP {r.status}")
        data = (await r.json())["data"]
    ids = [m["id"].removeprefix("models/") for m in data]
    ids = [i for i in ids if not any(s in i.lower() for s in SKIP)]
    if name == "openrouter":
        ids = [i for i in ids if i.endswith(":free")]
    model_lists[name] = (time.monotonic(), ids)
    return ids


async def pick_model(http: aiohttp.ClientSession, name: str, base: str, key: str) -> str | None:
    if name in pinned:
        return pinned[name]
    ids = await fetch_models(http, name, base, key)
    for keyword in PREFER[name]:
        for i in ids:
            if keyword in i.lower():
                return i
    return ids[0] if ids else None


async def ask(messages: list[dict]) -> str | None:
    """Try each provider in order; return the first answer, or None if all fail."""
    body_messages = [{"role": "system", "content": SYSTEM}, *messages]
    async with session(30) as http:
        for name, base, key_env in PROVIDERS:
            key = os.environ.get(key_env)
            if not key or blocked_until.get(name, 0) > time.monotonic():
                continue
            try:
                if name not in models:
                    model = await pick_model(http, name, base, key)
                    if not model:
                        raise RuntimeError("no usable model found")
                    models[name] = model
                    print(f"[chat] {name}: using {model}", flush=True)
                payload = {"model": models[name], "messages": body_messages, "max_tokens": 800}
                if "gpt-oss" in models[name]:
                    payload["reasoning_effort"] = "low"  # keeps answers short and fast
                async with http.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json=payload,
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        text = (data["choices"][0]["message"]["content"] or "").strip()
                        if text:
                            last_answer.update(provider=name, model=models[name])
                            return text
                    else:
                        models.pop(name, None)  # pick a fresh model next time
                        if r.status in (400, 404) and name in pinned:
                            print(f"[chat] {name}: pinned model rejected, back to auto", flush=True)
                            pinned.pop(name)
                        # Rate/quota limits rest 60s; bad key or model rest 5 min.
                        rest = 300 if r.status in (400, 401, 403, 404) else 60
                        blocked_until[name] = time.monotonic() + rest
                        print(f"[chat] {name}: HTTP {r.status} {(await r.text())[:150]}", flush=True)
            except Exception as e:
                models.pop(name, None)
                blocked_until[name] = time.monotonic() + 30
                print(f"[chat] {name}: {e!r}", flush=True)
    return None


def fit(text: str) -> str:
    """Trim to Discord's limit without leaving a code block open."""
    if len(text) <= MAX_CHARS:
        return text
    cut = text[:MAX_CHARS]
    cut = cut[: max(cut.rfind("\n"), cut.rfind(" "))] + "..."
    if cut.count("```") % 2:
        cut += "\n```"
    return cut


def over_global_limit() -> bool:
    """Count this request; True if the server-wide per-minute limit is already reached."""
    now = time.monotonic()
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= GLOBAL_PER_MIN:
        return True
    recent.append(now)
    return False


async def maybe_reply(client: discord.Client, message: discord.Message):
    """Answer only when the bot is mentioned or one of its messages is replied to."""
    if message.author.bot or not message.guild:
        return
    me = client.user

    replied_to_bot = False
    ref_text = ""
    if message.reference and message.reference.message_id:
        ref = message.reference.resolved
        if not isinstance(ref, discord.Message):
            try:
                ref = await message.channel.fetch_message(message.reference.message_id)
            except discord.HTTPException:
                ref = None
        if ref:
            replied_to_bot = ref.author.id == me.id
            if not replied_to_bot:
                ref_text = ref.content[:300]

    if me not in message.mentions and not replied_to_bot:
        return
    text = message.content.replace(f"<@{me.id}>", "").replace(f"<@!{me.id}>", "").strip()[:MAX_INPUT]
    if not text:
        return

    now = time.monotonic()
    if now - last_used.get(message.author.id, 0) < USER_COOLDOWN:
        return await message.reply("Give me a few seconds.", mention_author=False)
    if over_global_limit():
        return await message.reply(
            "I'm getting a lot of requests. Try again in a minute.", mention_author=False
        )
    last_used[message.author.id] = now

    content = f"{message.author.display_name}: {text}"
    if ref_text:
        content = f'(replying to: "{ref_text}")\n{content}'
    turns = history[message.channel.id]
    turns.append({"role": "user", "content": content})

    async with message.channel.typing():
        answer = await ask(list(turns))
    if answer is None:
        turns.pop()
        return await message.reply(
            "I'm out of free AI quota right now. Try again in a bit.", mention_author=False
        )

    answer = fit(answer)
    turns.append({"role": "assistant", "content": answer})
    await message.reply(
        answer, mention_author=False, allowed_mentions=discord.AllowedMentions.none()
    )


async def available(name: str) -> list[str]:
    """Models a provider offers right now; empty list if the lookup fails."""
    base, env = PROVIDER_BY_NAME[name]
    try:
        async with session(15) as http:
            return await fetch_models(http, name, base, os.environ[env])
    except Exception as e:
        print(f"[chat] {name}: model list failed: {e!r}", flush=True)
        return []


def register(tree: app_commands.CommandTree):
    """Add /model and /printmodel to the bot's command tree."""

    @tree.command(name="printmodel", description="Show which AI models are in use")
    @app_commands.guild_only()
    async def printmodel(inter: discord.Interaction):
        now = time.monotonic()
        lines = []
        for name, _, env in PROVIDERS:
            if not os.environ.get(env):
                continue
            model = models.get(name) or pinned.get(name) or "not picked yet"
            line = f"{name}: {model} ({'pinned' if name in pinned else 'auto'})"
            if blocked_until.get(name, 0) > now:
                line += f", resting {int(blocked_until[name] - now)}s"
            lines.append(line)
        if not lines:
            return await inter.response.send_message("No AI provider is configured.")
        msg = "Providers are tried top to bottom:\n```\n" + "\n".join(lines) + "\n```"
        if last_answer:
            msg += f"Last reply: **{last_answer['provider']}** / `{last_answer['model']}`"
        await inter.response.send_message(msg)

    @tree.command(name="model", description="List AI models you can switch to, or switch one")
    @app_commands.guild_only()
    @app_commands.describe(
        provider="Provider to list or change",
        model="Model ID, or 'auto' to let the bot choose (needs Manage Server)",
    )
    @app_commands.choices(provider=[app_commands.Choice(name=n, value=n) for n in PROVIDER_BY_NAME])
    async def model_cmd(
        inter: discord.Interaction,
        provider: app_commands.Choice[str] = None,
        model: str = None,
    ):
        changing = provider is not None and model is not None
        if changing and not inter.user.guild_permissions.manage_guild:
            return await inter.response.send_message(
                "You need the Manage Server permission to change the model.", ephemeral=True
            )
        await inter.response.defer(ephemeral=not changing)

        if changing:
            name = provider.value
            if not os.environ.get(PROVIDER_BY_NAME[name][1]):
                return await inter.followup.send(f"No API key is set for {name}.")
            if model == "auto":
                pinned.pop(name, None)
                models.pop(name, None)
                msg = f"**{name}** is back on automatic model selection."
            else:
                if model not in await available(name):
                    return await inter.followup.send(
                        f"`{model}` isn't in {name}'s model list. Run `/model provider:{name}` to see it."
                    )
                pinned[name] = model
                models[name] = model
                msg = f"**{name}** now uses `{model}`."
            blocked_until.pop(name, None)
            return await inter.followup.send(msg)

        names = [provider.value] if provider else [n for n, _, env in PROVIDERS if os.environ.get(env)]
        limit = 25 if provider else 8
        blocks = []
        for name in names:
            if not os.environ.get(PROVIDER_BY_NAME[name][1]):
                blocks.append(f"**{name}**: no API key set")
                continue
            ids = await available(name)
            shown = "\n".join(ids[:limit]) or "(could not load the list)"
            more = f"\n... and {len(ids) - limit} more" if len(ids) > limit else ""
            blocks.append(f"**{name}** ({len(ids)} models)\n```\n{shown}{more}\n```")
        tip = "Switch with `/model provider:<name> model:<id>` (needs Manage Server). `auto` resets."
        await inter.followup.send(fit("\n".join(blocks) + "\n" + tip))

    @model_cmd.autocomplete("model")
    async def model_autocomplete(inter: discord.Interaction, current: str):
        name = getattr(inter.namespace, "provider", None)
        if name not in PROVIDER_BY_NAME or not os.environ.get(PROVIDER_BY_NAME[name][1]):
            return []
        base, env = PROVIDER_BY_NAME[name]
        try:
            async with session(2.5) as http:
                ids = await fetch_models(http, name, base, os.environ[env])
        except Exception:
            return []
        options = ["auto", *ids]
        return [
            app_commands.Choice(name=i[:100], value=i)
            for i in options
            if current.lower() in i.lower()
        ][:25]
