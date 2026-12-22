import asyncio
from collections import deque
import logging
import math
import os
import random
import struct
import subprocess
import tempfile
from threading import Lock
from dataclasses import dataclass
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from typing import NamedTuple
from weakref import WeakValueDictionary

import discord
import imageio_ffmpeg
from discord.ext import commands
from discord.gateway import DiscordVoiceWebSocket
from discord.voice_state import ConnectionFlowState, VoiceConnectionState
from yt_dlp import YoutubeDL

from playlists import MAX_PENDING, PlaylistImports, is_live_video, playlist_url


class Botify(commands.Bot):
    async def close(self):
        # Drain the music workers while the event loop can still run cleanup.
        try:
            await asyncio.gather(*(p.shutdown() for p in list(players.values())))
        finally:
            await super().close()


intents = discord.Intents.default()
intents.message_content = True
client = Botify(command_prefix="-", intents=intents,
                allowed_mentions=discord.AllowedMentions.none(),
                activity=discord.Game(name="-h for help"))
players = {}
voice_text_channels = {}
queue_locks = WeakValueDictionary()


class Track(NamedTuple):
    page: str
    title: str
    duration: float | None = None

    def song_key(self):
        url = urlsplit(self.page)
        host = url.hostname or ""
        if host == "youtu.be":
            return ("youtube", url.path.strip("/"))
        if host == "youtube.com" or host.endswith(".youtube.com"):
            video = parse_qs(url.query).get("v")
            if video:
                return ("youtube", video[0])
        return (host, url.path, url.query)

    def link(self):
        label = discord.utils.escape_markdown(self.title[:250], ignore_links=False)
        label = label.replace("[", r"\[").replace("]", r"\]")
        url = self.page.replace("(", "%28").replace(")", "%29")
        return f"[{label}]({url})"


log = logging.getLogger("botify")
log.setLevel(logging.INFO)
if not log.handlers:
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s botify %(message)s"))
    log.addHandler(console)
log.propagate = False


class LoggedSocket(DiscordVoiceWebSocket):
    _early_sender = None
    # Log event names only. Session payloads contain private voice material.
    events = {value: name for name, value in vars(DiscordVoiceWebSocket).items()
              if name.startswith(("MLS_", "DAVE_"))}

    def trace(self, direction, op):
        if op in self.events:
            state = self._connection
            log.debug("Voice handshake guild=%s %s %s session=%s ready=%s",
                     state.voice_client.guild.id, direction, self.events[op],
                     state.dave_session is not None, state.can_encrypt)

    async def received_message(self, msg):
        self.trace("received", msg["op"])
        if msg["op"] == self.DAVE_PREPARE_TRANSITION and self._connection.dave_session:
            data = msg["d"]
            self._connection.dave_session.prepare_transition(
                data["transition_id"], data["protocol_version"])
        await super().received_message(msg)
        if msg["op"] == self.SESSION_DESCRIPTION and self._early_sender is not None:
            # discord.py 2.7.1 discards binary events before session creation.
            # Apply the sender on this socket only, without rewinding seq_ack.
            sender, self._early_sender = self._early_sender, None
            session = self._connection.dave_session
            if session is not None:
                session.set_external_sender(sender)
                self.trace("applied deferred", self.MLS_EXTERNAL_SENDER)

    async def received_binary_message(self, msg):
        self.trace("received", msg[2])
        if msg[2] == self.MLS_EXTERNAL_SENDER and self._connection.dave_session is None:
            self._early_sender = msg[3:]
            self.seq_ack = int.from_bytes(msg[:2], "big")
            self.trace("deferred", msg[2])
            return
        # davey 0.2 requires explicit preparation before acknowledging the
        # transition. discord.py 2.7.1 assumes process_welcome activates it.
        state = self._connection
        session = state.dave_session
        if session is not None and msg[2] in (self.MLS_WELCOME, self.MLS_ANNOUNCE_COMMIT_TRANSITION):
            self.seq_ack, _, tid = struct.unpack_from(">HBH", msg)
            try:
                if msg[2] == self.MLS_WELCOME:
                    session.process_welcome(msg[5:])
                elif not session.process_commit(msg[5:]):
                    return
                session.prepare_transition(tid, state.dave_protocol_version)
            except Exception as exc:
                log.warning("DAVE preparation failed: %s", type(exc).__name__)
                await state._recover_from_invalid_commit(tid)
                return
            if tid:
                state.dave_pending_transitions[tid] = state.dave_protocol_version
                await self.send_transition_ready(tid)
            self.trace("prepared", msg[2])
            return
        try:
            await super().received_binary_message(msg)
        except Exception as exc:
            log.warning("Voice event %s failed: %s", self.events.get(msg[2]), type(exc).__name__)
            raise
        self.trace("processed", msg[2])

    async def send_as_json(self, data):
        await super().send_as_json(data)
        self.trace("sent", data["op"])

    async def send_binary(self, opcode, data):
        await super().send_binary(opcode, data)
        self.trace("sent", opcode)


class LoggedConnection(VoiceConnectionState):
    sent = failed = 0

    @property
    def can_encrypt(self):
        # A prepared session can be ready before the sending key is active.
        return super().can_encrypt and self.dave_session.can_encrypt

    async def _execute_transition(self, transition_id):
        if transition_id in self.dave_pending_transitions and self.dave_session:
            if not self.dave_session.execute_transition(transition_id):
                log.warning("DAVE transition %s was not pending in davey", transition_id)
        await super()._execute_transition(transition_id)
        log.debug("DAVE transition %s ready=%s", transition_id, self.can_encrypt)

    async def _connect_websocket(self, resume):
        # Same connection flow as discord.py 2.7.1, using our tracing socket.
        ws = await LoggedSocket.from_connection_state(
            self, resume=resume, hook=self.hook, seq_ack=getattr(self.ws, "seq_ack", -1))
        self.state = ConnectionFlowState.websocket_connected
        return ws

    async def reinit_dave_session(self):
        log.debug("DAVE session setup guild=%s version=%s", self.voice_client.guild.id,
                 self.dave_protocol_version)
        await super().reinit_dave_session()

    def send_packet(self, packet):
        try:
            super().send_packet(packet)
        except OSError as exc:
            self.failed += 1
            if self.failed == 1 or self.failed % 250 == 0:
                log.warning("UDP send failed: %s (failures=%d)", exc, self.failed)
            raise
        self.sent += 1


class LoggedVoice(discord.VoiceClient):
    def create_connection_state(self):
        return LoggedConnection(self)

    def encryption_ready(self):
        return self.is_connected() and self._connection.can_encrypt

    async def wait_ready(self, timeout=10):
        deadline = asyncio.get_running_loop().time() + timeout
        while not self.encryption_ready():
            if not self.is_connected() or asyncio.get_running_loop().time() >= deadline:
                self.report()
                return False
            await asyncio.sleep(0.2)
        log.debug("DAVE ready guild=%s version=%s", self.guild.id,
                 self._connection.dave_protocol_version)
        return True

    def send_audio_packet(self, data, *, encode=True):
        if encode and not self.encryption_ready():
            raise VoiceNotReady("DAVE session lost during playback")
        super().send_audio_packet(data, encode=encode)

    def report(self):
        member = self.guild.me
        state = member.voice
        conn = self._connection
        log.debug("Voice guild=%s playing=%s paused=%s speak_permission=%s "
                 "server_muted=%s self_muted=%s suppressed=%s DAVE_version=%s DAVE_ready=%s "
                 "UDP_sent=%d UDP_failed=%d (connection totals)",
                 self.guild.id, self.is_playing(), self.is_paused(),
                 self.channel.permissions_for(member).speak if self.channel else None,
                 getattr(state, "mute", None), getattr(state, "self_mute", None),
                 getattr(state, "suppress", None), conn.dave_protocol_version,
                 conn.can_encrypt, conn.sent, conn.failed)


def load_token():
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise ValueError("Set DISCORD_TOKEN before starting Botify.")
    return token


def deno_path():
    return shutil.which("deno", path=str(Path(sys.executable).parent)) or shutil.which("deno")


LIVE_NOTICE = "YouTube live streams aren't supported. Try a recorded video or a song name."


class LiveVideoError(ValueError):
    pass


def unsupported_link(query):
    if "://" not in query and "." not in query.partition("/")[0]:
        return None
    parsed = urlsplit(query if "://" in query else "//" + query.lstrip("/"))
    host = (parsed.hostname or "").rstrip(".").lower()
    for service, domains in (
        ("Spotify", ("spotify.com", "spotify.link", "spoti.fi")),
        ("SoundCloud", ("soundcloud.com", "snd.sc")),
    ):
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return f"{service} links and playlists aren't supported. Try a YouTube link or a song name."
    if host == "youtube.com" or host.endswith(".youtube.com"):
        path = parsed.path.rstrip("/")
        if path.startswith("/live/") or path.endswith("/live"):
            return LIVE_NOTICE
    return None


def resolve(query):
    parsed = urlsplit(query)
    if parsed.scheme in ("http", "https"):
        host = parsed.hostname or ""
        if not any(host == site or host.endswith("." + site)
                   for site in ("youtube.com", "youtu.be")):
            raise ValueError("Unsupported link")
    else:
        query = "ytsearch1:" + query
    deno = deno_path()
    options = dict(format="bestaudio/best", noplaylist=True, quiet=True,
                   playlistend=1, socket_timeout=15, retries=2)
    if deno:
        options["js_runtimes"] = {"deno": {"path": deno}}
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(query, download=False)
        if "entries" in info:
            info = next(iter(info["entries"]))
        if is_live_video(info):
            raise LiveVideoError(LIVE_NOTICE)
        return info["webpage_url"], info["title"], info.get("duration")


PCM_BYTES_PER_SECOND = 48000 * 2 * 2  # Stereo 16-bit PCM


class SeekableAudio(discord.AudioSource):
    def __init__(self):
        # Commands append on the event loop. Only the audio thread moves the cursor.
        self.jumps = deque()
        self.loop_lock = Lock()
        self.repeats = 0  # None means indefinitely.
        self.iteration = 0
        self.position = 0.0

    def repeat(self):
        with self.loop_lock:
            if self.repeats == 0:
                return False
            if self.repeats is not None:
                self.repeats -= 1
            self.iteration += 1
        self.rewind()
        return True

    def read(self):
        frame = self.read_frame()
        if not frame and self.repeat():
            frame = self.read_frame()
        return frame

    def jump(self, seconds):
        self.jumps.append(seconds * PCM_BYTES_PER_SECOND)


class BufferedAudio(SeekableAudio):
    """Stream yt-dlp stdout directly into FFmpeg and retain the first PCM frame."""
    first = None
    decoder = downloader = None
    silent_frames = 0
    history = None
    decoded = 0

    def __init__(self, page, selector):
        super().__init__()
        args = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--quiet",
                "--no-playlist", "--socket-timeout", "12", "--retries", "3",
                "--fragment-retries", "3", "--abort-on-unavailable-fragments",
                "--match-filters", "!is_live & live_status!=?is_upcoming & live_status!=?is_live"]
        if deno := deno_path():
            args.extend(["--js-runtimes", "deno:" + deno])
        args.extend(["-f", selector, "-o", "-", "--", page])
        self.downloader = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            self.decoder = subprocess.Popen(
                [imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", "pipe:0",
                 "-vn", "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"],
                stdin=self.downloader.stdout, stdout=subprocess.PIPE)
        except Exception:
            self.cleanup()
            raise
        finally:
            self.downloader.stdout.close()

    def rewind(self):
        self.history.seek(0)

    def read_frame(self):
        # The decoder pipe cannot seek. Keep decoded PCM, including skipped
        # samples, in a temporary file whose cursor tracks playback.
        if self.history is None:
            self.history = tempfile.TemporaryFile()
            if self.first:
                self.decoded = self.history.write(self.first)
                self.first = None
                self.history.seek(0)
        target = self.history.tell()
        while self.jumps:
            target = max(0, target + self.jumps.popleft())
        if target > self.decoded:
            self.history.seek(self.decoded)
            while target > self.decoded:
                block = self.decoder.stdout.read(min(target - self.decoded, PCM_BYTES_PER_SECOND))
                if not block:
                    self.check_complete()
                    return b""
                self.decoded += self.history.write(block)
        if self.history.tell() != target:
            self.history.seek(target)
        if target < self.decoded:
            frame = self.history.read(3840)
        else:
            frame = self.decoder.stdout.read(3840)  # 20 ms, stereo 48 kHz, signed 16-bit
            if frame:
                self.decoded += self.history.write(frame)
        if len(frame) == 3840:
            self.position = self.history.tell() / PCM_BYTES_PER_SECOND
            self.silent_frames = 0 if any(frame) else self.silent_frames + 1
            if self.silent_frames == 500:
                log.warning("FFmpeg produced 10 seconds of continuous silence")
            return frame
        self.check_complete()
        return b""

    def check_complete(self):
        # EOF can arrive just before yt-dlp publishes a nonzero exit status.
        try:
            code = self.decoder.wait(timeout=5)
            download = self.downloader.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise OSError("Audio process stalled at end of stream") from exc
        if code or download:
            log.warning("Incomplete stream: FFmpeg=%s yt-dlp=%s", code, download)
            raise OSError("Audio pipeline failed")

    def cleanup(self):
        for process in (self.downloader, self.decoder):
            if process and process.poll() is None:
                process.kill()
                process.wait()
        if self.decoder:
            self.decoder.stdout.close()
        if self.history:
            self.history.close()


async def open_audio(page):
    for selector in ("140/bestaudio/best", "251/bestaudio[ext=webm]/best", "best"):
        log.debug("Starting yt-dlp -> FFmpeg selector=%s", selector)
        source = BufferedAudio(page, selector)
        try:
            source.first = await asyncio.wait_for(asyncio.to_thread(source.decoder.stdout.read, 3840), 30)
            if len(source.first) != 3840:
                source.first = None
            if source.first:
                log.debug("Decoded first 3840 bytes of PCM FFmpeg_pid=%s", source.decoder.pid)
                return source
        except (OSError, TimeoutError, discord.DiscordException) as exc:
            log.debug("Stream startup failed: %s", type(exc).__name__)
        finally:
            if not source.first:
                await asyncio.to_thread(source.cleanup)
        log.debug("No audio from yt-dlp selector %s", selector)
    raise RuntimeError("No playable audio stream")


class VoiceNotReady(Exception):
    pass


class TestTone(discord.AudioSource):
    """Two seconds of quiet 440 Hz stereo PCM at 48 kHz."""
    def __init__(self):
        self.frames = 0
        self.data = b"".join(struct.pack("<hh", sample, sample)
                             for n in range(4800)
                             for sample in [round(3000 * math.sin(2 * math.pi * 440 * n / 48000))])

    def read(self):
        if self.frames >= 100:
            return b""
        start = self.frames % 5 * 3840
        self.frames += 1
        if self.frames in (1, 100):
            log.debug("Local test tone frame %s/100", self.frames)
        return self.data[start:start + 3840]


MAX_CACHE_BYTES = 128 * 1024 * 1024


@dataclass(eq=False)
class Request:
    query: str
    ctx: object
    track: Track | None = None
    search_message: discord.Message | None = None
    jumped: bool = False
    requested_by: int | None = None
    playlist: bool = False
    order: int = 0
    priority: bool = False

    @property
    def title(self):
        return self.track.title if self.track else "Searching: " + self.query


def playlist_request(ctx, row, order):
    track = Track("https://www.youtube.com/watch?v=" + row["id"], row["title"], row.get("duration"))
    return Request(track.title, ctx, track, playlist=True, order=order)


class CachedAudio(SeekableAudio):
    """Ready-to-play stereo PCM, deleted when Discord releases the source."""
    def __init__(self):
        super().__init__()
        self.file = tempfile.TemporaryFile()

    def rewind(self):
        self.file.seek(0)

    def read_frame(self):
        while self.jumps:
            self.file.seek(max(0, self.file.tell() + self.jumps.popleft()))
        frame = self.file.read(3840)
        self.position = self.file.tell() / PCM_BYTES_PER_SECOND
        return frame.ljust(3840, b"\0") if frame else b""

    def cleanup(self):
        self.file.close()


async def preload(page):
    source = cache = None
    try:
        source = await open_audio(page)
        cache = CachedAudio()
        cache.file.write(source.first)
        # Drain the existing decoder ahead of playback in one-second blocks.
        while chunk := await asyncio.to_thread(source.decoder.stdout.read, 192000):
            if cache.file.tell() + len(chunk) > MAX_CACHE_BYTES:
                return None
            cache.file.write(chunk)
        await asyncio.to_thread(source.check_complete)
        cache.file.seek(0)
        result, cache = cache, None
        return result
    except Exception as exc:
        log.warning("Preload failed, will stream instead: %s", type(exc).__name__)
        return None
    finally:
        if cache:
            cache.cleanup()
        if source:
            await asyncio.to_thread(source.cleanup)


def discard_cache(task):
    if not task.cancelled() and (source := task.result()) is not None:
        source.cleanup()


class Player:
    def __init__(self, ctx):
        self.ctx = ctx
        self.voice = ctx.voice_client
        self.pending = []
        self.order = 0
        self.imports = PlaylistImports(self, playlist_request)
        self.history = deque(maxlen=5)
        self.selected = None
        self.last_request = None
        self.request_streak = 0
        self.ready = asyncio.Event()
        self.lookup_needed = asyncio.Event()
        self.preparing = self.download = None
        self.active = False
        self.current = None
        self.playback = None
        self.worker = asyncio.create_task(self.lookup())
        self.task = asyncio.create_task(self.run())

    async def shutdown(self):
        audio_thread = getattr(self.voice, "_player", None)
        source = self.voice.source
        self.voice.stop()
        self.task.cancel()
        self.worker.cancel()
        # Unblock a read on the decoder pipe so Discord's audio thread can
        # finish and close its temporary history file.
        if isinstance(source, BufferedAudio):
            for process in (source.decoder, source.downloader):
                if process and process.poll() is None:
                    process.kill()
        await asyncio.gather(self.task, self.worker, return_exceptions=True)
        if audio_thread:
            await asyncio.to_thread(audio_thread.join, 3)

    def add(self, query):
        if query:
            log.info("Requested %r", query.query[:200])
        if query and query.priority:
            self.pending.insert(0, query)
        else:
            self.order += 1
            if query:
                query.order = self.order
            self.pending.append(query)
        self.changed()

    def changed(self, *, retry_preload=False):
        self.ready.set()
        self.lookup_needed.set()
        head = self.pending[0] if self.pending else None
        if retry_preload and self.download and self.download.done():
            # Shuffle can leave the same song first. Keep a usable cache,
            # but give an unsuccessful preload another chance.
            if self.download.cancelled() or self.download.exception() or self.download.result() is None:
                self.download = self.preparing = None
        if self.preparing is not head:
            if self.download:
                self.download.add_done_callback(discard_cache)
                self.download.cancel()
            self.preparing = self.download = None
        if self.active and head and head.track and not self.download and not self.imports.blocked(head):
            self.preparing = head
            self.download = asyncio.create_task(preload(head.track.page))

    def should_suggest_loop(self, item):
        if item.requested_by is None:
            return False
        key = (item.requested_by, item.track.song_key())
        self.request_streak = self.request_streak + 1 if key == self.last_request else 1
        self.last_request = key
        return self.request_streak == 3

    async def lookup(self):
        while True:
            self.lookup_needed.clear()
            item = next((x for x in self.pending if x and not x.track), None)
            if not item:
                await self.lookup_needed.wait()
                continue
            name = discord.utils.escape_markdown(item.query[:250])
            status = None
            suggest_loop = False
            play_now = False
            try:
                status = await item.ctx.send(f'Searching for "{name}" and adding to queue...', suppress_embeds=True)
            except discord.HTTPException:
                pass
            try:
                if item in self.pending:
                    item.track = Track(*await asyncio.to_thread(resolve, item.query))
                if item not in self.pending:
                    message = "Request removed."
                else:
                    log.info("Found %r", item.title[:200])
                    suggest_loop = self.should_suggest_loop(item)
                    if not self.playback and self.pending[0] is item:
                        item.search_message = status
                        play_now = True
                    else:
                        prefix = "Already playing song, added" if self.active else "Added"
                        message = (f"Added {item.track.link()} to the front of the queue. Playing next."
                                   if item.priority else f"{prefix} {item.track.link()} to queue.")
            except LiveVideoError:
                if item in self.pending:
                    self.pending.remove(item)
                message = LIVE_NOTICE
            except Exception as exc:
                log.warning("Track lookup failed: %s", type(exc).__name__)
                if item in self.pending:
                    self.pending.remove(item)
                message = f'Could not find a playable track for "{name}".'
            self.changed()
            if suggest_loop:
                author = item.ctx.author
                try:
                    await item.ctx.send(
                        f"{author.mention} I noticed you're queueing the same song multipe times, you can use `-loop 2` to repeat it twice "
                        "or `-loop` to repeat indefinitely. Your requests are still queued.",
                  allowed_mentions=discord.AllowedMentions(
                            users=[author], roles=False, everyone=False, replied_user=False))
                except discord.HTTPException:
                    log.warning("Could not send loop tip in guild %s", item.ctx.guild.id)
            if play_now:
                continue
            try:
                if status:
                    await status.edit(content=message, suppress=item.track is None)
                else:
                    await item.ctx.send(message, suppress_embeds=item.track is None)
            except discord.HTTPException:
                pass

    async def show_downloading(self, query):
        message = f"Downloading {query.track.link()}..."
        try:
            if query.search_message:
                await query.search_message.edit(content=message, suppress=False)
            else:
                query.search_message = await query.ctx.send(message)
        except discord.HTTPException:
            query.search_message = None

    async def play(self, query):
        if not self.voice.encryption_ready() and not await self.voice.wait_ready():
            raise VoiceNotReady("DAVE not ready after 10 seconds")
        if query is None:
            source, title = TestTone(), "a two-second local test tone"
        else:
            page, title = query.track.page, query.track.title
            log.debug("Found track %r", title[:200])
            source = None
            announced = False
            if self.preparing is query:
                download = self.download
                self.download = self.preparing = None
                try:
                    if query.jumped and not download.done():
                        await self.show_downloading(query)
                        announced = True
                    source = await download
                except asyncio.CancelledError:
                    download.add_done_callback(discard_cache)
                    download.cancel()
                    raise
            if source is None:
                if query.jumped and not announced:
                    await self.show_downloading(query)
                source = await open_audio(page)
        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def complete(error):
            if not finished.done():
                finished.set_result(error)

        def after(error):
            loop.call_soon_threadsafe(complete, error)

        try:
            if not self.voice.encryption_ready():
                raise VoiceNotReady("DAVE session lost while loading audio")
            self.voice.play(source, after=after)
            self.current = title
            log.info("Playing %r", title[:200])
            self.active = True
            self.changed()
        except Exception:
            source.cleanup()
            raise
        try:
            label = query.track.link() if query else title
            destination = query.ctx if query is not None else self.ctx
            message = f"Playing {label}"
            if query and query.search_message:
                try:
                    await query.search_message.edit(content=message, suppress=False)
                except discord.NotFound:
                    await destination.send(message)
                query.search_message = None
            else:
                await destination.send(message)
        except (discord.HTTPException, OSError):
            log.warning("Could not send playback message for guild %s", self.ctx.guild.id)
        error = await finished
        if error:
            raise error

    async def report_playback_error(self, query, error):
        title = query.title if query else "test tone"
        log.warning("Playback failed for %r: %s", title[:200], type(error).__name__)
        message = "An error occurred during this song's playback."
        message += " Moving to the next song." if self.pending else " The queue is empty."
        destination = query.ctx if query else self.ctx
        try:
            async with asyncio.timeout(5):
                if query and query.search_message:
                    try:
                        await query.search_message.edit(content=message, suppress=True)
                        return
                    except discord.HTTPException:
                        pass
                await destination.send(message)
        except Exception as exc:
            # A failed notification must never stop the queue worker.
            log.warning("Could not deliver playback warning: %s", type(exc).__name__)

    async def run(self):
        try:
            while self.voice.is_connected():
                if not self.pending:
                    self.ready.clear()
                    try:
                        await asyncio.wait_for(self.ready.wait(), 300)
                    except TimeoutError:
                        if self.pending:
                            continue
                        await self.voice.disconnect()
                        return
                    continue
                if self.imports.blocked(self.pending[0]) or (self.pending[0] and not self.pending[0].track):
                    self.ready.clear()
                    await self.ready.wait()
                    continue
                query = self.pending.pop(0)
                self.selected = query
                try:
                    self.playback = asyncio.create_task(self.play(query))
                    await self.playback
                except asyncio.CancelledError:
                    # A command can cancel a loading track without ending the queue worker.
                    if asyncio.current_task().cancelling():
                        raise
                    if query and query.search_message:
                        try:
                            await query.search_message.edit(content=f"Skipped {query.track.link()}.", suppress=True)
                        except discord.HTTPException:
                            pass
                except VoiceNotReady as exc:
                    log.warning("Voice unavailable guild=%s: %s", self.ctx.guild.id, exc)
                    self.pending.insert(0, query)
                    self.ready.clear()
                    await self.ctx.send("Waiting for Discord voice encryption. Queue held. "
                                        "Playback resumes automatically when ready. Use -L to leave.")
                    while self.pending and not self.voice.encryption_ready():
                        await asyncio.sleep(1)
                except Exception as exc:
                    await self.report_playback_error(query, exc)
                finally:
                    if self.active and self.selected is not None:
                        self.history.append(self.selected.track)
                    self.selected = None
                    self.playback = None
                    self.active = False
                    self.current = None
        finally:
            self.worker.cancel()
            importer = self.imports.cancel()
            self.pending.clear()
            self.history.clear()
            download = self.download
            self.changed()
            if download:
                await asyncio.gather(download, return_exceptions=True)
            if importer:
                await asyncio.gather(importer, return_exceptions=True)
            await asyncio.gather(self.worker, return_exceptions=True)
            if players.get(self.ctx.guild.id) is self:
                players.pop(self.ctx.guild.id)


@client.event
async def on_ready():
    print(f"Botify is online as {client.user}")


@client.event
async def on_voice_state_update(member, before, after):
    if member == client.user and before.channel is not None and after.channel is None:
        player = players.get(member.guild.id)
        if player and not player.voice.is_connected():
            player.task.cancel()
        channel = voice_text_channels.pop(member.guild.id, None)
        if channel:
            try:
                await channel.send("No one wanted me so I left")
            except discord.HTTPException:
                log.warning("Could not send voice farewell in guild %s", member.guild.id)


@client.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.UserInputError):
        await ctx.send("Check the arguments with -h.")
    elif isinstance(error, commands.CheckFailure):
        await ctx.send(str(error))
    else:
        log.error("Command failed", exc_info=error)
        await ctx.send("Command failed. Check the bot's permissions and console.")


@client.check
async def check_channel(ctx):
    if ctx.command.name in {"h", "help", "status"}:
        return True
    if not ctx.guild or not ctx.author.voice:
        raise commands.CheckFailure("You aren't in vc, so get on!")
    if ctx.voice_client and ctx.voice_client.channel != ctx.author.voice.channel:
        raise commands.CheckFailure("Join my voice channel first.")
    return True


@client.command()
async def J(ctx):
    if not ctx.voice_client:
        await ctx.author.voice.channel.connect(cls=LoggedVoice, self_deaf=False)
    voice_text_channels[ctx.guild.id] = ctx.channel


@client.command()
async def L(ctx):
    player = players.pop(ctx.guild.id, None)
    if player:
        player.task.cancel()
    if ctx.voice_client:
        voice_text_channels[ctx.guild.id] = ctx.channel
        await ctx.voice_client.disconnect()


@client.command(aliases=["play"])
async def p(ctx, *, url):
    await request_music(ctx, url)


@client.command(name="p-next", aliases=["play-next"])
async def play_next(ctx, *, url):
    await request_music(ctx, url, priority=True)


async def request_music(ctx, url, priority=False):
    url = url.strip().strip("<>")
    try:
        if notice := unsupported_link(url):
            await ctx.send(notice)
            return
        playlist = playlist_url(url)
    except ValueError:
        await ctx.send("Check the playlist URL and its list ID.")
        return
    if playlist and priority:
        await ctx.send("Use `-p` for playlists. `-p-next` takes one song.")
        return
    await enqueue(ctx, Request(playlist or url, ctx, requested_by=ctx.author.id,
                               playlist=bool(playlist), priority=priority))


@client.command()
@commands.guild_only()
async def status(ctx):
    await send_card(ctx, detailed=True)


def clock_text(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes}:{seconds:02d}"


def playback_time(ctx, player):
    source = song_source(ctx)
    if not source or not player.selected:
        return None
    elapsed = source.position
    duration = player.selected.track.duration
    if not duration or not math.isfinite(duration):
        return f"{clock_text(elapsed)} elapsed · duration unknown"
    left = math.ceil(duration - elapsed)
    filled = min(14, int(14 * elapsed / duration))
    bar = "▰" * filled + "▱" * (14 - filled)
    return f"`{clock_text(elapsed)} {bar} {clock_text(duration)}`  **{clock_text(left)} left**"


def music_card(ctx, detailed, page=0):
    player = players.get(ctx.guild.id)
    voice = ctx.voice_client
    title = "Botify status" if detailed else "Botify queue"
    embed = discord.Embed(title=title, colour=discord.Colour.green())
    if detailed:
        state = "Disconnected"
        if voice and voice.is_connected():
            state = "Paused" if voice.is_paused() else "Playing" if voice.is_playing() else "Idle"
        embed.add_field(name="Voice", value=state)
    if player and player.current:
        paused = voice and voice.is_paused()
        embed.add_field(name="Paused" if paused else "Now playing",
                        value=discord.utils.escape_markdown(player.current[:250]), inline=False)
        timing = playback_time(ctx, player)
        if timing:
            embed.add_field(name="Progress", value=timing, inline=False)
        if summary := loop_summary(ctx):
            embed.add_field(name="Loop", value=summary)
    tracks = queue_for(ctx)
    imports = getattr(player, "imports", None)
    if imports and imports.progress:
        embed.add_field(name="Importing playlist", value=imports.progress, inline=False)
    lines = []
    start = 0 if detailed else page * 10
    for i, song in enumerate(tracks[start:start + (8 if detailed else 10)], start + 1):
        title = discord.utils.escape_markdown(song.title)[:85] if song else "Test tone"
        line = f"{i}. {title}"
        if detailed:
            label = "Resolved" if song and song.track else "Pending"
            if song and player.preparing is song and player.download:
                task = player.download
                label = "Downloading"
                if task.done():
                    label = "Ready" if not task.cancelled() and not task.exception() and task.result() else "Streaming fallback"
            line += f": {label}"
        lines.append(line)
    embed.add_field(name=f"Queue ({len(tracks)})", value="\n".join(lines) or "Empty", inline=False)
    if not detailed:
        embed.set_footer(text=f"Page {page + 1} of {max(1, math.ceil(len(tracks) / 10))}")
    elif len(tracks) > len(lines):
        embed.set_footer(text=f"{len(tracks)-len(lines)} more songs")
    return embed


class QueuePages(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=900)
        self.ctx = ctx
        self.page = 0
        self.lock = asyncio.Lock()
        self.message = None

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    def render(self):
        last = max(0, (len(queue_for(self.ctx)) - 1) // 10)
        self.page = max(0, min(self.page, last))
        self.previous.disabled = self.page == 0
        self.forward.disabled = self.page == last
        return music_card(self.ctx, False, self.page)

    async def interaction_check(self, interaction):
        voice = self.ctx.voice_client
        member_voice = getattr(interaction.user, "voice", None)
        if voice and member_voice and member_voice.channel == voice.channel:
            return True
        await interaction.response.send_message("Join my voice channel to browse the queue.", ephemeral=True)
        return False

    async def move(self, interaction, step):
        async with self.lock:
            self.page += step
            await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        await self.move(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def forward(self, interaction, button):
        await self.move(interaction, 1)


card_updates = {}


def card_active(player):
    imports = getattr(player, "imports", None)
    return player and (player.current or player.pending or player.playback or (imports and imports.jobs))


async def refresh_card(ctx, detailed, message, player, previous, view=None):
    key = (ctx.guild.id, detailed)
    lock = view.lock if view else asyncio.Lock()
    try:
        while True:
            await asyncio.sleep(5)
            if players.get(ctx.guild.id) is not player:
                if ctx.guild.id not in players:
                    await message.edit(embed=music_card(ctx, detailed), view=None)
                if view:
                    view.stop()
                return
            if view and view.is_finished():
                return
            async with lock:
                card = view.render() if view else music_card(ctx, detailed)
                if card.to_dict() != previous.to_dict():
                    await message.edit(embed=card, view=view)
                    previous = card
            if not card_active(player):
                return
    except discord.HTTPException:
        return
    finally:
        if card_updates.get(key) is asyncio.current_task():
            card_updates.pop(key)


async def send_card(ctx, detailed):
    view = None if detailed else QueuePages(ctx)
    card = view.render() if view else music_card(ctx, detailed)
    message = await ctx.send(embed=card, view=view)
    if view:
        view.message = message
    key = (ctx.guild.id, detailed)
    old = card_updates.pop(key, None)
    if old:
        old.cancel()
    player = players.get(ctx.guild.id)
    if card_active(player):
        card_updates[key] = asyncio.create_task(refresh_card(ctx, detailed, message, player, card, view))


@client.command(hidden=True)
async def tone(ctx):
    await enqueue(ctx, None)


async def enqueue(ctx, item):
    # Serialize voice connection setup only. No search or download holds this lock.
    lock = queue_locks.setdefault(ctx.guild.id, asyncio.Lock())
    async with lock:
        if not ctx.voice_client:
            await ctx.author.voice.channel.connect(cls=LoggedVoice, self_deaf=False)
        voice_text_channels[ctx.guild.id] = ctx.channel
        player = players.get(ctx.guild.id)
        if not player or player.voice is not ctx.voice_client:
            player = players[ctx.guild.id] = Player(ctx)
        player.ctx = ctx
        if item and item.playlist:
            player.order += 1
            if player.imports.submit(ctx, item.query, player.order):
                return
            reply = "Playlist queue full. Try again after some songs have played."
        elif item is not None:
            if len(player.pending) < MAX_PENDING:
                player.add(item)
                return
            reply = f"Queue full ({MAX_PENDING} requests). Try again later."
        elif player.voice.is_playing() or player.voice.is_paused():
            reply = "Stop the current track with -s before testing."
        else:
            if None not in player.pending:
                player.pending.insert(0, None)
            player.changed()
            reply = "Local tone queued. Waiting for Discord voice encryption."
    await ctx.send(reply)


@client.command()
async def pause(ctx):
    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.pause()
        await ctx.send("Paused")
    else:
        await ctx.send("No song is playing.")


@client.command()
async def resume(ctx):
    if ctx.voice_client and ctx.voice_client.is_paused():
        ctx.voice_client.resume()
        await ctx.send("Resumed")
    else:
        await ctx.send("No song is paused.")


def queue_for(ctx):
    player = players.get(ctx.guild.id)
    return player.pending if player else []


def end_track(ctx):
    voice = ctx.voice_client
    if voice and (voice.is_playing() or voice.is_paused()):
        voice.stop()
        return True
    player = players.get(ctx.guild.id)
    if player and not player.active and player.playback and not player.playback.done():
        player.playback.cancel()
        return True
    return False


@client.command(aliases=["stop"])
async def s(ctx):
    player = players.get(ctx.guild.id)
    if player:
        player.imports.cancel()
        player.pending.clear()
        player.changed()
    end_track(ctx)
    await ctx.send("Stopped playback and cleared the queue.")


@client.command(aliases=["back"])
async def b(ctx):
    player = players.get(ctx.guild.id)
    if not player or not player.history:
        await ctx.send("No previous songs available. I remember the last five songs in this voice session.")
        return
    if len(player.pending) + 1 + int(player.selected is not None) > MAX_PENDING:
        await ctx.send("Remove a song before going back. The queue is full.")
        return
    previous = player.history.pop()
    # Preserve the interrupted song for forward navigation. Do not put it
    # back into history when its playback task finishes.
    if player.selected is not None:
        track = player.selected.track
        player.pending.insert(0, Request(track.title, ctx, track))
        player.selected = None
    if isinstance(previous, Track):
        restored = Request(previous.title, ctx, previous, jumped=True)
    else:
        # A skip can pass a request before its background lookup completes.
        restored = Request(previous, ctx, jumped=True)
    player.pending.insert(0, restored)
    player.changed()
    end_track(ctx)


@client.command(aliases=["next"])
async def n(ctx, number: int = 1):
    tracks = queue_for(ctx)
    if not tracks:
        await ctx.send("There are no more songs in the queue, go add some or use -pause or -stop to stop playing.")
        return
    if not 1 <= number <= len(tracks):
        await ctx.send(f"Choose a queue position from 1 to {len(tracks)}. Use -q to see the queue.")
        return
    player = players[ctx.guild.id]
    # Record queue order now, before the playback task finishes. Clearing
    # selected prevents its finally block from appending the current song twice.
    if player.selected is not None:
        player.history.append(player.selected.track)
        player.selected = None
    for item in tracks[:number - 1]:
        if item is not None:
            player.history.append(item.track or item.query)
    del tracks[:number - 1]
    if tracks[0] is not None:
        tracks[0].jumped = True
        tracks[0].order = 0
    player.changed()
    end_track(ctx)


@client.command(ignore_extra=False)
async def jump(ctx, seconds: int):
    await seek_song(ctx, seconds, backward=False)


@client.command(ignore_extra=False)
async def jump_back(ctx, seconds: int):
    await seek_song(ctx, seconds, backward=True)


def song_source(ctx):
    voice = ctx.voice_client
    source = voice.source if voice and (voice.is_playing() or voice.is_paused()) else None
    return source if isinstance(source, SeekableAudio) else None


def loop_summary(ctx):
    source = song_source(ctx)
    if source is None:
        return ""
    with source.loop_lock:
        count, iteration = source.repeats, source.iteration
    if count is None:
        return "∞ loop"
    if count or iteration:
        return f"{count} repeat{'s' if count != 1 else ''} remaining"
    return ""


@client.command(ignore_extra=False)
async def loop(ctx, count: int = None):
    player = players.get(ctx.guild.id)
    source = song_source(ctx)
    if not source or not player or not player.current:
        await ctx.send("No song is playing.")
        return
    if count is not None and count < 0:
        await ctx.send("Use a positive repeat count or `-loop 0` to turn looping off.")
        return
    with source.loop_lock:
        previous = source.repeats
        if count is None:
            source.repeats = None
            message = f"Looping {discord.utils.escape_markdown(player.current[:250])} indefinitely."
        elif count == 0:
            source.repeats = 0
            message = "Looping off. The current play will finish."
        elif previous is None:
            message = "Already looping indefinitely. Use `-loop 0` before setting a finite count."
        else:
            source.repeats += count
            total = source.repeats
            message = f"Looping {total} time{'s' if total != 1 else ''}."
            if previous:
                message = f"Added {count} more. {message}"
    await ctx.send(message)


async def seek_song(ctx, seconds, *, backward):
    command = "-jump_back" if backward else "-jump"
    direction = "back" if backward else "forward"
    if seconds <= 0 or seconds > 86400:
        await ctx.send(f"Use `{command} <seconds>` with a whole number from 1 to 86400.")
        return
    voice = ctx.voice_client
    source = song_source(ctx)
    if not source:
        await ctx.send("No song is playing.")
        return
    source.jump(-seconds if backward else seconds)
    unit = "second" if seconds == 1 else "seconds"
    if voice.is_paused():
        await ctx.send(f"Will jump {direction} {seconds} {unit} when you resume.")
    else:
        await ctx.send(f"Jumping {direction} {seconds} {unit}.")


@client.command(aliases=["queue", "print"])
async def q(ctx):
    await send_card(ctx, detailed=False)


@client.command(aliases=["remove"])
async def r(ctx, number: int):
    tracks = queue_for(ctx)
    if 1 <= number <= len(tracks):
        song = tracks.pop(number-1)
        players[ctx.guild.id].changed()
        await ctx.send(f"Removed {discord.utils.escape_markdown(song.title[:250]) if song else 'Test tone'}")
    else:
        await ctx.send("Choose a track number from -q.")


@client.command()
async def clear(ctx):
    queue_for(ctx).clear()
    if player := players.get(ctx.guild.id):
        player.imports.cancel()
        player.changed()
    await ctx.send("Cleared the queue, you're welcome.")


@client.command()
async def shuffle(ctx):
    random.shuffle(queue_for(ctx))
    if player := players.get(ctx.guild.id):
        for item in player.pending:
            if item:
                item.order = 0
        player.changed(retry_preload=True)
    await ctx.send("Shuffled the queue, you're welcome")


@client.command()
async def h(ctx):
    await ctx.send(
        "**Botify commands**\n"
        "**Playback**\n"
        "`-p` / `-play <song or URL>`  Search by name or queue a YouTube video or YouTube Music playlist (up to 500).\n"
        "Spotify, SoundCloud and live streams aren't supported.\n"
        "`-p-next` / `-play-next <song or URL>`  Put one song first in the queue.\n"
        "`-pause` / `-resume`  Pause or resume playback.\n"
        "`-s` / `-stop`  Stop playback and clear the queue.\n"
        "`-loop`  Repeat indefinitely. `-loop 3` adds 3 repeats. `-loop 0` turns looping off.\n"
        "`-jump <seconds>`  Jump forward in the current song, e.g. `-jump 30`.\n"
        "`-jump_back <seconds>`  Rewind the current song, e.g. `-jump_back 15`.\n"
        "`-b` / `-back`  Go back up to five songs in queue order, including skipped songs.\n"
        "`-n` / `-next`  Play the next song. The number is optional. Add it only to skip ahead in the queue. "
        "For example, `-n 3` plays song 3. Use `-b` afterward to play song 2.\n\n"
        "**Queue**\n"
        "`-q` / `-queue` / `-print`  Browse 10 songs per page with Previous and Next.\n"
        "`-r <number>` / `-remove <number>`  Remove a song by queue position.\n"
        "`-shuffle`  Mix up the queue.\n"
        "`-clear`  Remove all upcoming songs.\n\n"
        "**Voice and status**\n"
        "`-J`  Join your voice channel.\n"
        "`-L`  Leave and clear the queue.\n"
        "`-status`  Show playback, voice, and download status.\n\n"
        "**Other**\n"
        "`-h`  Show this guide.\n"
        "`-help [command]`  List commands or check how to use one."
    )


if __name__ == "__main__":
    try:
        token = load_token()
    except ValueError as exc:
        sys.exit(str(exc))
    try:
        client.run(token, log_level=logging.WARNING)
    except discord.LoginFailure:
        sys.exit("Discord rejected the token. Check DISCORD_TOKEN.")
    except discord.PrivilegedIntentsRequired:
        sys.exit("Enable Message Content Intent in Developer Portal > Bot.")
