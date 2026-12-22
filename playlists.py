"""Bounded metadata-only imports for YouTube and YouTube Music."""
import asyncio
import json
import logging
import re
import sys
from collections import deque
from contextlib import aclosing
from urllib.parse import parse_qs, urlsplit

import discord

BATCH = 25
PLAYLIST_LIMIT = 500
MAX_PENDING = PLAYLIST_LIMIT + 50
log = logging.getLogger("botify")


def is_live_video(info):
    return info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming")


def playlist_url(text):
    raw = text.strip().strip("<>")
    if raw.startswith(("youtube.com/", "music.youtube.com/", "www.youtube.com/")):
        raw = "https://" + raw
    url = urlsplit(raw)
    if url.scheme not in ("http", "https") or url.hostname not in {
        "youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com"
    } or url.path.rstrip("/") != "/playlist":
        return None
    key = parse_qs(url.query).get("list", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,200}", key):
        raise ValueError("Invalid YouTube playlist ID")
    return "https://www.youtube.com/playlist?list=" + key


async def batches(url, limit):
    """Read a single lazy extractor in order, with no per-video extraction."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--flat-playlist",
        "--lazy-playlist", "--dump-json", "--skip-download", "--encoding", "utf-8",
        "--playlist-end", str(limit), "--socket-timeout", "15", "--retries", "2",
        "--extractor-retries", "2", "--", url, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=1024 * 1024)
    try:
        batch = []
        for _ in range(limit):
            line = await asyncio.wait_for(proc.stdout.readline(), 60)
            if not line:
                break
            batch.append(json.loads(line))
            if len(batch) == BATCH:
                yield batch
                batch = []
        if batch:
            yield batch
        if await asyncio.wait_for(proc.wait(), 15):
            raise RuntimeError("Playlist extraction failed")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()


class PlaylistImports:
    def __init__(self, player, make_request):
        self.player = player
        self.make_request = make_request
        self.jobs = deque()
        self.task = None
        self.progress = None

    def capacity(self):
        pending = self.player.pending
        imported = sum(1 for item in pending if item and item.playlist)
        return min(PLAYLIST_LIMIT - imported, MAX_PENDING - len(pending))

    def submit(self, ctx, url, order):
        if self.capacity() <= 0 or len(self.jobs) >= PLAYLIST_LIMIT:
            return False
        self.jobs.append((ctx, url, order))
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())
        return True

    def cancel(self):
        self.jobs.clear()
        self.progress = None
        task, self.task = self.task, None
        if task:
            task.cancel()
        return task

    def blocked(self, item):
        return bool(item and self.jobs and item.order > self.jobs[0][2])

    async def run(self):
        while self.jobs:
            ctx, url, order = self.jobs[0]
            try:
                await self.load(ctx, url, order)
            except Exception as exc:
                log.warning("Playlist import stopped: %s", type(exc).__name__)
                try:
                    await ctx.send("Playlist import stopped. Check that the playlist is public and playable. Songs already added will stay queued.")
                except discord.HTTPException:
                    pass
            self.jobs.popleft()
            self.progress = None
            self.player.changed()

    async def load(self, ctx, url, order):
        limit = self.capacity()
        if limit <= 0:
            await ctx.send("Playlist queue full. Individual songs can still use the reserved slots.")
            return
        count = 0
        previous = None
        async with aclosing(batches(url, limit)) as stream:
            async for rows in stream:
                ids = tuple(row.get("id") for row in rows)
                if len(ids) == BATCH and ids == previous:
                    break
                previous = ids
                valid = [row for row in rows if re.fullmatch(r"[\w-]{11}", row.get("id") or "", re.ASCII)
                         and not is_live_video(row)
                         and row.get("availability") not in ("private", "premium_only", "subscriber_only", "needs_auth")
                         and row.get("title") not in (None, "", "[Private video]", "[Deleted video]")]
                if not valid:
                    continue
                if not count:
                    title = valid[0].get("playlist_title") or "YouTube playlist"
                    name = discord.utils.escape_markdown(title[:200]).replace("[", r"\[").replace("]", r"\]")
                    await ctx.send(f"Adding playlist [{name}]({url}) to queue.", suppress_embeds=True)
                pending = self.player.pending
                position = next((i for i, item in enumerate(pending) if item and item.order > order), len(pending))
                room = min(self.capacity(), limit - count)
                if room <= 0:
                    break
                requests = [self.make_request(ctx, row, order) for row in valid[:room]]
                pending[position:position] = requests
                count += len(requests)
                self.progress = f"{name} · {count} songs loaded"
                self.player.changed()
                if count >= limit or self.capacity() <= 0:
                    break
                await asyncio.sleep(0)
        if not count:
            await ctx.send("No playable songs found in that playlist.")
        else:
            log.info("Imported %d playlist songs", count)
