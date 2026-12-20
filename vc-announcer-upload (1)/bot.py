import asyncio
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import discord
import imageio_ffmpeg
from dotenv import load_dotenv
from gtts import gTTS

load_dotenv()

ROOT = Path(__file__).resolve().parent
SOUNDS_DIR = ROOT / "sounds"
PEOPLE_FILE = ROOT / "people.json"
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac"}

TOKEN = os.environ["DISCORD_TOKEN"]
# Optional: also post a written message in this text channel.
TEXT_CHANNEL_ID = int((os.getenv("ANNOUNCE_CHANNEL_ID") or "0").strip()) or None
# Set PHRASE to use the same sentence for everyone ({name} = their name).
# Leave it unset and each person automatically gets their own phrase.
PHRASE = (os.getenv("PHRASE") or "").strip()
# Voice language for text-to-speech (en, es, fr, ...). English also varies accents.
TTS_LANG = (os.getenv("TTS_LANG") or "en").strip()
# Seconds to wait before speaking so the joiner's Discord has time to connect.
SPEAK_DELAY = float(os.getenv("SPEAK_DELAY") or "2")
# Max seconds of a music clip to play before the name.
MUSIC_SECONDS = float(os.getenv("MUSIC_SECONDS") or "8")
# Leave the voice channel right after announcing (1) or stay until it's empty (0).
LEAVE_AFTER_SPEAKING = (os.getenv("LEAVE_AFTER_SPEAKING") or "1").strip() != "0"

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()  # bundled ffmpeg, nothing to install

# Each person is automatically (and consistently) given one of these phrases...
PHRASES = [
    "{name} joined",
    "Look who it is, {name}",
    "{name} has arrived",
    "Welcome, {name}",
    "Hey, it's {name}",
    "{name} just hopped in",
    "Make way for {name}",
    "{name} is in the building",
    "Everybody say hi to {name}",
    "And here comes {name}",
]
# ...and one of these English accents (Google TTS regional voices).
ACCENTS = ["com", "co.uk", "com.au", "co.in", "ca", "ie", "co.za"]

intents = discord.Intents.default()
intents.voice_states = True
intents.guilds = True

bot = discord.Client(intents=intents)
locks: dict[int, asyncio.Lock] = {}


def lock_for(guild_id: int) -> asyncio.Lock:
    return locks.setdefault(guild_id, asyncio.Lock())


def humans(channel) -> list:
    return [m for m in channel.members if not m.bot]


def speakable(name: str) -> str:
    name = re.sub(r"[^\w\s'.-]", "", name)  # drop emojis and symbols
    name = name.replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip()
    return name or "Someone"


def load_people() -> dict:
    """Optional per-person overrides from people.json."""
    if not PEOPLE_FILE.exists():
        return {}
    try:
        data = json.loads(PEOPLE_FILE.read_text(encoding="utf-8"))
        return {str(k).lower(): v for k, v in data.items() if isinstance(v, dict)}
    except Exception as e:
        print(f"Could not read people.json (ignoring it): {e}")
        return {}


PEOPLE = load_people()


def list_sounds() -> list[Path]:
    if not SOUNDS_DIR.is_dir():
        return []
    return sorted(p for p in SOUNDS_DIR.iterdir() if p.suffix.lower() in AUDIO_EXTS)


def pick_profile(member: discord.Member):
    """Work out how to announce this person: (name, phrase, accent, music)."""
    h = int(hashlib.md5(str(member.id).encode()).hexdigest(), 16)

    name = speakable(member.display_name)
    phrase = PHRASE or PHRASES[h % len(PHRASES)]
    accent = ACCENTS[(h // 11) % len(ACCENTS)] if TTS_LANG.lower().startswith("en") else "com"

    music = None
    files = list_sounds()
    if files and (h // 101) % 3 == 0:  # roughly one person in three gets music
        music = files[(h // 1009) % len(files)]

    ov = PEOPLE.get(str(member.id)) or PEOPLE.get(member.name.lower()) or {}
    if ov.get("name"):
        name = str(ov["name"])
    if ov.get("phrase"):
        phrase = str(ov["phrase"])
    if ov.get("accent"):
        accent = str(ov["accent"])
    if "sound" in ov:
        s = str(ov["sound"] or "").strip()
        music = None if s.lower() in ("", "none") else SOUNDS_DIR / s

    if music is not None and not music.exists():
        print(f"Sound file not found, skipping: {music}")
        music = None
    return name, phrase, accent, music


def make_tts(text: str, path: str, accent: str) -> None:
    gTTS(text=text, lang=TTS_LANG, tld=accent).save(path)


async def play(vc: discord.VoiceClient, source, timeout: float = 30):
    loop = asyncio.get_running_loop()
    done = asyncio.Event()

    def after(err):
        if err:
            print(f"Playback error: {err}")
        loop.call_soon_threadsafe(done.set)

    vc.play(source, after=after)
    try:
        await asyncio.wait_for(done.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        vc.stop()


async def say_name(member: discord.Member, channel: discord.VoiceChannel):
    async with lock_for(member.guild.id):
        vc = member.guild.voice_client
        try:
            if vc is None or not vc.is_connected():
                vc = await channel.connect()
            elif vc.channel.id != channel.id:
                if humans(vc.channel):
                    return  # already busy in another channel
                await vc.move_to(channel)
        except Exception as e:
            print(f"Could not join {channel.name}: {e}")
            return

        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            name, phrase, accent, music = pick_profile(member)
            text = phrase.replace("{name}", name)
            await asyncio.to_thread(make_tts, text, path, accent)
            # Give the joiner's own Discord a moment to finish connecting to
            # voice, otherwise they miss the start of the announcement.
            await asyncio.sleep(SPEAK_DELAY)

            print(f"Announcing '{text}' ({accent})" + (f" with {music.name}" if music else ""))
            if music:
                clip = discord.FFmpegPCMAudio(
                    str(music), executable=FFMPEG, options=f"-t {MUSIC_SECONDS}"
                )
                await play(vc, discord.PCMVolumeTransformer(clip, volume=0.6), timeout=MUSIC_SECONDS + 5)
            await play(vc, discord.FFmpegPCMAudio(path, executable=FFMPEG))
        except Exception as e:
            print(f"Could not speak: {e}")
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

        if LEAVE_AFTER_SPEAKING and vc.is_connected():
            await asyncio.sleep(0.5)  # let the last of the audio finish
            await vc.disconnect()


async def leave_if_empty(guild: discord.Guild, left_channel):
    async with lock_for(guild.id):
        vc = guild.voice_client
        if vc and vc.is_connected() and vc.channel.id == left_channel.id:
            if not humans(vc.channel):
                await vc.disconnect()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id: {bot.user.id})")
    print(f"{len(list_sounds())} music clip(s) loaded, {len(PEOPLE)} custom person setting(s)")


@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot:
        return

    # Someone left the channel the bot is in: leave once nobody is left.
    if before.channel and before.channel != after.channel:
        vc = member.guild.voice_client
        if vc and vc.channel and vc.channel.id == before.channel.id:
            await leave_if_empty(member.guild, before.channel)

    # Someone joined or moved into a channel (ignore mute/deafen/stream changes).
    if after.channel is None or before.channel == after.channel:
        return

    if TEXT_CHANNEL_ID:
        text_channel = member.guild.get_channel(TEXT_CHANNEL_ID)
        if text_channel:
            try:
                await text_channel.send(
                    f"🔊 **{member.display_name}** joined **{after.channel.name}**",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException as e:
                print(f"Could not send text announcement: {e}")

    await say_name(member, after.channel)


bot.run(TOKEN)
