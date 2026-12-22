import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import Botify as main
import playlists


URL = "https://www.youtube.com/playlist?list=PL123456789"


def rows(start, count):
    return [dict(id=f"{i:011}", title=f"Song {i}", playlist_title="Test list", duration=137)
            for i in range(start, start + count)]


class PlaylistTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(guild=SimpleNamespace(id=123456), voice_client=Mock(),
                                   channel=Mock(), author=Mock(id=42), send=AsyncMock())
        self.player = SimpleNamespace(pending=[], changed=Mock(), current=None)
        self.jobs = playlists.PlaylistImports(self.player, main.playlist_request)

    def test_detection(self):
        self.assertEqual(playlists.playlist_url(URL.replace("www.", "music.") + "&si=x"), URL)
        self.assertIsNone(playlists.playlist_url("https://youtube.com/watch?v=123&list=abc"))
        self.assertIsNone(playlists.playlist_url("https://example.org/playlist?list=abc"))
        self.assertIsNone(playlists.playlist_url("my favorite playlist"))
        with self.assertRaises(ValueError):
            playlists.playlist_url("https://youtube.com/playlist")

    async def test_unsupported_links_never_enqueue(self):
        with patch.object(main, "enqueue") as enqueue:
            for link, service in (
                ("https://open.spotify.com/playlist/abc", "Spotify"),
                ("https://spotify.link/test", "Spotify"),
                ("<https://soundcloud.com/artist/sets/album>", "SoundCloud"),
                ("on.soundcloud.com/song", "SoundCloud"),
                ("https://www.youtube.com/live/abc?si=test", "YouTube live"),
                ("https://youtube.com/@artist/live", "YouTube live"),
            ):
                for command in (main.p, main.play_next):
                    await command.callback(self.ctx, url=link)
                    self.assertIn(service, self.ctx.send.await_args.args[0])
            enqueue.assert_not_called()
            await main.p.callback(self.ctx, url="Live and Let Die")
            enqueue.assert_awaited_once()

    def test_live_watch_url(self):
        with patch.object(main, "YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = {"is_live": True}
            with self.assertRaises(main.LiveVideoError):
                main.resolve("https://www.youtube.com/watch?v=example")

    async def test_playlist_filters_live(self):
        async def batches(url, limit):
            videos = rows(1, 3)
            for video, status in zip(videos, ("is_live", "is_upcoming", "was_live")):
                video["live_status"] = status
            yield videos
        with patch.object(playlists, "batches", batches):
            await self.jobs.load(self.ctx, URL, 1)
        self.assertEqual([r.title for r in self.player.pending], ["Song 3"])

    async def test_limit_and_reserved_slots(self):
        async def batches(url, limit):
            self.assertEqual(limit, 500)
            for start in range(0, 600, 25):
                yield rows(start, 25)
        with patch.object(playlists, "batches", batches):
            await self.jobs.load(self.ctx, URL, 1)
        self.assertEqual(len(self.player.pending), 500)
        self.assertEqual(self.player.changed.call_count, 20)
        self.assertEqual(self.player.pending[-1].title, "Song 499")
        self.assertFalse(self.jobs.submit(self.ctx, URL, 2))
        self.ctx.send.assert_awaited_once_with(f"Adding playlist [Test list]({URL}) to queue.", suppress_embeds=True)
        self.assertEqual(main.MAX_PENDING - len(self.player.pending), 50)

    async def test_queue_pages(self):
        self.player.pending = [main.playlist_request(self.ctx, row, 1) for row in rows(1, 23)]
        with patch.dict(main.players, {self.ctx.guild.id: self.player}):
            view = main.QueuePages(self.ctx)
            member = SimpleNamespace(voice=SimpleNamespace(channel=self.ctx.voice_client.channel))
            click = SimpleNamespace(user=member, response=AsyncMock())
            self.assertTrue(await view.interaction_check(click))
            member.voice = None
            self.assertFalse(await view.interaction_check(click))
            click.response.send_message.assert_awaited_once()
            first = view.render()
            self.assertEqual(len(first.fields[-1].value.splitlines()), 10)
            self.assertTrue(view.previous.disabled)
            interaction = SimpleNamespace(response=AsyncMock())
            await view.forward.callback(interaction)
            self.assertTrue(view.render().fields[-1].value.startswith("11. Song 11"))
            await view.forward.callback(interaction)
            self.assertEqual(view.render().footer.text, "Page 3 of 3")
            self.assertTrue(view.forward.disabled)
            await view.previous.callback(interaction)
            self.assertEqual(view.page, 1)
            self.player.pending.clear()
            self.assertEqual(view.render().footer.text, "Page 1 of 1")
            self.assertTrue(view.forward.disabled)
            view.stop()

    async def test_skips_unavailable_and_stops_repeating_batches(self):
        async def batches(url, limit):
            yield [dict(video, availability="private") for video in rows(1, 25)]
            yield rows(26, 25)
            yield rows(26, 25)
        with patch.object(playlists, "batches", batches):
            await self.jobs.load(self.ctx, URL, 1)
        self.assertEqual(len(self.player.pending), 25)
        self.assertEqual(self.player.pending[0].title, "Song 26")
        self.ctx.send.assert_awaited_once()

    async def test_empty_playlist(self):
        async def batches(url, limit):
            yield []
        with patch.object(playlists, "batches", batches):
            await self.jobs.load(self.ctx, URL, 1)
        self.assertEqual(self.player.pending, [])
        self.ctx.send.assert_awaited_once_with("No playable songs found in that playlist.")

    async def test_individual_overflow(self):
        player = main.players[self.ctx.guild.id] = main.Player(self.ctx)
        try:
            player.pending = [main.playlist_request(self.ctx, row, 1) for row in rows(0, 500)]
            for _ in range(51):
                await main.p.callback(self.ctx, url="individual")
            self.assertEqual(len(player.pending), 550)
            self.ctx.send.assert_awaited_once_with("Queue full (550 requests). Try again later.")
        finally:
            await player.shutdown()
            main.players.pop(self.ctx.guild.id, None)

    async def test_priority_and_import_order(self):
        gate = asyncio.Event()
        async def batches(url, limit):
            yield rows(1, 2)
            await gate.wait()
            yield rows(3, 2)
        with (
            patch.object(playlists, "batches", batches),
            patch.object(main, "resolve", side_effect=lambda q: (q, q)),
            patch.object(main, "open_audio", return_value=Mock()),
            patch.object(main, "preload", side_effect=lambda url: Mock()),
        ):
            await main.p.callback(self.ctx, url=URL)
            player = main.players[self.ctx.guild.id]
            try:
                async with asyncio.timeout(3):
                    while not player.active:
                        await asyncio.sleep(0.01)
                    await main.p.callback(self.ctx, url="normal")
                    await main.client.get_command("play-next").callback(self.ctx, url="priority")
                    gate.set()
                    await player.imports.task
                    while not all(x.track for x in player.pending):
                        await asyncio.sleep(0.01)
                self.assertEqual(player.current, "Song 1")
                self.assertEqual([x.title for x in player.pending], ["priority", "Song 2", "Song 3", "Song 4", "normal"])
                self.assertEqual(player.preparing.title, "priority")
            finally:
                await player.shutdown()

    async def test_clear_cancels_import(self):
        waiting = asyncio.Event()
        async def batches(url, limit):
            waiting.set()
            await asyncio.Event().wait()
            yield rows(1, 3)
        with patch.object(playlists, "batches", batches):
            await main.p.callback(self.ctx, url=URL)
            player = main.players[self.ctx.guild.id]
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                task = player.imports.task
                await main.clear.callback(self.ctx)
                await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(task.cancelled())
                self.assertFalse(player.pending)
                self.assertFalse(player.imports.jobs)
            finally:
                await player.shutdown()
