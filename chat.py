import os
import time
from collections import defaultdict, deque

import aiohttp
import discord

# Free providers, tried in order: (name, OpenAI-compatible base URL, env var with the key).
# A provider is skipped if its key isn't set in env.sh.
PROVIDERS = [
    ("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    ("cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ("mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
]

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

history = defaultdict(lambda: deque(maxlen=8))  # channel_id -> recent turns
models: dict[str, str] = {}                     # provider -> chosen model ID
blocked_until: dict[str, float] = {}            # provider -> monotonic time
last_used: dict[int, float] = {}                # user_id -> monotonic time


async def pick_model(http: aiohttp.ClientSession, name: str, base: str, key: str) -> str | None:
    async with http.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"}) as r:
        if r.status != 200:
            raise RuntimeError(f"model list HTTP {r.status}")
        data = (await r.json())["data"]
    ids = [m["id"].removeprefix("models/") for m in data]
    ids = [i for i in ids if not any(s in i.lower() for s in SKIP)]
    if name == "openrouter":
        ids = [i for i in ids if i.endswith(":free")]
    for keyword in PREFER[name]:
        for i in ids:
            if keyword in i.lower():
                return i
    return ids[0] if ids else None


async def ask(messages: list[dict]) -> str | None:
    """Try each provider in order; return the first answer, or None if all fail."""
    body_messages = [{"role": "system", "content": SYSTEM}, *messages]
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as http:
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
                            return text
                    else:
                        # Rate/quota limits rest 60s; bad key or model rest 5 min.
                        models.pop(name, None)  # pick a fresh model next time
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
    text = message.content.replace(f"<@{me.id}>", "").replace(f"<@!{me.id}>", "").strip()
    if not text:
        return

    now = time.monotonic()
    if now - last_used.get(message.author.id, 0) < USER_COOLDOWN:
        return await message.reply("Give me a few seconds.", mention_author=False)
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
