"""
raid_alarm.py
────────────────────────────────────────────────────────────────────────────
Raid alarm driven by in-game Smart Alarms.

How it works:
1. Place a Smart Alarm in your base and wire it to something that powers it
   when you're raided (e.g. HBHF sensor, seismic sensor, a broken-wall
   detector, or a turret's "has target" output).
2. Pair it in-game (hold E on the alarm -> Pair). The bot stores it and
   receives the alarm's push notification whenever it gets power.
3. The bot then:
   - DMs you (and every registered teammate who paired the alarm)
   - Posts in the notification channel (optionally with TTS)
   - Optionally plays a sound in voice (RAID_ALARM_SOUND + ffmpeg): in the voice
     channel the alarm's owner is in, else VOICE_CHANNEL_ID

Commands: !raidalarm [on|off|status|test]  (test plays the voice sound now)
"""

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Dict, Optional

import discord

log = logging.getLogger("RaidAlarm")

SETTINGS_FILE = Path("raid_alarm.json")
DEDUPE_SECS = 30           # identical alarm pushes within this window are merged
VOICE_PLAY_SECS = 8
VOICE_CONNECT_SECS = 30    # the DAVE (E2EE) handshake makes joining slower than it used to be
DAVE_READY_SECS = 10


async def _wait_for_dave(vc: discord.VoiceClient, timeout: float = DAVE_READY_SECS) -> bool:
    """Wait until voice E2EE (DAVE) can encrypt. discord.py sends audio unencrypted until then,
    and clients in a DAVE call drop those frames, so playing right after connect is silent."""
    state = getattr(vc, "_connection", None)
    if state is None or not hasattr(state, "can_encrypt"):
        return True    # older discord.py without DAVE
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if getattr(state, "dave_protocol_version", 0) == 0 or state.can_encrypt:
            return True
        await asyncio.sleep(0.1)
    return False


class RaidAlarm:
    def __init__(self):
        self._settings: Dict[str, dict] = self._load()
        self._recent_dm: Dict[tuple, float] = {}
        self._recent_channel: Dict[tuple, float] = {}
        self._last_alert: Dict[str, float] = {}
        self._voice_lock = asyncio.Lock()
        self.bot: Optional[discord.Client] = None
        self.voice_channel_id = 0

    def attach(self, bot: discord.Client, voice_channel_id: int = 0):
        """Give the alarm the bot and voice channel, for `!raidalarm test`."""
        self.bot = bot
        self.voice_channel_id = voice_channel_id

    # ── settings ──────────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            if SETTINGS_FILE.exists():
                return json.loads(SETTINGS_FILE.read_text())
        except Exception:
            pass
        return {}

    def _save(self):
        try:
            SETTINGS_FILE.write_text(json.dumps(self._settings, indent=2))
        except Exception as e:
            log.error("Could not save raid alarm settings: %s", e)

    def is_enabled(self, discord_id: str) -> bool:
        return self._settings.get(str(discord_id), {}).get("enabled", True)

    def set_enabled(self, discord_id: str, enabled: bool):
        self._settings.setdefault(str(discord_id), {})["enabled"] = enabled
        self._save()

    def last_alert(self, discord_id: str) -> Optional[float]:
        return self._last_alert.get(str(discord_id))

    # ── triggering ────────────────────────────────────────────────────────────
    @staticmethod
    def _seen_recently(cache: dict, key: tuple) -> bool:
        now = time.time()
        for k, ts in list(cache.items()):
            if now - ts > DEDUPE_SECS:
                del cache[k]
        if key in cache:
            return True
        cache[key] = now
        return False

    async def trigger(self, bot: discord.Client, discord_id: str, server_name: str,
                      title: str, message: str, notify_channel_id: int = 0,
                      voice_channel_id: int = 0, tts: bool = False):
        discord_id = str(discord_id)
        title = title or "Smart Alarm"
        message = message or "Your Smart Alarm was triggered!"
        self._last_alert[discord_id] = time.time()

        embed = discord.Embed(
            title=f"[ALARM] {title}",
            description=f"**{message}**\n\nServer: **{server_name}**",
            color=0xFF0000,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text="Smart Alarm via Rust+")

        # DM the user
        if self.is_enabled(discord_id) and not self._seen_recently(
                self._recent_dm, (discord_id, title, message)):
            try:
                user = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
                await user.send(embed=embed)
            except discord.Forbidden:
                log.warning("Cannot DM %s - DMs disabled", discord_id)
            except Exception as e:
                log.error("Failed to DM raid alert: %s", e)

        # Post / play once per alarm (teammates who paired it get the same push)
        if self._seen_recently(self._recent_channel, (server_name, title, message)):
            return
        ch = bot.get_channel(notify_channel_id) if notify_channel_id else None
        if ch:
            try:
                await ch.send(content=f"<@{discord_id}> {title}: {message}" if not tts
                              else f"{title}. {message}", embed=embed, tts=tts)
            except Exception as e:
                log.error("Failed to post raid alert: %s", e)
        result = await self._play_voice_alert(bot, discord_id, voice_channel_id)
        log.info("Raid alarm voice: %s", result)

    async def test_voice(self, discord_id: str) -> str:
        """`!raidalarm test`: play the voice sound now and say what happened."""
        if not self.bot:
            return "Voice test unavailable: the bot is not ready yet."
        return await self._play_voice_alert(self.bot, discord_id, self.voice_channel_id)

    async def _play_voice_alert(self, bot: discord.Client, discord_id: str, voice_channel_id: int) -> str:
        """Join voice and play RAID_ALARM_SOUND (needs ffmpeg + PyNaCl). Returns what happened."""
        sound = os.getenv("RAID_ALARM_SOUND", "").strip()
        if not sound:
            return "No voice sound: `RAID_ALARM_SOUND` is not set in `.env`."
        if not Path(sound).exists():
            log.warning("RAID_ALARM_SOUND file not found: %s", sound)
            return f"No voice sound: file `{sound}` not found (working dir `{Path.cwd()}`)."
        if not shutil.which("ffmpeg"):
            log.warning("RAID_ALARM_SOUND is set but ffmpeg is not installed / on PATH")
            return "No voice sound: ffmpeg is not installed / on PATH."

        # The alarm owner's current voice channel first, else VOICE_CHANNEL_ID
        channel = None
        for guild in bot.guilds:
            member = guild.get_member(int(discord_id))
            if member and member.voice and member.voice.channel:
                channel = member.voice.channel
                break
        if channel is None and voice_channel_id:
            channel = bot.get_channel(voice_channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            if voice_channel_id:
                return f"No voice sound: `VOICE_CHANNEL_ID` {voice_channel_id} is not a voice channel the bot can see."
            return "No voice sound: `VOICE_CHANNEL_ID` is not set and you are not in a voice channel."

        perms = channel.permissions_for(channel.guild.me)
        missing = [n for n, ok in (("View Channel", perms.view_channel), ("Connect", perms.connect),
                                   ("Speak", perms.speak)) if not ok]
        if missing:
            return f"No voice sound: the bot lacks **{', '.join(missing)}** in **{channel.name}**."
        if channel.user_limit and len(channel.members) >= channel.user_limit and not perms.move_members:
            return f"No voice sound: **{channel.name}** is full."

        async with self._voice_lock:
            vc = None
            result = f"Played `{Path(sound).name}` in **{channel.name}**."
            try:
                vc = channel.guild.voice_client
                if vc and vc.channel != channel:
                    await vc.move_to(channel)
                elif not vc:
                    vc = await channel.connect(timeout=VOICE_CONNECT_SECS)
                if not await _wait_for_dave(vc):
                    log.warning("Voice alert: DAVE encryption not ready after %ss, playing anyway",
                                DAVE_READY_SECS)
                await asyncio.sleep(0.5)    # let clients settle on the new member's keys
                done = asyncio.Event()
                play_error: list = []

                def _after(err):
                    if err:
                        play_error.append(err)
                    bot.loop.call_soon_threadsafe(done.set)

                started = time.monotonic()
                vc.play(discord.FFmpegPCMAudio(sound), after=_after)
                try:
                    await asyncio.wait_for(done.wait(), timeout=VOICE_PLAY_SECS * 3)
                except asyncio.TimeoutError:
                    vc.stop()
                    result += f" (cut off after {VOICE_PLAY_SECS * 3}s)"
                elapsed = time.monotonic() - started
                if play_error:
                    raise play_error[0]
                if elapsed < 1:
                    result = (f"Voice alert in **{channel.name}** ended after {elapsed:.1f}s: ffmpeg "
                              f"could not read `{sound}`?")
                else:
                    result = result.rstrip(".") + f" ({elapsed:.1f}s)."
                log.info("Voice alert: played %.1fs in %s (DAVE v%s)", elapsed, channel.name,
                         getattr(getattr(vc, "_connection", None), "dave_protocol_version", "?"))
            except asyncio.TimeoutError:
                log.error("Voice alert: timed out joining %s (see discord.voice_state log lines above)",
                          channel.name)
                result = (f"Voice alert failed in **{channel.name}**: could not join voice within "
                          f"{VOICE_CONNECT_SECS}s. Check the bot logs for `discord.voice_state` lines: "
                          "if it never gets past `Voice handshake complete`, UDP to Discord's voice "
                          "servers is blocked (firewall / Docker network).")
            except Exception as e:
                log.error("Voice alert error: %s", e, exc_info=True)
                result = f"Voice alert failed in **{channel.name}**: `{type(e).__name__}: {e}`"
            finally:
                if vc and vc.is_connected():
                    await vc.disconnect()
        return result


raid_alarm = RaidAlarm()


async def cmd_raidalarm(args: str, discord_id: str, user_manager, alarm_count: int = 0) -> str:
    """!raidalarm [on|off|status]"""
    if not discord_id or not user_manager.has_user(discord_id):
        return "You need to register first. DM the bot `!register`."

    cmd = (args or "status").lower().strip()
    if cmd in ("on", "enable", "start"):
        raid_alarm.set_enabled(discord_id, True)
        return "**Raid alarm DMs enabled.** You'll get a DM whenever one of your paired Smart Alarms fires."
    if cmd in ("off", "disable", "stop"):
        raid_alarm.set_enabled(discord_id, False)
        return "**Raid alarm DMs disabled.** Alarms are still posted in the notification channel."
    if cmd in ("status", "info"):
        last = raid_alarm.last_alert(discord_id)
        last_txt = f"{int((time.time() - last) // 60)} min ago" if last else "never (since bot start)"
        hint = "" if alarm_count else (
            "\n\n_No Smart Alarms paired on this server yet._ Place a Smart Alarm, power it from a "
            "sensor, then hold E on it -> **Pair**. It shows up in `!devices`."
        )
        return (
            "**Raid Alarm**\n"
            f"> DMs: **{'On' if raid_alarm.is_enabled(discord_id) else 'Off'}**\n"
            f"> Smart Alarms paired (this server): **{alarm_count}**\n"
            f"> Last alert: {last_txt}" + hint
        )
    if cmd == "test":
        return await raid_alarm.test_voice(discord_id)
    return ("Usage: `!raidalarm [on|off|status|test]`\n"
            "Raid alerts come from in-game **Smart Alarms** you pair with the bot.")
