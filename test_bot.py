import asyncio
import io
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import Botify as main


class BotTests(unittest.IsolatedAsyncioTestCase):
    def test_setup(self):
        self.assertTrue(main.client.intents.message_content)
        self.assertTrue(main.discord.http.Route.BASE.endswith("/v10"))
        encoder = main.discord.opus.Encoder()
        self.assertTrue(encoder.encode(bytes(3840), 960))
        subprocess.run([main.imageio_ffmpeg.get_ffmpeg_exe(), "-version"],
                       stdout=subprocess.DEVNULL, check=True)

    async def test_stream_fallback(self):
        bad, good = Mock(), Mock()
        bad.decoder.stdout.read.return_value = b""
        good.decoder.stdout.read.return_value = bytes(3840)
        with patch.object(main, "BufferedAudio", side_effect=[bad, good]):
            source = await main.open_audio("https://www.youtube.com/watch?v=test")
        bad.cleanup.assert_called_once()
        self.assertIs(source, good)

    def test_levels(self):
        source = main.BufferedAudio.__new__(main.BufferedAudio)
        main.SeekableAudio.__init__(source)
        source.decoder = Mock()
        source.first = bytes(3840)
        source.decoder.stdout.read.return_value = b"\x00\x40" * 1920
        with self.assertNoLogs("botify", level="WARNING"):
            for _ in range(50):
                source.read()
        source.decoder.stdout.read.return_value = bytes(3840)
        with self.assertLogs("botify", level="WARNING") as logs:
            for _ in range(1100):
                source.read()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("continuous silence", logs.output[0])
        source.decoder = None

    async def test_jump_back(self):
        data = b"".join(bytes([i]) * 3840 for i in range(160))
        stream = main.BufferedAudio.__new__(main.BufferedAudio)
        main.SeekableAudio.__init__(stream)
        stream.first = data[:3840]
        stream.decoder = Mock(stdout=io.BytesIO(data[3840:]))
        cache = main.CachedAudio()
        cache.file.write(data)
        cache.file.seek(0)
        for source in (stream, cache):
            self.addCleanup(source.cleanup)
            voice = Mock(source=source)
            voice.is_paused.return_value = True
            ctx = SimpleNamespace(voice_client=voice, send=AsyncMock())
            source.jump(2)
            self.assertEqual(source.read()[0], 100)
            await main.client.get_command("jump_back").callback(ctx, 1)
            voice.resume.assert_not_called()
            self.assertEqual(source.read()[0], 51)
            self.assertEqual([source.read()[0] for _ in range(50)], list(range(52, 102)))
            await main.jump_back.callback(ctx, 30)
            self.assertEqual(source.read()[0], 0)

    async def test_jump_stream(self):
        source = main.BufferedAudio.__new__(main.BufferedAudio)
        main.SeekableAudio.__init__(source)
        source.first = bytes(3840)
        source.decoder = Mock(stdout=io.BytesIO(bytes(192000 - 3840) + b"x" * 3840))
        source.decoder.wait.return_value = 0
        source.downloader = Mock()
        source.downloader.wait.return_value = 0
        voice = Mock(source=source)
        voice.is_paused.return_value = False
        ctx = SimpleNamespace(voice_client=voice, send=AsyncMock())
        await main.jump.callback(ctx, 1)
        self.assertEqual(source.read(), b"x" * 3840)
        source.jump(10)
        self.assertEqual(source.read(), b"")
        source.decoder = None

    async def test_jump_paused_cache(self):
        source = main.CachedAudio()
        self.addCleanup(source.cleanup)
        source.file.write(bytes(3840 + 2 * 192000) + b"y" * 3840)
        source.file.seek(0)
        voice = Mock(source=source)
        voice.is_playing.return_value = False
        voice.is_paused.return_value = True
        ctx = SimpleNamespace(voice_client=voice, send=AsyncMock())
        source.read()
        for seconds in (0, -1, 1, 1):
            await main.jump.callback(ctx, seconds)
        self.assertEqual(source.file.tell(), 3840)
        voice.resume.assert_not_called()
        self.assertEqual(voice.source.read(), b"y" * 3840)
        source.jump(20)
        self.assertEqual(source.read(), b"")

    def test_packet_counts(self):
        conn = main.LoggedConnection.__new__(main.LoggedConnection)
        with patch.object(main.VoiceConnectionState, "send_packet", side_effect=[None, OSError()]):
            conn.send_packet(b"test")
            with self.assertRaises(OSError), self.assertLogs("botify"):
                conn.send_packet(b"test")
        self.assertEqual((conn.sent, conn.failed), (1, 1))

    async def test_queue_held_until_ready(self):
        voice = Mock(wait_ready=AsyncMock(side_effect=[False, True]),
                     encryption_ready=Mock(return_value=False))
        voice.play.side_effect = lambda source, after: after(None)
        ctx = SimpleNamespace(guild=SimpleNamespace(id=123), voice_client=voice, send=AsyncMock())
        player = main.Player(ctx)
        try:
            player.add(None)
            await asyncio.sleep(0.05)
            self.assertEqual(player.pending, [None])
            voice.disconnect.assert_not_called()
            voice.play.assert_not_called()
            voice.encryption_ready.return_value = True
            async with asyncio.timeout(3):
                while not voice.play.called:
                    await asyncio.sleep(0.02)
            self.assertIsInstance(voice.play.call_args.args[0], main.TestTone)
        finally:
            player.task.cancel()
            await asyncio.gather(player.task, return_exceptions=True)

    def test_local_tone(self):
        tone = main.TestTone()
        encoder = main.discord.opus.Encoder()
        for _ in range(100):
            frame = tone.read()
            self.assertEqual(len(frame), 3840)
            self.assertTrue(any(frame))
            self.assertTrue(encoder.encode(frame, 960))
        self.assertEqual(tone.read(), b"")

    async def test_dave_waits_for_sending_key(self):
        state = main.LoggedConnection.__new__(main.LoggedConnection)
        state.voice_client = Mock()
        state.dave_pending_transitions = {}
        state.dave_downgraded = False
        state.dave_protocol_version = 1
        session = state.dave_session = Mock(ready=True, can_encrypt=False)
        session.execute_transition.side_effect = lambda tid: setattr(session, "can_encrypt", True) or True
        socket = main.LoggedSocket.__new__(main.LoggedSocket)
        socket._connection = state
        socket.send_transition_ready = AsyncMock()
        await socket.received_binary_message(bytes([0, 1, 30, 0, 25]) + b"welcome")
        session.process_welcome.assert_called_once_with(b"welcome")
        session.prepare_transition.assert_called_once_with(25, 1)
        socket.send_transition_ready.assert_awaited_once_with(25)
        self.assertFalse(state.can_encrypt)
        await state._execute_transition(25)
        session.execute_transition.assert_called_once_with(25)
        self.assertTrue(state.can_encrypt)

    async def test_handshake_log(self):
        socket = main.LoggedSocket.__new__(main.LoggedSocket)
        socket._connection = Mock(dave_session=None, can_encrypt=False)
        with self.assertLogs("botify", level="DEBUG") as logs:
            await socket.received_binary_message(bytes([0, 1, 25]) + b"private")
        self.assertIn("MLS_EXTERNAL_SENDER", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    def test_blocks_unready_audio(self):
        voice = Mock(encryption_ready=Mock(return_value=False))
        with self.assertRaises(main.VoiceNotReady):
            main.LoggedVoice.send_audio_packet(voice, bytes(3840))

    async def test_burst_and_clear(self):
        voice = Mock()
        contexts = [SimpleNamespace(guild=SimpleNamespace(id=91), voice_client=voice, channel=Mock(), author=Mock(id=1),
                                    send=AsyncMock()) for _ in range(3)]
        gate = asyncio.Event()
        async def delayed_search(*args, **kwargs):
            await gate.wait()
            return Mock(edit=AsyncMock())
        for ctx in contexts:
            ctx.send.side_effect = delayed_search
        with patch.object(main, "resolve") as resolve:
            await asyncio.gather(*(main.p.callback(contexts[i % 3], url=str(i)) for i in range(30)))
            player = main.players[91]
            try:
                self.assertEqual([x.query for x in player.pending], [str(i) for i in range(30)])
                self.assertEqual(sum(ctx.send.await_count for ctx in contexts), 1)
                player.pending.clear()
                player.changed()
                gate.set()
                await asyncio.sleep(0.02)
                resolve.assert_not_called()
                voice.play.assert_not_called()
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_clear_releases_prepared_audio(self):
        ctx = SimpleNamespace(guild=SimpleNamespace(id=93), voice_client=Mock(), send=AsyncMock())
        cached = main.CachedAudio()
        player = main.players[93] = main.Player(ctx)
        try:
            with patch.object(main, "preload", return_value=cached):
                player.active = True
                player.task.cancel()
                player.add(main.Request("a", ctx, main.Track("url", "title")))
                await player.download
                await main.clear.callback(ctx)
                await asyncio.sleep(0)
                self.assertTrue(cached.file.closed)
        finally:
            main.players.pop(93, None)
            player.worker.cancel()
            await asyncio.gather(player.task, player.worker, return_exceptions=True)
            cached.cleanup()

    async def test_shuffle_replaces_download_retries_failure_and_keeps_cache(self):
        ctx = SimpleNamespace(guild=SimpleNamespace(id=144), voice_client=Mock(), send=AsyncMock())
        player = main.players[144] = main.Player(ctx)
        started = asyncio.Event()
        attempts = []
        cache = Mock()

        async def download(page):
            attempts.append(page)
            if page == "first":
                started.set()
                await asyncio.Event().wait()
            return None if len(attempts) == 2 else cache

        with patch.object(main, "open_audio", return_value=Mock()), patch.object(main, "preload", download):
            try:
                for title in ("playing", "first", "last"):
                    player.add(main.Request(title, ctx, main.Track(title, title)))
                await asyncio.wait_for(started.wait(), 2)
                old = player.download
                with patch.object(main.random, "shuffle", side_effect=list.reverse):
                    await main.shuffle.callback(ctx)
                self.assertIsNone(await player.download)
                self.assertTrue(old.cancelled())
                with patch.object(main.random, "shuffle"):
                    await main.shuffle.callback(ctx)
                    self.assertIs(await player.download, cache)
                    await main.shuffle.callback(ctx)
                    self.assertIs(await player.download, cache)
                self.assertEqual(attempts, ["first", "last", "last"])
                ctx.voice_client.stop.assert_not_called()
            finally:
                await player.shutdown()

    async def test_shuffle_remove_clear_during_playback(self):
        voice = Mock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=94), voice_client=voice, send=AsyncMock())
        player = main.players[94] = main.Player(ctx)
        caches = [Mock(), Mock(), Mock()]
        with (
            patch.object(main, "open_audio", return_value=Mock()),
            patch.object(main, "preload", side_effect=caches) as preload,
        ):
            try:
                for name in ("playing", "first", "last"):
                    player.add(main.Request(name, ctx, main.Track(name, name)))
                async with asyncio.timeout(2):
                    while not player.active:
                        await asyncio.sleep(0.01)
                await player.download
                with patch.object(main.random, "shuffle", side_effect=list.reverse):
                    await main.shuffle.callback(ctx)
                await player.download
                self.assertEqual([x.title for x in player.pending], ["last", "first"])
                self.assertEqual(player.preparing.title, "last")
                await main.r.callback(ctx, 0)
                self.assertEqual(len(player.pending), 2)
                await main.r.callback(ctx, 1)
                await player.download
                self.assertEqual(player.preparing.title, "first")
                await main.clear.callback(ctx)
                await asyncio.sleep(0)
                self.assertEqual(player.pending, [])
                self.assertIsNone(player.download)
                self.assertEqual([c.args[0] for c in preload.await_args_list], ["first", "last", "first"])
                for cache in caches:
                    cache.cleanup.assert_called_once()
                self.assertEqual(player.current, "playing")
                voice.stop.assert_not_called()
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_back_history_and_shutdown(self):
        voice = Mock()
        voice._player = None
        ctx = SimpleNamespace(guild=SimpleNamespace(id=102), voice_client=voice, send=AsyncMock())
        player = main.players[102] = main.Player(ctx)
        voice.stop.side_effect = lambda: voice.play.call_args.kwargs["after"](None)
        async def wait_for_title(title):
            async with asyncio.timeout(2):
                while player.current != title:
                    await asyncio.sleep(0.005)
        with patch.object(main, "open_audio", return_value=Mock()), patch.object(main, "preload", side_effect=lambda page: Mock()):
            try:
                for name in "ABCDEFGH":
                    player.add(main.Request(name, ctx, main.Track(name, name)))
                await wait_for_title("A")
                for name in "BCDEFG":
                    await main.n.callback(ctx)
                    await wait_for_title(name)
                self.assertEqual([t.title for t in player.history], list("BCDEF"))
                self.assertIs(main.client.get_command("back"), main.b)
                for name in "FEDCB":
                    await main.b.callback(ctx)
                    await wait_for_title(name)
                await main.b.callback(ctx)
                self.assertEqual(player.current, "B")
                self.assertEqual([r.title for r in player.pending], list("CDEFGH"))
                await main.n.callback(ctx)
                await wait_for_title("C")
            finally:
                await player.shutdown()
            self.assertFalse(player.pending)
            self.assertFalse(player.history)
            self.assertTrue(player.worker.done())
            self.assertNotIn(102, main.players)

    async def test_shutdown_closes_preloaded_file(self):
        voice = Mock()
        voice._player = None
        ctx = SimpleNamespace(guild=SimpleNamespace(id=103), voice_client=voice, send=AsyncMock())
        player = main.players[103] = main.Player(ctx)
        cached = main.CachedAudio()
        cached.file.write(bytes(3840))
        with patch.object(main, "open_audio", return_value=Mock()), patch.object(main, "preload", return_value=cached):
            try:
                for name in ("current", "next"):
                    player.add(main.Request(name, ctx, main.Track(name, name)))
                async with asyncio.timeout(2):
                    while not player.download:
                        await asyncio.sleep(0.01)
                    await player.download
            finally:
                await player.shutdown()
        self.assertTrue(cached.file.closed)

    async def test_loop_counts_and_displays(self):
        source = main.CachedAudio()
        self.addCleanup(source.cleanup)
        source.file.write(b"x" * 3840)
        source.rewind()
        voice = Mock(source=source)
        ctx = SimpleNamespace(guild=SimpleNamespace(id=111), voice_client=voice, send=AsyncMock())
        player = SimpleNamespace(current="My Song", pending=[], selected=None)
        with patch.dict(main.players, {111: player}):
            await main.loop.callback(ctx, 2)
            await main.loop.callback(ctx, 1)
            ctx.send.assert_awaited_with("Added 1 more. Looping 3 times.")
            self.assertTrue(source.read())
            for remaining in (2, 1, 0):
                self.assertTrue(source.read())
                self.assertEqual(source.repeats, remaining)
                await main.q.callback(ctx)
                self.assertIn(f"{remaining} repeat", ctx.send.await_args.kwargs["embed"].fields[-2].value)
                await main.status.callback(ctx)
                self.assertIn(f"{remaining} repeat", ctx.send.await_args.kwargs["embed"].fields[-2].value)
            self.assertFalse(source.read())
            source.rewind()
            await main.loop.callback(ctx)
            ctx.send.assert_awaited_with("Looping My Song indefinitely.")
            for _ in range(10):
                self.assertTrue(source.read())
            await main.q.callback(ctx)
            self.assertIn("∞ loop", ctx.send.await_args.kwargs["embed"].fields[-2].value)
            await main.status.callback(ctx)
            self.assertEqual(ctx.send.await_args.kwargs["embed"].fields[-2].value, "∞ loop")
            await main.loop.callback(ctx, 0)
            self.assertFalse(source.read())

    async def test_partial_download_is_not_cached(self):
        source = main.BufferedAudio.__new__(main.BufferedAudio)
        main.SeekableAudio.__init__(source)
        source.first = bytes(3840)
        source.decoder = Mock(stdout=io.BytesIO(b""))
        source.decoder.wait.return_value = 0
        source.downloader = Mock()
        source.downloader.wait.return_value = 1
        with patch.object(main, "open_audio", return_value=source), self.assertLogs("botify", "WARNING"):
            self.assertIsNone(await main.preload("url"))
        self.assertTrue(source.decoder.stdout.closed)

    async def test_playback_failure_advances_even_if_warning_fails(self):
        for fail_send in (False, True):
            with self.subTest(fail_send=fail_send):
                voice = Mock()
                warnings = []
                async def send(message):
                    if "error occurred" in message:
                        warnings.append(message)
                        if fail_send:
                            raise OSError("Discord unavailable")
                ctx = SimpleNamespace(guild=SimpleNamespace(id=110), voice_client=voice, send=send)
                other = SimpleNamespace(guild=ctx.guild, voice_client=voice, send=AsyncMock())
                player = main.players[110] = main.Player(other)
                def play(source, after):
                    if voice.play.call_count == 1:
                        after(OSError("incomplete download"))
                voice.play.side_effect = play
                with (
                    patch.object(main, "open_audio", return_value=Mock()),
                    patch.object(main, "preload", return_value=Mock()),
                    self.assertLogs("botify", "WARNING"),
                ):
                    try:
                        player.add(main.Request("bad", ctx, main.Track("bad", "Bad")))
                        player.add(main.Request("good", other, main.Track("good", "Good")))
                        async with asyncio.timeout(2):
                            while player.current != "Good":
                                await asyncio.sleep(0.01)
                        self.assertEqual(warnings, ["An error occurred during this song's playback. Moving to the next song."])
                        self.assertFalse(player.task.done())
                    finally:
                        player.task.cancel()
                        await asyncio.gather(player.task, return_exceptions=True)

    def test_stream_loops_from_history(self):
        source = main.BufferedAudio.__new__(main.BufferedAudio)
        main.SeekableAudio.__init__(source)
        self.addCleanup(source.cleanup)
        source.first = b"a" * 3840
        source.decoder = Mock(stdout=io.BytesIO(b"b" * 3840))
        source.decoder.wait.return_value = 0
        source.downloader = Mock()
        source.downloader.poll.return_value = 0
        source.downloader.wait.return_value = 0
        source.repeats = 1
        self.assertEqual([source.read()[:1] for _ in range(5)], [b"a", b"b", b"a", b"b", b""])

    async def test_live_cards(self):
        source = main.CachedAudio()
        self.addCleanup(source.cleanup)
        source.file.write(bytes(3840))
        source.file.seek(0)
        voice = Mock(source=source)
        voice.is_paused.return_value = False
        ctx = SimpleNamespace(guild=SimpleNamespace(id=201), voice_client=voice, send=AsyncMock())
        track = main.Track("url", "Song", 125)
        player = SimpleNamespace(current="Song", selected=main.Request("song", ctx, track), pending=[])
        with patch.dict(main.players, {201: player}):
            for detailed in (True, False):
                source.position = 10
                voice.is_paused.return_value = False
                card = main.music_card(ctx, detailed)
                self.assertIn("1:55 left", card.fields[-2].value)
                message = AsyncMock()
                source.position = 70
                voice.is_paused.return_value = True
                with patch.object(asyncio, "sleep", side_effect=[None, None, asyncio.CancelledError]):
                    with self.assertRaises(asyncio.CancelledError):
                        await main.refresh_card(ctx, detailed, message, player, card)
                message.edit.assert_awaited_once()
                updated = message.edit.await_args.kwargs["embed"]
                self.assertIn("0:55 left", updated.fields[-2].value)
                self.assertEqual(updated.fields[-3].name, "Paused")

    def test_music_commands(self):
        expected = set("J L b back clear h help jump jump_back loop n next p p-next pause "
                       "play play-next print q queue r remove resume s shuffle status stop tone".split())
        self.assertEqual(set(main.client.all_commands), expected)

    def test_environment_token(self):
        with patch.dict(main.os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                main.load_token()
            main.os.environ["DISCORD_TOKEN"] = " example "
            self.assertEqual(main.load_token(), "example")

    async def test_aliases_and_help(self):
        commands = main.client.all_commands
        self.assertIs(commands["play"], commands["p"])
        self.assertIs(commands["queue"], commands["q"])
        self.assertIs(commands["remove"], commands["r"])
        self.assertIs(commands["stop"], commands["s"])
        self.assertIs(commands["next"], commands["n"])
        ctx = SimpleNamespace(send=AsyncMock())
        await main.h.callback(ctx)
        guide = ctx.send.await_args.args[0]
        for name in commands:
            self.assertEqual("-" + name in guide, name != "tone", name)

    async def test_next_preserves_queue_stop_clears_it(self):
        voice = Mock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=95), voice_client=voice, send=AsyncMock())
        player = main.players[95] = main.Player(ctx)
        voice.stop.side_effect = lambda: voice.play.call_args.kwargs["after"](None)
        with patch.object(main, "open_audio", return_value=Mock()), patch.object(main, "preload", return_value=Mock()):
            try:
                for name in ("one", "two", "three"):
                    player.add(main.Request(name, ctx, main.Track(name, name)))
                async with asyncio.timeout(2):
                    while player.current != "one":
                        await asyncio.sleep(0.01)
                    await main.n.callback(ctx)
                    while player.current != "two":
                        await asyncio.sleep(0.01)
                    self.assertEqual([x.title for x in player.pending], ["three"])
                    voice.is_playing.return_value = False
                    voice.is_paused.return_value = True
                    await main.s.callback(ctx)
                    while player.active:
                        await asyncio.sleep(0.01)
                self.assertFalse(player.pending)
                self.assertIsNone(player.download)
                self.assertEqual(voice.play.call_count, 2)
                voice.disconnect.assert_not_called()
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_back_follows_skipped_queue_positions(self):
        voice = Mock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=105), voice_client=voice, send=AsyncMock())
        player = main.players[105] = main.Player(ctx)
        voice.stop.side_effect = lambda: voice.play.call_args.kwargs["after"](None)

        async def wait_title(title):
            async with asyncio.timeout(2):
                while player.current != title:
                    await asyncio.sleep(0.01)

        with (
            patch.object(main, "open_audio", return_value=Mock()),
            patch.object(main, "preload", side_effect=lambda page: Mock()),
            patch.object(main, "resolve", side_effect=lambda q: (q, q)),
        ):
            try:
                player.add(main.Request("A", ctx, main.Track("A", "A")))
                await wait_title("A")
                for name in "BCDE":
                    track = None if name == "C" else main.Track(name, name)
                    player.add(main.Request(name, ctx, track))
                await main.n.callback(ctx, 3)
                await wait_title("D")
                for name in "CBA":
                    await main.b.callback(ctx)
                    await wait_title(name)
                self.assertEqual([item.title for item in player.pending], list("BCDE"))
                self.assertFalse(player.history)
            finally:
                await player.shutdown()

    async def test_numbered_jump_and_empty_queue(self):
        voice = Mock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=98), voice_client=voice, send=AsyncMock())
        player = main.players[98] = main.Player(ctx)
        voice.stop.side_effect = lambda: voice.play.call_args.kwargs["after"](None)
        gate = asyncio.Event()

        async def download(page):
            await gate.wait()
            return Mock()

        with patch.object(main, "open_audio", return_value=Mock()), patch.object(main, "preload", download):
            try:
                for name in ("current", "first", "second", "third"):
                    player.add(main.Request(name, ctx, main.Track("https://youtu.be/" + name, name)))
                async with asyncio.timeout(3):
                    while not player.active:
                        await asyncio.sleep(0.01)
                    for invalid in (0, -1, 4):
                        await main.n.callback(ctx, invalid)
                    voice.stop.assert_not_called()
                    self.assertEqual(len(player.pending), 3)
                    await main.n.callback(ctx, 3)
                    while ctx.send.await_args.args[0] != "Downloading [third](https://youtu.be/third)...":
                        await asyncio.sleep(0.01)
                    self.assertFalse(player.pending)
                    await main.n.callback(ctx)
                    voice.stop.assert_called_once()
                    gate.set()
                    while player.current != "third":
                        await asyncio.sleep(0.01)
                    ctx.send.return_value.edit.assert_any_await(
                        content="Playing [third](https://youtu.be/third)", suppress=False)
                    await main.n.callback(ctx)
                    ctx.send.assert_awaited_with("There are no more songs in the queue, go add some or use -pause or -stop to stop playing.")
                    voice.stop.assert_called_once()
                    self.assertEqual(voice.play.call_count, 2)
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_next_during_download(self):
        voice = Mock()
        voice.is_playing.return_value = voice.is_paused.return_value = False
        ctx = SimpleNamespace(guild=SimpleNamespace(id=99), voice_client=voice, send=AsyncMock())
        player = main.players[99] = main.Player(ctx)
        started = asyncio.Event()

        async def load(page):
            if page == "slow":
                started.set()
                await asyncio.Event().wait()
            return Mock()

        with patch.object(main, "open_audio", load):
            try:
                player.add(main.Request("slow", ctx, main.Track("slow", "Slow"), jumped=True))
                player.add(main.Request("next", ctx, main.Track("next", "Next")))
                async with asyncio.timeout(2):
                    await started.wait()
                    await main.n.callback(ctx)
                    while player.current != "Next":
                        await asyncio.sleep(0.01)
                ctx.send.return_value.edit.assert_any_await(content="Skipped [Slow](slow).", suppress=True)
                voice.play.assert_called_once()
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_stop_while_loading(self):
        voice = Mock()
        voice.is_playing.return_value = voice.is_paused.return_value = False
        ctx = SimpleNamespace(guild=SimpleNamespace(id=96), voice_client=voice, send=AsyncMock())
        player = main.players[96] = main.Player(ctx)
        started = asyncio.Event()
        async def load(page):
            started.set()
            await asyncio.Event().wait()
        try:
            with patch.object(main, "open_audio", load):
                player.add(main.Request("one", ctx, main.Track("url", "one")))
                await asyncio.wait_for(started.wait(), 2)
                await main.s.callback(ctx)
                await asyncio.sleep(0.02)
                self.assertIsNone(player.playback)
                self.assertFalse(player.task.done())
                voice.play.assert_not_called()
        finally:
            player.task.cancel()
            await asyncio.gather(player.task, return_exceptions=True)

    async def test_farewell_once(self):
        member = SimpleNamespace(guild=SimpleNamespace(id=97))
        channel = AsyncMock()
        before = SimpleNamespace(channel=Mock())
        after = SimpleNamespace(channel=None)
        with patch.object(main, "client", SimpleNamespace(user=member)):
            main.voice_text_channels[97] = channel
            await main.on_voice_state_update(member, before, after)
            await main.on_voice_state_update(member, before, after)
            channel.send.assert_awaited_once_with("No one wanted me so I left")

    async def test_loop_tip_once_per_streak(self):
        voice = Mock()
        ctx = SimpleNamespace(guild=SimpleNamespace(id=107), voice_client=voice, channel=Mock(),
                              send=AsyncMock(), author=SimpleNamespace(id=123, mention="<@123>"))
        def resolve(query):
            page = "https://youtu.be/video" if query == "short" else "https://youtube.com/watch?v=" + query
            return page, "Test song"
        with (
            patch.object(main, "resolve", resolve),
            patch.object(main, "open_audio", return_value=Mock()),
            patch.object(main, "preload", return_value=Mock()),
        ):
            for query in ("video", "short", "video&t=5", "video", "other", "video", "video"):
                await main.p.callback(ctx, url=query)
            other = SimpleNamespace(**vars(ctx))
            other.author = SimpleNamespace(id=456, mention="<@456>")
            for _ in range(3):
                await main.p.callback(other, url="video")
            player = main.players[107]
            try:
                async with asyncio.timeout(3):
                    while not player.active or any(not x.track for x in player.pending):
                        await asyncio.sleep(0.01)
                tips = [c for c in ctx.send.await_args_list if "allowed_mentions" in c.kwargs]
                self.assertEqual(len(tips), 2)
                for tip, user in zip(tips, [123, 456]):
                    self.assertIn(f"<@{user}>", tip.args[0])
                    self.assertIn("-loop", tip.args[0])
                    self.assertEqual(tip.kwargs["allowed_mentions"].to_dict(), {"parse": [], "users": [user]})
                self.assertEqual(len(player.pending), 9)
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)

    async def test_queue(self):
        played = []
        callbacks = []
        def play(source, after):
            played.append(source)
            callbacks.append(after)

        ctx = SimpleNamespace(guild=SimpleNamespace(id=42), send=AsyncMock(), channel=Mock(), author=Mock(id=1),
                              voice_client=SimpleNamespace(is_connected=lambda: True, play=play,
                                  is_playing=lambda: True, is_paused=lambda: False, source=None,
                                  channel=None, wait_ready=AsyncMock(return_value=True),
                                  encryption_ready=lambda: True))
        with patch.object(main, "resolve", lambda query: ("https://www.youtube.com/watch?v=" + query, "Video " + query)), \
                patch.object(main, "preload", side_effect=lambda page: Mock(page=page)) as preload, \
                patch.object(main, "open_audio", side_effect=lambda page: page) as stream:
            await main.p.callback(ctx, url="one")
            player = main.players[42]
            try:
                async with asyncio.timeout(3):
                    while not callbacks:
                        await asyncio.sleep(0.01)
                self.assertEqual(ctx.send.return_value.edit.await_count, 1)
                for query in ("two", "three"):
                    await main.p.callback(ctx, url=query)
                async with asyncio.timeout(3):
                    while not callbacks or not all(x.track for x in player.pending) or not preload.await_count:
                        await asyncio.sleep(0.01)
                await main.q.callback(ctx)
                self.assertEqual(ctx.send.await_args.kwargs["embed"].fields[-1].value,
                                 "1. Video two\n2. Video three")
                ctx.send.return_value.edit.assert_any_await(
                    content="Already playing song, added [Video two](https://www.youtube.com/watch?v=two) to queue.",
                    suppress=False)
                await main.r.callback(ctx, 1)
                ctx.send.assert_any_await("Removed Video two")
                async with asyncio.timeout(3):
                    while preload.await_count < 2:
                        await asyncio.sleep(0.01)
                callbacks[0](None)
                async with asyncio.timeout(3):
                    while len(played) < 2:
                        await asyncio.sleep(0.01)
                self.assertEqual(played[0], "https://www.youtube.com/watch?v=one")
                self.assertEqual(played[1].page, "https://www.youtube.com/watch?v=three")
                stream.assert_awaited_once()
                ctx.send.assert_any_await('Searching for "one" and adding to queue...', suppress_embeds=True)
                ctx.send.return_value.edit.assert_any_await(
                    content="Playing [Video one](https://www.youtube.com/watch?v=one)", suppress=False)
                ctx.send.assert_any_await("Playing [Video three](https://www.youtube.com/watch?v=three)")
            finally:
                player.task.cancel()
                await asyncio.gather(player.task, return_exceptions=True)
            self.assertNotIn(42, main.players)
