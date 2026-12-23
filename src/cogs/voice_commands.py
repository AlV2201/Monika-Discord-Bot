"""Voice command recognition for Discord voice chat.

Listens to audio from voice channels, uses speech-to-text (Whisper)
to recognize commands, and maps them to the music cog's slash commands.

Features
--------
- Per-guild configuration (wake word, language, STT model, command map)
- VAD-based recording (start on speech, stop on silence)
- Configurable TTS confirmation messages
- Music playback pausing/resuming during TTS output
- Graceful fallback when audio is noisy or STT fails
"""

from __future__ import annotations

import asyncio
import audioop
import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Set

from discord.ext import commands
import discord
from discord import app_commands, Interaction, VoiceClient

# Optional receive backend (discord-ext-voice-recv). discord.py 2.7.x does not
# provide built-in voice capture, so we use this when available.
try:
    from discord.ext import voice_recv  # type: ignore
    HAS_VOICE_RECV = True
except Exception:  # pragma: no cover
    voice_recv = None
    HAS_VOICE_RECV = False



# Optional TTS: gTTS (Google Text-to-Speech) if available.
try:
    from gtts import gTTS
    HAS_GTTS = True
except Exception:  # pragma: no cover
    HAS_GTTS = False

try:
    from faster_whisper import WhisperModel as _WhisperModel
    HAS_WHISPER = True
except Exception:  # pragma: no cover
    _WhisperModel = None
    HAS_WHISPER = False

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default configuration (overridable per‑guild via config dict or .env)
# ---------------------------------------------------------------------------

#: Default wake words that trigger listening. Matching is case‑insensitive.
DEFAULT_WAKE_WORDS: Set[str] = {"monika", "hey monika"}

#: Default languages Whisper may decode. Set to ``None`` to auto‑detect.
DEFAULT_LANGUAGE: Optional[str] = "en"

#: Default Whisper model size. Smaller = faster, larger = more accurate.
#: Valid values: "tiny", "base", "small", "medium", "large"
DEFAULT_STT_MODEL: str = "small"

#: Seconds of non‑speech audio before we stop recording the current phrase.
#: Recommended: 1.0 – 2.0
DEFAULT_SILENCE_TIMEOUT: float = 1.5

#: Seconds of pre‑roll audio to keep before the detected speech start.
DEFAULT_PRE_ROLL: float = 0.5

#: How many times the wake word must be detected in a row before we start
#: listening for a command. Set to 1 for immediate response.
DEFAULT_WAKE_CONFIRMATION_COUNT: int = 1

#: ---------------------------------------------------------------------------
#: TTS configuration defaults
# ---------------------------------------------------------------------------
DEFAULT_TTS_ENABLED: bool = True
DEFAULT_TTS_LANGUAGE: Optional[str] = "en"
DEFAULT_TTS_SPEED: float = 1.0

# ---------------------------------------------------------------------------
# Default command mapping: recognized phrase -> (command_name, confirmation_template)
# ---------------------------------------------------------------------------

#: Regex that extracts a YouTube search/query after a "play" command.
PLAY_QUERY_RE = re.compile(r"play\s+(.+)", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Voice‑capture state (per‑guild).  One instance lives per guild that has
# voice commands enabled.
# ---------------------------------------------------------------------------

VoiceCaptureState = Dict[str, object]


def _default_capture_state() -> VoiceCaptureState:
    return {
        "enabled": False,
        "channel_id": None,
        "wake_word": "monika",
        "wake_words": {"monika", "hey monika"},
        "language": "en",
        "stt_model": "small",
        "silence_timeout": 1.5,
        "pre_roll": 0.5,
        "wake_confirmation_count": 1,
        "wake_threshold": 0.8,
        "noise_threshold": 600,      # RMS gate on 16-bit PCM (0 = disabled)
        "tts_gain_db": 12.0,         # ffmpeg dB boost applied to gTTS clips
        "command_map": {},
        "listening": False,
        "last_wake_detections": 0,
        "task": None,
        # TTS config
        "tts_enabled": True,
        "tts_language": "en",
        "tts_speed": 1.0,
        # Live transcription debug board (/voice_command debug)
        "debug": False,
        "debug_channel_id": None,
        "debug_message_id": None,
        "debug_lines": [],
    }


# ---------------------------------------------------------------------------
# Audio bridge for discord-ext-voice-recv -> async capture loop
# ---------------------------------------------------------------------------

if HAS_VOICE_RECV:
    try:
        import davey as _davey
        HAS_DAVEY = True
    except Exception:  # pragma: no cover
        _davey = None
        HAS_DAVEY = False

    class _WakeWordSink(voice_recv.AudioSink):  # type: ignore[misc]
        """Receive transport-decrypted Opus frames, decrypt DAVE (if active),
        decode to PCM, and forward 16kHz mono PCM to the async capture loop.

        Handling Opus here (``wants_opus() == True``) is required for DAVE/E2EE
        channels: discord-ext-voice-recv only removes the transport-layer
        encryption, while DAVE encrypts the Opus payload itself via ``davey``.
        """

        def __init__(
            self,
            loop: asyncio.AbstractEventLoop,
            queue: "asyncio.Queue[bytes]",
            voice_client: object = None,
        ) -> None:
            super().__init__()
            self._loop = loop
            self._queue = queue
            self._vc_for_dave = voice_client
            self._opus_decoder = discord.opus.Decoder()
            self._resample_state = None

        def wants_opus(self) -> bool:
            return True

        def write(self, user: object, data) -> None:
            payload = getattr(data, "opus", None)
            if payload is None:
                packet = getattr(data, "packet", None)
                payload = getattr(packet, "decrypted_data", None)
            if not payload:
                return
            try:
                opus_bytes = bytes(payload)
                # Look up the DAVE session on each frame: the session can be
                # created or replaced after the listener starts ( MLS transitions).
                dave_session = getattr(getattr(self._vc_for_dave, "_connection", None), "dave_session", None)
                if dave_session is not None and HAS_DAVEY and getattr(dave_session, "ready", False):
                    user_id = getattr(user, "id", 0) or 0
                    opus_bytes = dave_session.decrypt(user_id, _davey.MediaType.audio, opus_bytes)
                # Opus decoder yields 48kHz stereo 16-bit PCM.
                pcm48 = self._opus_decoder.decode(opus_bytes, fec=False)
                mono = audioop.tomono(pcm48, 2, 0.5, 0.5)
                pcm16k, self._resample_state = audioop.ratecv(mono, 2, 1, 48000, 16000, self._resample_state)
            except Exception as e:
                log.debug("Voice frame decode failed: %s", e)
                return
            # Drop frames if the consumer is behind to avoid unbounded memory growth.
            def enqueue() -> None:
                try:
                    self._queue.put_nowait(pcm16k)
                except asyncio.QueueFull:
                    pass

            try:
                self._loop.call_soon_threadsafe(enqueue)
            except RuntimeError:
                pass  # event loop already closed

        def cleanup(self) -> None:
            return
else:
    _WakeWordSink = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Whisper model cache
# ---------------------------------------------------------------------------

WHISPER_MODELS: Dict[str, object] = {}


def _get_whisper_model(model_size: str, language: Optional[str]):
    if not HAS_WHISPER or _WhisperModel is None:
        raise RuntimeError(
            "faster-whisper is not installed. Install it to enable voice command recognition."
        )
    key = f"{model_size}/{language or 'auto'}"
    if key not in WHISPER_MODELS:
        log.info("Loading Whisper model %s (language=%s)", model_size, language)
        WHISPER_MODELS[key] = _WhisperModel(model_size, device="cpu", compute_type="int8")
    return WHISPER_MODELS[key]


# ---------------------------------------------------------------------------
# Wake‑word normalisation
# ---------------------------------------------------------------------------

def _wake_word_match(
    text: str, wake_words: Set[str], similarity: float = 0.8
) -> tuple[bool, str, str, float]:
    """Compare transcribed text against wake words, tolerating STT drift.

    Returns ``(matched, best_wake_word, best_heard_snippet, best_ratio)``.
    Whisper frequently renders "Monika" as "Monica"; comparing word sequences
    with a fuzzy ratio lets phonetic near-matches trigger while exposing the
    exact score for the debug board.
    """
    from difflib import SequenceMatcher

    lowered = text.lower().strip()
    if not lowered:
        return False, "", "", 0.0
    words = re.findall(r"[a-z0-9']+", lowered)
    best = (False, "", "", 0.0)
    for ww in sorted(w.strip().lower() for w in wake_words if w.strip()):
        if lowered.startswith(ww) or re.search(rf"\b{re.escape(ww)}\b", lowered):
            return True, ww, ww, 1.0
        target = re.findall(r"[a-z0-9']+", ww)
        if not target:
            continue
        n = len(target)
        needle = " ".join(target)
        for i in range(max(0, len(words) - n + 1)):
            candidate = " ".join(words[i : i + n])
            ratio = SequenceMatcher(None, needle, candidate).ratio()
            if ratio > best[3]:
                best = (ratio >= similarity, ww, candidate, ratio)
    return best


def _normalize_wake_word(text: str, wake_words: Set[str], similarity: float = 0.8) -> bool:
    return _wake_word_match(text, wake_words, similarity)[0]


# ---------------------------------------------------------------------------
# TTS helper: generate a short audio clip from text using gTTS.
# Returns a discord.FFmpegPCMAudio source (or ``None``).
# ---------------------------------------------------------------------------

_tts_counter = 0


def _make_tts_source(
    text: str,
    language: Optional[str] = None,
    speed: float = 1.0,
    boost_db: float = 12.0,
    volume: float = 1.0,
) -> Optional[discord.AudioSource]:
    global _tts_counter
    if not HAS_GTTS:
        return None
    if not text or not text.strip():
        return None
    try:
        tts = gTTS(text=text, lang=language or "en", slow=False)
        _tts_counter += 1
        tts_path = f"/tmp/tts_{os.getpid()}_{_tts_counter}.mp3"
        tts.save(tts_path)
        ffmpeg_source = discord.FFmpegPCMAudio(
            tts_path,
            before_options="-vn -loglevel error",
            options=f"-loglevel error -af volume={boost_db:.1f}dB",
        )
        source: discord.AudioSource = discord.PCMVolumeTransformer(ffmpeg_source, volume=volume)
        source._tts_path = tts_path  # type: ignore[attr-defined]
        return source
    except Exception as e:
        log.warning("TTS generation failed for %r: %s", text, e)
        return None


# ---------------------------------------------------------------------------
# The cog itself
# ---------------------------------------------------------------------------

class VoiceCommandsCog(commands.Cog):
    """Voice‑command recognition cog.

    Listens to audio from voice channels, uses Whisper STT to recognize
    commands, and maps them to the music cog's slash commands.

    Each guild has its own configuration (wake word, language, model,
    command map, TTS settings) stored in ``_states``.
    """

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot
        self._states: Dict[int, VoiceCaptureState] = {}
        self._tts_queues: Dict[int, "asyncio.Queue[tuple[discord.AudioSource, asyncio.Future[None]]]"] = {}
        self._tts_tasks: Dict[int, "asyncio.Task[None]"] = {}
        self._initialized = False

    # ------------------------------------------------------------------
    # Live transcription debug board
    # ------------------------------------------------------------------

    DEBUG_LINE_LIMIT = 14

    def _debug_board_content(self, state: VoiceCaptureState) -> str:
        lines = list(state.get("debug_lines") or [])
        body = "\n".join(lines) if lines else "_Waiting for speech…_"
        return (
            "🎙️ **Voice transcription debug** — live Whisper output "
            "(toggle with `/voice_command debug`)\n" + body
        )[:1990]

    async def _debug_log(self, guild_id: int, line: str) -> None:
        """Append a diagnostic line to the guild's live debug board and console."""
        state = self._states.get(guild_id)
        if state is None or not state.get("debug"):
            return
        log.info("[voice-debug guild %s] %s", guild_id, line)
        stamp = datetime.now().strftime("%H:%M:%S")
        lines: List[str] = state.setdefault("debug_lines", [])
        lines.append(f"`{stamp}` {line}")
        del lines[:-self.DEBUG_LINE_LIMIT]

        content = self._debug_board_content(state)
        channel = self.bot.get_channel(state.get("debug_channel_id") or 0)
        if channel is None or not isinstance(channel, discord.TextChannel):
            return
        try:
            msg_id = state.get("debug_message_id")
            msg = await channel.fetch_message(msg_id) if msg_id else None
            if msg is None:
                msg = await channel.send(content)
                state["debug_message_id"] = msg.id
            else:
                await msg.edit(content=content)
        except discord.NotFound:
            try:
                msg = await channel.send(content)
                state["debug_message_id"] = msg.id
            except discord.HTTPException as exc:
                log.warning("Could not post voice debug board: %s", exc)
        except discord.HTTPException as exc:
            log.debug("Could not update voice debug board: %s", exc)

    # ------------------------------------------------------------------
    # TTS playback with music pause/resume
    # ------------------------------------------------------------------

    def _tts_source(self, guild_id: int, text: str, state: VoiceCaptureState) -> Optional[discord.AudioSource]:
        """Build a boosted gTTS clip scaled relative to the guild's /volume."""
        music = self.bot.get_cog("Music")
        music_state = getattr(music, "states", {}).get(guild_id)
        music_volume = float(getattr(music_state, "volume", 1.0))
        gain = min(3.0, max(1.0, music_volume * 1.25))
        return _make_tts_source(
            text,
            state.get("tts_language", "en"),
            float(state.get("tts_speed", 1.0)),
            boost_db=float(state.get("tts_gain_db", 12.0)),
            volume=gain,
        )

    def _play_tts(self, vc: VoiceClient, guild_id: int, source: discord.AudioSource) -> None:
        """Queue *source* to be spoken over voice without replacing the music player.

        ``VoiceClient.play()`` cannot be used for TTS while music is playing:
        it would overwrite ``vc._player`` (and the music cog's ``after``
        callback). Instead we hold playback in the Music cog and stream TTS
        packets through ``vc.send_audio_packet``, releasing the hold once the
        clip has finished.
        """
        music = self.bot.get_cog("Music")
        if music is not None and hasattr(music, "hold_for_tts"):
            music.hold_for_tts(guild_id)
        queue = self._tts_queues.setdefault(guild_id, asyncio.Queue())
        queue.put_nowait(source)
        task = self._tts_tasks.get(guild_id)
        if task is None or task.done():
            self._tts_tasks[guild_id] = asyncio.create_task(
                self._tts_worker(guild_id, vc, queue)
            )

    @staticmethod
    def _send_tts_source(vc: VoiceClient, source: discord.AudioSource) -> None:
        """Send one TTS source at realtime pace (runs in a worker thread)."""
        frame_duration = 0.02  # 20ms / 960 samples at 48kHz
        encode = not source.is_opus()
        if encode and getattr(vc, "encoder", None) is None:
            vc.encoder = discord.opus.Encoder()  # type: ignore[assignment]
        start = time.perf_counter()
        loops = 0
        while True:
            data = source.read()
            if not data:
                break
            vc.send_audio_packet(data, encode=encode)
            loops += 1
            delay = start + loops * frame_duration - time.perf_counter()
            if delay > 0:
                time.sleep(delay)

    async def _tts_worker(
        self,
        guild_id: int,
        vc: VoiceClient,
        queue: "asyncio.Queue[discord.AudioSource]",
    ) -> None:
        music = self.bot.get_cog("Music")
        has_hold = music is not None and hasattr(music, "hold_for_tts")
        player = getattr(vc, "_player", None)
        was_playing = player is not None and player.is_playing()
        if was_playing and not has_hold:
            player.pause()  # type: ignore[union-attr]
        try:
            while True:
                try:
                    source = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    await asyncio.to_thread(self._send_tts_source, vc, source)
                except Exception as exc:
                    log.warning("TTS playback failed in guild %s: %s", guild_id, exc)
                finally:
                    try:
                        source.cleanup()
                    except Exception:
                        pass
                    tts_path = getattr(source, "_tts_path", None)
                    if tts_path:
                        try:
                            os.remove(tts_path)
                        except OSError:
                            pass
                    # Short grace window so a follow-up clip can take over the
                    # hold instead of music briefly cutting between clips.
                    await asyncio.sleep(0.15)
                    if has_hold:
                        music.release_for_tts(guild_id)  # type: ignore[union-attr]
        finally:
            if was_playing and not has_hold and player is not None and player.is_paused():
                try:
                    player.resume()  # type: ignore[union-attr]
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # App‑command group: /voice_command (sub‑commands)
    # ------------------------------------------------------------------

    voice_command = app_commands.Group(name="voice_command", description="Configure Hey Monika voice commands")

    @voice_command.command(name="enable", description="Enable Hey Monika voice commands in a voice channel")
    @app_commands.describe(
        channel="Voice channel to listen on (default: your current channel)",
        wake_word="Wake word that triggers listening (default: Monika)",
        language="STT language code (e.g. en, ja, es) (default: en)",
        model="Whisper model size (tiny, base, small, medium, large) (default: small)",
    )
    async def voice_command_enable(
        self,
        interaction: Interaction,
        channel: Optional[discord.VoiceChannel] = None,
        wake_word: str = "Monika",
        language: str = "en",
        model: str = "small",
    ) -> None:
        await self._set_voice_command(interaction, "enable", channel, wake_word, language, model)

    @voice_command.command(name="disable", description="Disable Hey Monika voice commands")
    async def voice_command_disable(self, interaction: Interaction) -> None:
        await self._set_voice_command(interaction, "disable", None, "Monika", "en", "small")

    async def _set_voice_command(
        self,
        interaction: Interaction,
        action: str,
        channel: Optional[discord.VoiceChannel] = None,
        wake_word: str = "Monika",
        language: str = "en",
        model: str = "small",
    ) -> None:
        await interaction.response.defer(ephemeral=False)

        guild = interaction.guild
        if guild is None:
            await interaction.followup.send("This command must be used in a server.", ephemeral=True)
            return

        gid = guild.id
        if gid not in self._states:
            self._states[gid] = _default_capture_state()

        state = self._states[gid]
        state["wake_word"] = wake_word.lower()
        state["wake_words"] = {w.strip().lower() for w in re.split(r"[\s,/]+", wake_word) if w}
        state["language"] = language
        state["stt_model"] = model

        if action == "enable":
            if state["enabled"]:
                await interaction.followup.send("Voice commands are already enabled for this server.", ephemeral=True)
                return

            vc: Optional[VoiceClient] = None
            if channel is None:
                user_vc = interaction.user.voice
                if user_vc and user_vc.channel:
                    vc = user_vc.channel.guild.voice_client  # type: ignore[assignment]
                else:
                    await interaction.followup.send("You must be in a voice channel to enable voice commands.", ephemeral=True)
                    return
            else:
                vc = channel.guild.voice_client  # type: ignore[assignment]

            if vc is None or not vc.is_connected():
                await interaction.followup.send("I am not connected to a voice channel in that channel.", ephemeral=True)
                return

            # voice-recv requires connecting with VoiceRecvClient; try to upgrade connection if needed.
            if HAS_VOICE_RECV and hasattr(voice_recv, "VoiceRecvClient") and not hasattr(vc, "listen"):
                try:
                    ch = vc.channel
                    await vc.disconnect(force=True)
                    vc = await ch.connect(cls=voice_recv.VoiceRecvClient, self_deaf=False)  # type: ignore[assignment]
                    log.info("Reconnected using VoiceRecvClient for voice capture (guild %s)", gid)
                except Exception as e:
                    log.warning("Could not upgrade to VoiceRecvClient: %s", e)

            state["channel_id"] = vc.channel.id
            state["enabled"] = True
            state["listening"] = False

            if self._states[gid]["task"] is None or self._states[gid]["task"].done():
                self._states[gid]["task"] = self.bot.loop.create_task(self._capture_loop(gid))

            tts_cfg = "enabled" if state.get("tts_enabled", True) else "disabled"
            tts_lang = state.get("tts_language", "en")
            tts_spd = state.get("tts_speed", 1.0)
            receive_note = ""
            use_voice_recv = HAS_VOICE_RECV and hasattr(vc, "listen")
            if not use_voice_recv:
                receive_note = (
                    "\n\n⚠️ Voice receive is not available in this build. "
                    f"(discord.py {discord.__version__}, voice-recv installed: {HAS_VOICE_RECV}). "
                    "The bot can join undeafened, but wake-word/STT capture needs a receive-capable "
                    "voice backend/connection (install discord-ext-voice-recv and reconnect)."
                )
            await interaction.followup.send(
                f"✅ Voice commands enabled.\n"
                f"Wake word: **{state['wake_word'].upper()}**\n"
                f"Language: **{state['language']}**\n"
                f"STT model: **{state['stt_model']}**\n"
                f"TTS: **{tts_cfg}** (lang: {tts_lang}, speed: {tts_spd})\n"
                f"Listening in: **{vc.channel.name}**{receive_note}",
                ephemeral=True,
            )
        else:
            state["enabled"] = False
            if state["task"] and not state["task"].done():
                state["task"].cancel()
                state["task"] = None
            await interaction.followup.send("🔇 Voice commands disabled for this server.", ephemeral=True)

    # ------------------------------------------------------------------
    # Background capture loop
    # ------------------------------------------------------------------

    async def _capture_loop(self, guild_id: int) -> None:
        state = self._states[guild_id]
        if state["enabled"] is False:
            return

        bot = self.bot
        guild = bot.get_guild(guild_id)
        if guild is None:
            return

        # Wait briefly for the voice handshake to finish: AudioReader needs
        # ``mode`` and ``secret_key`` from SESSION_DESCRIPTION before listen().
        vc: Optional[VoiceClient] = None
        for _ in range(50):
            candidate = guild.voice_client
            if (
                candidate is not None
                and hasattr(candidate, "is_connected")
                and candidate.is_connected()
                and getattr(candidate, "secret_key", None)
            ):
                vc = candidate
                break
            if not state["enabled"]:
                return
            await asyncio.sleep(0.2)
        if vc is None:
            log.error("Voice client not ready for voice commands in guild %s", guild_id)
            state["enabled"] = False
            return

        channel = vc.channel

        # Voice receive requires a receive-capable voice client.
        # We support discord-ext-voice-recv (VoiceRecvClient.listen + AudioSink).
        use_voice_recv = HAS_VOICE_RECV and hasattr(vc, "listen") and _WakeWordSink is not None
        audio_queue: "asyncio.Queue[bytes]" = asyncio.Queue(maxsize=400)
        sink = None
        if use_voice_recv:
            try:
                sink = _WakeWordSink(asyncio.get_running_loop(), audio_queue, vc)
                vc.listen(sink)  # type: ignore[attr-defined]
                log.info("Voice receive started via discord-ext-voice-recv (guild %s)", guild_id)
            except Exception:
                log.exception("Failed to start voice-recv listener (guild %s)", guild_id)
                use_voice_recv = False

        if not use_voice_recv:
            log.error(
                "Voice receive is unavailable (guild %s). discord.py %s has no built-in capture; "
                "install discord-ext-voice-recv and ensure the bot connects with VoiceRecvClient.",
                guild_id, discord.__version__,
            )
            state["enabled"] = False
            return

        try:
            whisper = _get_whisper_model(state["stt_model"], state["language"])
        except Exception:
            log.exception("Failed to load Whisper model for guild %s", guild_id)
            state["enabled"] = False
            try:
                if sink is not None and hasattr(vc, "stop_listening"):
                    vc.stop_listening()  # type: ignore[attr-defined]
            except Exception:
                pass
            return

        sample_rate = 16000
        bytes_per_sec = sample_rate * 2  # 16-bit mono
        music = self.bot.get_cog("Music")
        has_hold = music is not None and hasattr(music, "hold_for_tts")

        silence_counter = 0.0
        wake_buffer = bytearray()
        wake_check_timer = 0.0
        wake_cooldown = 0.0
        wake_speech_frames = 0
        phrase_frames: List[bytes] = []
        recording = False
        capture_hold = False

        try:
            while True:
                got_frame = True
                try:
                    frame: bytes = await asyncio.wait_for(audio_queue.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    got_frame = False
                    frame = b""

                noise_threshold = int(state.get("noise_threshold", 600))
                if got_frame:
                    frame_duration = len(frame) / bytes_per_sec
                    frame_is_silent = (
                        len(frame) == 0
                        or (noise_threshold > 0 and audioop.rms(frame, 2) < noise_threshold)
                    )
                else:
                    frame_duration = 0.1
                    frame_is_silent = True

                if not recording:
                    wake_cooldown = max(0.0, wake_cooldown - frame_duration)
                    if got_frame:
                        wake_buffer.extend(frame)
                        if not frame_is_silent:
                            wake_speech_frames += 1
                        max_wake_bytes = bytes_per_sec * 2  # ~2s rolling window
                        if len(wake_buffer) > max_wake_bytes:
                            del wake_buffer[: len(wake_buffer) - max_wake_bytes]

                    wake_check_timer += frame_duration
                    if (
                        wake_cooldown <= 0
                        and wake_check_timer >= 0.5
                        and len(wake_buffer) >= bytes_per_sec * 0.8
                        and (noise_threshold <= 0 or wake_speech_frames >= 2)
                    ):
                        wake_check_timer = 0.0
                        wake_cooldown = 1.0
                        wake_speech_frames = 0
                        try:
                            detected_text = await asyncio.to_thread(
                                self._whisper_transcribe, bytes(wake_buffer), whisper, state
                            ) or ""
                            log.debug("Wake candidate in guild %s: %r", guild_id, detected_text)
                            threshold = float(state.get("wake_threshold", 0.8))
                            matched, best_ww, best_snippet, best_ratio = _wake_word_match(
                                detected_text, state["wake_words"], threshold
                            )
                            await self._debug_log(
                                guild_id,
                                f"👂 wake: `{detected_text or '(silence)'}` | "
                                f"best `{best_snippet or '-'}` vs `{best_ww or '-'}` "
                                f"= `{best_ratio:.2f}` "
                                f"{'✅ MATCH' if matched else f'· no match (need ≥{threshold:.2f})'}",
                            )
                            if matched:
                                state["last_wake_detections"] += 1
                                if state["last_wake_detections"] >= state["wake_confirmation_count"]:
                                    recording = True
                                    silence_counter = 0.0
                                    # Keep ~0.5s pre-roll so speech immediately after the
                                    # wake word isn't lost while Whisper is processing.
                                    pre_roll = bytes(wake_buffer[-bytes_per_sec // 2 :])
                                    phrase_frames = [pre_roll] if pre_roll else []
                                    wake_buffer.clear()
                                    wake_speech_frames = 0
                                    wake_cooldown = 0.8
                                    # Keep music paused from the wake word through
                                    # the command confirmation so it can't talk over TTS.
                                    if has_hold:
                                        music.hold_for_tts(guild_id)  # type: ignore[union-attr]
                                        capture_hold = True
                                    log.info("Wake word detected in guild %s: %r", guild_id, detected_text)
                                    await self._debug_log(
                                        guild_id, f"✅ Wake matched `{detected_text}` (score {best_ratio:.2f}) → listening"
                                    )

                                    if state.get("tts_enabled", True):
                                        yes_tts = self._tts_source(guild_id, "Yes?", state)
                                        if yes_tts is not None:
                                            self._play_tts(vc, guild_id, yes_tts)
                            else:
                                state["last_wake_detections"] = max(0, state["last_wake_detections"] - 1)
                        except Exception as e:
                            log.debug("Wake-word Whisper error: %s", e)
                else:
                    if got_frame:
                        phrase_frames.append(frame)

                    if frame_is_silent:
                        silence_counter += frame_duration
                    else:
                        silence_counter = 0.0

                    if silence_counter >= float(state["silence_timeout"]):
                        recording = False
                        silence_counter = 0.0

                        all_frames = b"".join(phrase_frames)
                        phrase_frames = []
                        if len(all_frames) < bytes_per_sec * 0.3:
                            log.debug("Phrase too short, discarding (guild %s)", guild_id)
                            if capture_hold:
                                music.release_for_tts(guild_id)  # type: ignore[union-attr]
                                capture_hold = False
                            continue

                        try:
                            text = await self._transcribe_audio(all_frames, whisper, state)
                            await self._debug_log(guild_id, f"📝 phrase: `{text or '(empty)'}`")
                            if text is not None:
                                await self._process_command(guild_id, text, channel)
                            else:
                                log.info("STT returned empty text (guild %s)", guild_id)
                        except Exception as exc:
                            log.exception("STT / command processing failed (guild %s): %s", guild_id, exc)
                        finally:
                            if capture_hold:
                                music.release_for_tts(guild_id)  # type: ignore[union-attr]
                                capture_hold = False

        except asyncio.CancelledError:
            log.info("Voice capture loop cancelled for guild %s", guild_id)
        except Exception:
            log.exception("Unexpected error in voice capture loop (guild %s)", guild_id)
        finally:
            if capture_hold:
                try:
                    music.release_for_tts(guild_id)  # type: ignore[union-attr]
                except Exception:
                    pass
            try:
                if sink is not None and hasattr(vc, "stop_listening"):
                    vc.stop_listening()  # type: ignore[attr-defined]
            except Exception:
                pass

    # ------------------------------------------------------------------
    @staticmethod
    def _whisper_transcribe(audio_frames: bytes, whisper_model: object, state: dict) -> Optional[str]:
        """Run synchronous faster-whisper inference on 16kHz mono s16le PCM."""
        import numpy as np
        audio = np.frombuffer(audio_frames, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _ = whisper_model.transcribe(
            audio,
            language=state.get("language") or None,
            without_timestamps=True,
            vad_filter=True,
            beam_size=1,
        )
        text = "".join(seg.text for seg in segments).strip()
        return re.sub(r"\s+", " ", text).lower() or None

    async def _transcribe_audio(self, audio_frames: bytes, whisper_model: object, state: dict) -> Optional[str]:
        try:
            return await asyncio.to_thread(self._whisper_transcribe, audio_frames, whisper_model, state)
        except Exception as e:
            log.warning("Whisper transcription error: %s", e)
            return None

    # ------------------------------------------------------------------
    async def _process_command(self, guild_id: int, text: str, channel: discord.VoiceChannel) -> None:
        """Parse recognised text and invoke the matching music command."""
        state = self._states[guild_id]

        # ----- Determine command name and args -----
        cmd_name: Optional[str] = None
        cmd_args: Optional[dict] = None

        cm = state.get("command_map", {})
        for phrase, mapping in sorted(cm.items(), key=lambda kv: len(kv[0]), reverse=True):
            if phrase.lower() in text:
                cmd_name = mapping.get("command")
                cmd_args = mapping.get("args")
                break

        # Fallback to built‑in defaults
        if cmd_name is None:
            text_lower = text.lower()
            if any(kw in text_lower for kw in ("play", "run", "execute")):
                m = PLAY_QUERY_RE.search(text_lower)
                query = m.group(1).strip() if m else None
                cmd_name = "play"
                cmd_args = {"query": query} if query else None
            elif "resume" in text_lower or "unpause" in text_lower:
                cmd_name = "resume"
                cmd_args = None
            elif "pause" in text_lower:
                cmd_name = "pause"
                cmd_args = None
            elif "skip" in text_lower or "next" in text_lower:
                cmd_name = "skip"
                cmd_args = None
            elif "stop" in text_lower:
                cmd_name = "stop"
                cmd_args = None
            elif "queue" in text_lower or "list" in text_lower:
                cmd_name = "queue"
                cmd_args = None
            elif "loop" in text_lower:
                cmd_name = "loop"
                cmd_args = None

        if cmd_name is None:
            await self._debug_log(guild_id, f"❓ No command matched in `{text}`")
            asyncio.create_task(self._reply_to_channel(guild_id, "I didn't understand that command."))
            return

        await self._debug_log(
            guild_id, f"⚙️ Parsed `{text}` → `/{cmd_name}`" + (f" {cmd_args}" if cmd_args else "")
        )

        # Best-effort execution: call Music cog methods directly.
        # The Music hold keeps playback paused until the confirmation finishes.
        try:
            music = self.bot.get_cog("Music")
            if music is not None and hasattr(music, "execute_voice_command"):
                await music.execute_voice_command(guild_id, channel, cmd_name, cmd_args)
        except Exception:
            log.exception("Failed to execute voice command %s (guild %s)", cmd_name, guild_id)

        # ----- Play TTS confirmation (if enabled) -----
        if state.get("tts_enabled", True):
            # Build a simple confirmation sentence.
            if cmd_name == "play":
                query = cmd_args.get("query") if cmd_args else None
                if query:
                    confirm_text = "Playing " + query + "."
                else:
                    confirm_text = "Playing."
            elif cmd_name == "pause":
                confirm_text = "Paused."
            elif cmd_name == "resume":
                confirm_text = "Resuming."
            elif cmd_name == "skip":
                confirm_text = "Skipped."
            elif cmd_name == "stop":
                confirm_text = "Stopped."
            elif cmd_name == "queue":
                confirm_text = "Queue shown."
            elif cmd_name == "loop":
                confirm_text = "Loop mode changed."
            else:
                confirm_text = "Command recognized."

            tts_source = self._tts_source(guild_id, confirm_text, state)
            if tts_source is not None:
                vc: VoiceClient = channel.guild.voice_client  # type: ignore[assignment]
                if vc is not None:
                    self._play_tts(vc, guild_id, tts_source)
            else:
                log.info("TTS disabled – skipping confirmation for %s", cmd_name)
        else:
            log.info("TTS disabled – skipping confirmation for %s", cmd_name)

        # ----- Reply to text channel -----
        # Build a simple reply embed / message text.
        reply_parts = ["🗣 Heard: **" + text + "** → **/" + cmd_name + "**"]
        if cmd_args and cmd_args.get("query"):
            reply_parts.append("(query: " + cmd_args["query"] + ")")
        reply_text = " ".join(reply_parts)

        asyncio.create_task(self._reply_to_channel(guild_id, reply_text))

        log.info("Voice command parsed in guild %s: %s (args=%s)", guild_id, cmd_name, cmd_args)

    # ------------------------------------------------------------------
    async def _reply_to_channel(self, guild_id: int, content: str) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        text_channels = [c for c in guild.text_channels]
        if not text_channels:
            return
        ch = text_channels[0]
        try:
            await ch.send(content)
        except discord.HTTPException:
            log.warning("Failed to send voice‑command reply to channel %s", ch.name)

    # ------------------------------------------------------------------
    @voice_command.command(name="add_command", description="Map a phrase to a music command")
    @app_commands.describe(
        phrase="Phrase to listen for (e.g. 'play song', 'next track')",
        command="Music slash command to run (play, pause, skip, stop, queue, loop)",
        args="Optional JSON args, e.g. {\"query\": \"despacito\"}",
    )
    async def voice_command_add_command(self, interaction: Interaction, phrase: str, command: str, args: Optional[str] = None) -> None:
        await interaction.response.defer(ephemeral=True)
        gid = interaction.guild_id
        if gid not in self._states:
            await interaction.followup.send("Voice commands not enabled for this server.", ephemeral=True)
            return
        parsed_args: Optional[dict] = None
        if args:
            try:
                parsed_args = json.loads(args)
                if not isinstance(parsed_args, dict):
                    raise ValueError("args must be a JSON object")
            except (ValueError, TypeError) as exc:
                await interaction.followup.send(f"Invalid args JSON: {exc}", ephemeral=True)
                return

        state = self._states[gid]
        key = phrase.lower().strip()
        mapping: dict = {"command": command.lower().lstrip("/"), "args": parsed_args}
        state["command_map"][key] = mapping
        await interaction.followup.send(f"✅ Added mapping: **{phrase}** → **/{mapping['command']}**" + (f" ({args})" if args else ""), ephemeral=True)

    @voice_command.command(name="list_commands", description="List active voice command mappings")
    async def voice_command_list_commands(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        gid = interaction.guild_id
        if gid not in self._states or not self._states[gid].get("command_map"):
            await interaction.followup.send("No voice command mappings configured.", ephemeral=True)
            return
        state = self._states[gid]
        cm = state["command_map"]
        lines = ["`" + k + "` → `/" + v["command"] + "`" + (f" ({v.get('args', '')})" if v.get("args") else "") for k, v in cm.items()]
        await interaction.followup.send("**Voice command mappings:**\n" + "\n".join(lines), ephemeral=True)

    @voice_command.command(name="debug", description="Show a live feed of what Whisper hears for wake words")
    @app_commands.describe(
        enabled="Turn the transcription feed on/off (omit to toggle)",
        channel="Text channel for the live feed (defaults to this channel)",
        threshold="Wake-word fuzzy match threshold, 0.5–1.0 (default: 0.8; lower = more forgiving)",
        noise_threshold="Noise gate RMS 0–3000 (default: 600; 0 disables; higher ignores background noise)",
        tts_gain="Extra gTTS volume boost in dB, 0–24 (default: 12)",
    )
    async def voice_command_debug(
        self,
        interaction: Interaction,
        enabled: Optional[bool] = None,
        channel: Optional[discord.TextChannel] = None,
        threshold: Optional[float] = None,
        noise_threshold: Optional[int] = None,
        tts_gain: Optional[float] = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        gid = interaction.guild_id
        if gid not in self._states:
            self._states[gid] = _default_capture_state()
        state = self._states[gid]
        if threshold is not None:
            if not 0.5 <= threshold <= 1.0:
                await interaction.followup.send("`threshold` must be between 0.5 and 1.0.", ephemeral=True)
                return
            state["wake_threshold"] = threshold
        if noise_threshold is not None:
            if not 0 <= noise_threshold <= 3000:
                await interaction.followup.send("`noise_threshold` must be between 0 and 3000.", ephemeral=True)
                return
            state["noise_threshold"] = noise_threshold
        if tts_gain is not None:
            if not 0 <= tts_gain <= 24:
                await interaction.followup.send("`tts_gain` must be between 0 and 24 dB.", ephemeral=True)
                return
            state["tts_gain_db"] = tts_gain
        turn_on = (not state.get("debug", False)) if enabled is None else enabled

        if turn_on:
            target = channel or interaction.channel
            if not isinstance(target, discord.TextChannel):
                await interaction.followup.send(
                    "Run this in a text channel or specify `channel`.", ephemeral=True
                )
                return
            state["debug"] = True
            state["debug_channel_id"] = target.id
            state["debug_lines"] = []
            state["debug_message_id"] = None
            await self._debug_log(
                gid,
                f"🟢 Debug on — wake words: `{', '.join(sorted(state['wake_words']))}` "
                f"(match ≥{float(state.get('wake_threshold', 0.8)):.2f}, "
                f"noise gate {state.get('noise_threshold', 600)}, "
                f"TTS +{float(state.get('tts_gain_db', 12.0)):.0f}dB), "
                f"model `{state['stt_model']}`, language `{state['language']}`",
            )
            await interaction.followup.send(
                f"🎙️ Live transcription feed enabled in {target.mention}. "
                "Every wake-word check and command phrase will appear there as you speak. "
                "Tune with `threshold:`, `noise_threshold:`, or `tts_gain:`; "
                "run `/voice_command debug` again to stop.",
                ephemeral=True,
            )
        else:
            msg_id = state.get("debug_message_id")
            channel_id = state.get("debug_channel_id")
            state["debug"] = False
            state["debug_channel_id"] = None
            state["debug_message_id"] = None
            state["debug_lines"] = []
            if msg_id and channel_id:
                ch = self.bot.get_channel(channel_id)
                if isinstance(ch, discord.TextChannel):
                    try:
                        msg = await ch.fetch_message(msg_id)
                        await msg.edit(content=msg.content + "\n🛑 _Debug stopped._")
                    except discord.HTTPException:
                        pass
            await interaction.followup.send("🛑 Live transcription feed disabled.", ephemeral=True)

    async def cog_unload(self) -> None:
        for task in list(self._tts_tasks.values()):
            if not task.done():
                task.cancel()
        for state in self._states.values():
            task = state.get("task")
            if task is not None and not task.done():
                task.cancel()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceCommandsCog(bot))
    log.info("VoiceCommandsCog loaded")