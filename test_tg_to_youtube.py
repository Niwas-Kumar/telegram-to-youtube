"""Offline tests: python test_tg_to_youtube.py

Telegram and YouTube are simulated and every network connection is blocked.
The real Telethon and YouTube libraries are used. FFmpeg tests are
skipped when FFmpeg is missing.
"""
import asyncio
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import types
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httplib2
from googleapiclient.discovery import build as real_build
from telethon import TelegramClient, errors, functions, types as tl
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

import tg_to_youtube as t


def only_this_computer(original):
    def guarded(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "localhost"):
            raise AssertionError(f"a test tried to connect to {host}")
        return original(address, *args, **kwargs)
    return guarded


socket.create_connection = only_this_computer(socket.create_connection)
socket.getaddrinfo = only_this_computer(socket.getaddrinfo)
t.logging.disable(t.logging.CRITICAL)


class FakeFile:
    def __init__(self, media_id, data, name, mime):
        self.media = types.SimpleNamespace(id=media_id)
        self.size, self.name, self.mime_type = len(data), name, mime
        self.ext, self.duration, self.width, self.height = ".mp4", 30, 720, 1280


class FakeMessage:
    def __init__(self, id, text="", name=None, mime="video/mp4", media_id=None, album=None,
                 video=True, data=b"x" * 600_000, has_file=True):
        self.id, self.message, self.grouped_id, self.data = id, text, album, data
        self.date = datetime.now(t.IST)
        self.file = FakeFile(media_id or id * 1000, data, name, mime) if has_file else None
        self.video = video if has_file else None
        self.web_preview = self.gif = self.sticker = None

    async def download_media(self, file, progress_callback):
        Path(file).write_bytes(self.data)
        progress_callback(len(self.data), len(self.data))
        return file


class FakeTelegram:
    def __init__(self, *messages):
        self.messages = {m.id: m for m in messages}
        self.saved, self.sent = {}, 0  # "Saved Messages"

    async def send_file(self, entity, file, **kwargs):
        assert entity == "me"
        self.sent += 1
        data = file.read()

        async def download_media(file):
            return data
        self.saved[self.sent] = types.SimpleNamespace(
            id=self.sent, file=types.SimpleNamespace(name=file.name), download_media=download_media)
        return self.saved[self.sent]

    async def delete_messages(self, entity, ids):
        assert entity == "me"
        for id in ids:
            del self.saved[id]

    async def iter_messages(self, entity, limit=None, min_id=0, reverse=False, search=None):
        if entity == "me":
            for m in reversed([] if search else list(self.saved.values())):  # the search lags behind
                yield m
            return
        found = sorted((m for m in self.messages.values() if m.id > min_id),
                       key=lambda m: m.id, reverse=not reverse)
        for m in found[:limit]:
            yield m

    async def get_messages(self, entity, ids):
        return self.messages.get(ids)


class FakeYouTube:
    """Follows YouTube's resumable upload protocol, with failures on request."""

    def __init__(self):
        self.sessions, self.videos, self.fail, self.thumbnails = {}, [], [], {}

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        if "/thumbnails/set" in uri:
            if self.fail and self.fail[0][0] == "thumbnail":
                return self.act(self.fail.pop(0))
            self.thumbnails[uri.split("videoId=")[1].split("&")[0]] = body
            return self.reply(200)
        if "session=" not in uri:
            step = self.fail.pop(0) if self.fail and self.fail[0][0] == "start" else None
            if step:
                return self.act(step)
            sid = f"https://upload.invalid/?session={len(self.sessions)}"
            self.sessions[sid] = {"data": b"", "meta": json.loads(body), "id": None,
                                  "size": int(headers["x-upload-content-length"])}
            return self.reply(200, location=sid)
        session = self.sessions[uri]
        asking = headers["content-range"].startswith("bytes */")
        if asking and self.fail and self.fail[0][0] == "ask":
            return self.act(self.fail.pop(0))
        if not asking:
            step = self.fail.pop(0) if self.fail and self.fail[0][0] == "chunk" else None
            data = body.read() if hasattr(body, "read") else body
            if step and step[1] != "lost reply":
                return self.act(step)
            start = int(headers["content-range"].split()[1].split("-")[0])
            assert start == len(session["data"]), "wrong bytes were sent"
            session["data"] += data
        if len(session["data"]) == session["size"]:
            if not session["id"]:
                session["id"] = f"vid{len(self.videos)}"
                self.videos.append(session)
            if not asking and step:
                raise ConnectionResetError("reply lost")
            return self.reply(200, {"id": session["id"], "status": session["meta"]["status"]})
        if session["data"]:
            return self.reply(308, range=f"bytes=0-{len(session['data']) - 1}")
        return self.reply(308)

    def act(self, step):
        if isinstance(step[1], BaseException):
            raise step[1]
        code, reason = step[1]
        return self.reply(code, {"error": {"message": reason, "errors": [{"reason": reason}]}})

    @staticmethod
    def reply(code, content=None, **headers):
        return httplib2.Response({"status": str(code), **headers}), json.dumps(content or {}).encode()

    def close(self):
        pass


def no_texts(key=None, path=None, duration=None, caption=None):
    """Google AI found no other channel and wrote nothing."""
    return {"channels": [], "title": "", "description": "", "hashtags": []}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = os.getcwd()
        self.dir = tempfile.mkdtemp()
        os.chdir(self.dir)
        t.DOWNLOADS.mkdir()
        self.yt = FakeYouTube()
        real_sleep = asyncio.sleep
        for patch in (
            mock.patch.object(t, "build", lambda *a, **k: real_build("youtube", "v3", http=self.yt)),
            mock.patch.object(t, "probe", lambda path: {}),
            mock.patch.object(t, "save_thumbnail", lambda path: None),
            mock.patch.object(t, "ask_ai", no_texts),
            mock.patch.object(t, "reshape", lambda path, size: path),
            mock.patch.object(t, "make_thumbnail", lambda path, moment, vertical, text:
                              path.with_suffix(".jpg").write_bytes(text.encode())),
            mock.patch.object(t.asyncio, "sleep", lambda s: real_sleep(0)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        os.chdir(self.home)
        shutil.rmtree(self.dir)

    def app(self, *messages):
        app = t.App("grp", None, FakeTelegram(*messages), "k")
        return app

    async def filled(self, *messages):
        app = self.app(*messages)
        await app.scan()
        for item in app.with_status("queued"):
            await app.download(item)
        await self.prepared(app)
        return app

    async def prepared(self, app):
        while item := app.to_prepare():
            await app.prepare(item)


class QueueTests(Base):
    async def test_detects_videos_and_documents_only(self):
        gif, link = FakeMessage(5), FakeMessage(6)
        gif.gif = link.web_preview = True
        app = self.app(
            FakeMessage(1, "normal"),
            FakeMessage(2, "document", "clip.mp4", "video/mp4", video=False),
            FakeMessage(3, "no type", "clip.MKV", "application/octet-stream", video=False),
            FakeMessage(4, "pdf", "notes.pdf", "application/pdf", video=False),
            gif, link, FakeMessage(7, "text only", has_file=False))
        await app.scan()
        self.assertEqual([v["message_id"] for v in app.queue], [1, 2, 3])
        self.assertEqual(app.last_id, 7)

    async def test_finds_everything_missed_while_off(self):
        app = self.app(FakeMessage(1, "first"))
        await app.scan()
        again = self.app(*[FakeMessage(i, f"v{i}") for i in range(1, 251)])
        await again.scan()
        self.assertEqual(len(again.queue), 250)

    async def test_repeats_are_ignored_but_a_deleted_post_can_be_resent(self):
        app = self.app(FakeMessage(1, "a", media_id=9), FakeMessage(2, "a", media_id=9))
        await app.scan()
        await app.scan()
        self.assertEqual(len(app.queue), 1)
        app.set_aside(app.queue[0], "cancelled", "deleted")
        app.tg.messages[3] = FakeMessage(3, "better", media_id=9)
        await app.scan()
        self.assertEqual(app.queue[-1]["message_id"], 3)

    async def test_old_history_format_is_respected(self):
        t.UPLOADED.write_text('["grp:1"]')
        app = self.app(FakeMessage(1, "old"), FakeMessage(2, "new"))
        await app.scan()
        self.assertEqual([v["message_id"] for v in app.queue], [2])

    async def test_damaged_history_stops_the_script(self):
        t.UPLOADED.write_text('{"grp:1": ')
        with self.assertRaises(SystemExit):
            self.app()

    async def test_album_shares_caption(self):
        app = self.app(FakeMessage(1, "Holi party", album=5), FakeMessage(2, album=5))
        await app.scan()
        self.assertEqual([t.make_text(v)[0] for v in app.queue], ["Holi party", "Holi party (2)"])

    async def test_incomplete_download_is_not_accepted(self):
        app = self.app(FakeMessage(1, "a"))
        await app.scan()
        app.tg.messages[1].file.size += 1
        with self.assertRaises(RuntimeError):
            await app.download(app.queue[0])
        self.assertEqual(app.queue[0]["status"], "queued")


class SlotTests(Base):
    def at(self, hour, minute=0, day=1):
        return datetime(2026, 1, day, hour, minute, tzinfo=t.IST)

    async def test_slot_times(self):
        app = self.app()
        for hour, minute, expected in [(0, 0, "00:00"), (3, 0, None), (5, 59, None), (6, 0, "06:00"),
                                       (9, 59, "09:00"), (10, 0, None), (21, 30, "21:00")]:
            due = app.due_slot(self.at(hour, minute))
            self.assertEqual(due and due[1], expected, (hour, minute))

    async def test_two_days_give_seven_uploads_each(self):
        app = await self.filled(*[FakeMessage(i, f"Title {i}") for i in range(1, 21)])
        now = self.at(0)
        while now < self.at(0, day=3):
            due = app.due_slot(now)
            if due:
                await app.run_slot(*due)
            now += timedelta(minutes=5)
        self.assertEqual(app.uploads_on("2026-01-01"), 7)
        self.assertEqual(app.uploads_on("2026-01-02"), 7)
        self.assertEqual([v["meta"]["snippet"]["title"] for v in self.yt.videos],
                         [f"Title {i}" for i in range(1, 15)])
        self.assertEqual(len(app.queue), 6)
        saved = json.loads(t.DAILY.read_text(encoding="utf-8"))
        self.assertEqual(saved["2026-01-01"]["count"], 7)

    async def test_daily_limit_and_used_slot_survive_restart(self):
        app = await self.filled(FakeMessage(1, "a"), FakeMessage(2, "b"))
        await app.run_slot("2026-01-01", "06:00")
        t.DAILY.unlink()  # even without this file the history is enough
        self.assertIsNone(self.app().due_slot(self.at(6, 10)))
        with mock.patch.object(t, "MAX_PER_DAY", 1):
            self.assertIsNone(self.app().due_slot(self.at(9)))

    async def test_empty_queue_skips_slot(self):
        app = await self.filled()
        self.assertTrue(await app.run_slot("2026-01-01", "06:00"))
        self.assertIsNone(app.due_slot(self.at(6, 10)))
        self.assertEqual(self.yt.videos, [])


class UploadTests(Base):
    async def slot(self, app, slot="06:00"):
        return await app.run_slot("2026-01-01", slot)

    async def test_success_records_then_deletes(self):
        app = await self.filled(FakeMessage(1, "Hello world"))
        path = Path(app.queue[0]["path"])
        self.assertTrue(await self.slot(app))
        self.assertFalse(path.exists())
        self.assertEqual(self.app().queue, [])
        self.assertIn("grp:1", json.loads(t.UPLOADED.read_text(encoding="utf-8")))
        self.assertEqual(self.yt.videos[0]["data"], b"x" * 600_000)
        self.assertEqual(self.yt.videos[0]["meta"]["snippet"]["categoryId"], "25")  # News & Politics

    async def test_videos_are_public_and_a_locked_one_is_reported(self):
        app = await self.filled(FakeMessage(1, "One"), FakeMessage(2, "Two"))
        await self.slot(app)
        self.assertEqual(self.yt.videos[0]["meta"]["status"]["privacyStatus"], "public")
        self.assertNotIn("Privacy", app.problems)
        app.record(app.queue[0], "2026-01-01", "09:00", "Two", {"id": "x", "status": {"privacyStatus": "private"}})
        self.assertIn("audit", app.dashboard_state()["problems"]["Privacy"])

    async def test_recovers_from_server_and_network_errors(self):
        app = await self.filled(FakeMessage(1, "a", data=os.urandom(900_000)))
        self.yt.fail = [("start", (503, "backendError")), ("chunk", (500, "x")),
                        ("chunk", ConnectionResetError()), ("chunk", (503, "x"))]
        self.assertTrue(await self.slot(app))
        self.assertEqual(self.yt.videos[0]["data"], app.tg.messages[1].data)

    async def test_no_internet_keeps_the_slot_open(self):
        app = await self.filled(FakeMessage(1, "a"))
        self.yt.fail = [("start", httplib2.ServerNotFoundError())] * 5
        self.assertFalse(await self.slot(app))
        self.assertTrue(Path(app.queue[0]["path"]).exists())
        self.assertTrue(await self.slot(app))
        self.assertEqual(len(self.yt.videos), 1)

    async def test_crash_after_youtube_finished_does_not_upload_twice(self):
        class PowerCut(BaseException):
            pass

        app = await self.filled(FakeMessage(1, "a"))
        original, on_disk = self.yt.request, []

        def cut_power(*args, **kwargs):
            result = original(*args, **kwargs)
            if self.yt.videos:
                on_disk.append(t.PENDING.read_bytes())
                raise PowerCut
            return result

        with mock.patch.object(self.yt, "request", cut_power):
            with self.assertRaises(PowerCut):
                await self.slot(app)
        t.PENDING.write_bytes(on_disk[0])  # exactly what was saved at that moment
        restarted = self.app(FakeMessage(1, "a"))
        self.assertNotIn("grp:1", restarted.uploaded)
        self.assertTrue(await self.slot(restarted))
        self.assertEqual(len(self.yt.videos), 1)
        self.assertIn("grp:1", restarted.uploaded)

    async def test_lost_reply_does_not_upload_twice(self):
        app = await self.filled(FakeMessage(1, "a", data=b"y" * 1000))
        self.yt.fail = [("chunk", "lost reply")]
        self.assertTrue(await self.slot(app))
        self.assertEqual(len(self.yt.videos), 1)

    async def test_quota_keeps_video_for_next_slot(self):
        app = await self.filled(FakeMessage(1, "a"))
        self.yt.fail = [("start", (403, "quotaExceeded"))]
        self.assertTrue(await self.slot(app))
        self.assertEqual(app.queue[0]["status"], "downloaded")
        self.assertTrue(await self.slot(app, "09:00"))
        self.assertEqual(len(self.yt.videos), 1)

    async def test_rejected_video_gives_its_slot_to_the_next(self):
        app = await self.filled(FakeMessage(1, "bad"), FakeMessage(2, "good"))
        self.yt.fail = [("start", (400, "invalidDescription"))]
        self.assertTrue(await self.slot(app))
        self.assertEqual([v["status"] for v in app.queue], ["failed"])
        self.assertIn("grp:2", app.uploaded)

    async def test_wrong_setting_does_not_burn_the_queue(self):
        app = await self.filled(*[FakeMessage(i, "a") for i in range(1, 8)])
        self.yt.fail = [("start", (400, "invalidCategoryId"))] * 7
        self.assertTrue(await self.slot(app))
        self.assertEqual(len(app.with_status("downloaded")), 4)

    async def test_edited_caption_is_used_and_deleted_post_is_cancelled(self):
        app = await self.filled(FakeMessage(1, "old"), FakeMessage(2, "gone"), FakeMessage(3, "third"))
        app.tg.messages[1].message = "New title"
        del app.tg.messages[2]
        await self.slot(app)  # the new caption must be checked first, so another video goes now
        self.assertEqual([v["message_id"] for v in app.with_status("cancelled")], [2])
        await self.prepared(app)
        await self.slot(app, "09:00")
        self.assertEqual([v["meta"]["snippet"]["title"] for v in self.yt.videos], ["third", "New title"])

    async def test_thumbnail_is_sent_and_a_problem_never_harms_the_upload(self):
        app = await self.filled(FakeMessage(1, "First"), FakeMessage(2, "Second"), FakeMessage(3, "Third"))
        app.dashboard_action("title", "grp:1", "Typed title")  # the thumbnail follows the title
        self.yt.fail = [("thumbnail", (503, "busy"))]
        await self.slot(app)
        self.assertIn(b"Typed title", self.yt.thumbnails["vid0"])
        self.yt.fail = [("thumbnail", (403, "forbidden"))]
        self.assertTrue(await self.slot(app, "09:00"))
        self.assertIn("youtube.com/verify", app.problems["Thumbnail"])
        self.assertEqual(len(app.uploaded), 2)
        await self.slot(app, "12:00")
        self.assertNotIn("Thumbnail", app.problems)
        self.assertEqual(list(t.DOWNLOADS.iterdir()), [])


class RuleTests(Base):
    """Which videos may be published, and in which shape."""

    @staticmethod
    def lasting(message, seconds, width=720, height=1280):
        message.file.duration, message.file.width, message.file.height = seconds, width, height
        return message

    async def test_videos_under_20_seconds_are_never_published(self):
        app = self.app(*[self.lasting(FakeMessage(i, f"v{i}"), s) for i, s in enumerate([5, 19, 20, 0], 1)])
        await app.scan()
        self.assertEqual([v["status"] for v in app.queue], ["skipped", "skipped", "queued", "queued"])
        # Files sent as documents tell their length only after the download.
        with mock.patch.object(t, "probe", lambda path: {"duration": 7.0}):
            await app.download(app.queue[3])
        self.assertEqual(app.queue[3]["status"], "skipped")
        self.assertEqual(list(t.DOWNLOADS.iterdir()), [])
        state = app.dashboard_state()
        self.assertEqual((state["too_short"], state["aside"], len(state["queue"])), (3, [], 1))
        await app.scan()
        self.assertEqual(len(app.queue), 4)

    async def test_old_queue_follows_the_new_rules(self):
        app = await self.filled(FakeMessage(1, "a"), FakeMessage(2, "b"))
        app.queue[0]["duration"] = 4.9
        app.save_queue()
        again = self.app(*app.tg.messages.values())
        again.skip_short()
        self.assertEqual([v["status"] for v in again.queue], ["skipped", "downloaded"])
        self.assertFalse(Path("downloads/1.mp4").exists())

    async def test_unknown_length_is_not_published(self):
        app = await self.filled(self.lasting(FakeMessage(1, "a"), 0))
        self.assertEqual(app.queue[0]["status"], "failed")

    async def test_other_channels_are_skipped_unless_the_user_decides_otherwise(self):
        def ask(key, path, duration, caption):
            return {**no_texts(), "channels": ["News 24"] if path.stem == "1" else []}

        with mock.patch.object(t, "ask_ai", ask):
            app = await self.filled(FakeMessage(1, "a"), FakeMessage(2, "b"))
        self.assertEqual([v["status"] for v in app.queue], ["skipped", "downloaded"])
        self.assertFalse(Path("downloads/1.mp4").exists())
        aside = app.dashboard_state()["aside"][0]
        self.assertIn("News 24", aside["error"])
        self.assertTrue(aside["skipped"])
        await app.run_slot("2026-01-01", "06:00")
        self.assertEqual(list(app.uploaded), ["grp:2"])
        self.assertIsNone(app.dashboard_action("restore", "grp:1"))
        await app.download(app.queue[0])
        await self.prepared(app)
        await app.run_slot("2026-01-01", "09:00")
        self.assertIn("grp:1", app.uploaded)

    async def test_a_video_removed_by_hand_is_checked_again_when_put_back(self):
        app = await self.filled(FakeMessage(1, "a"))
        app.dashboard_action("remove", "grp:1")
        app.dashboard_action("restore", "grp:1")
        self.assertFalse(app.queue[0]["approved"])

    async def test_nothing_is_uploaded_without_the_check(self):
        def busy(*args):
            raise t.AiUnavailable("429")

        app = self.app(FakeMessage(1, "a"))
        await app.scan()
        await app.download(app.queue[0])
        self.assertFalse(await app.run_slot("2026-01-01", "06:00"))
        with mock.patch.object(t, "ask_ai", busy), self.assertRaises(t.AiUnavailable):
            await app.prepare(app.to_prepare())
        self.assertFalse(await app.run_slot("2026-01-01", "06:00"))
        app.ai_key = ""
        self.assertIsNone(app.to_prepare())
        self.assertFalse(await app.run_slot("2026-01-01", "06:00"))
        self.assertEqual(self.yt.sessions, {})
        app.ai_key = "k"
        await self.prepared(app)
        self.assertTrue(await app.run_slot("2026-01-01", "06:00"))

    async def test_a_video_google_cannot_check_is_set_aside(self):
        with mock.patch.object(t, "ask_ai", mock.Mock(side_effect=RuntimeError("no answer"))) as ask:
            app = await self.filled(FakeMessage(1, "Real words"))
            self.assertEqual(ask.call_count, t.MAX_ATTEMPTS)
            self.assertEqual(app.queue[0]["status"], "skipped")
            app.dashboard_action("restore", "grp:1")  # publish anyway, even without Google's help
            await app.download(app.queue[0])
            await self.prepared(app)
        await app.run_slot("2026-01-01", "06:00")
        self.assertEqual(self.yt.videos[0]["meta"]["snippet"]["title"], "Real words")

    async def test_shape_follows_length(self):
        for seconds, width, height, expected in [
                (20, 720, 1280, None), (60, 1280, 720, (1080, 1920)), (130, 1920, 1080, (1080, 1920)),
                (60, 720, 720, None), (131, 1920, 1080, None), (150, 720, 1280, (1920, 1080)),
                (150, 720, 720, (1920, 1080)), (400, 720, 1280, None)]:
            shape = t.new_shape({"duration": seconds, "width": width, "height": height})
            self.assertEqual(shape, expected, (seconds, width, height))
        app = await self.filled(self.lasting(FakeMessage(1, "a"), 60, 1280, 720))
        self.assertEqual((app.queue[0]["width"], app.queue[0]["height"]), (1080, 1920))
        self.assertIsNone(t.new_shape(app.queue[0]))
        await app.run_slot("2026-01-01", "06:00")
        self.assertIn("#Shorts", self.yt.videos[0]["meta"]["snippet"]["description"])

    async def test_failed_conversion_is_set_aside_not_uploaded(self):
        with mock.patch.object(t, "reshape", mock.Mock(side_effect=RuntimeError("bad"))):
            app = self.app(self.lasting(FakeMessage(1, "a"), 60, 1280, 720))
            await app.scan()
            await app.download(app.queue[0])
            loop = asyncio.create_task(app.prepare_loop())
            async with asyncio.timeout(15):
                while not app.with_status("failed"):
                    await asyncio.sleep(0)
            loop.cancel()

    def test_names_of_other_channels(self):
        found = [{"name": n, "where": w} for n, w in [
            ("ANEWS BIHAR", "microphone"), ("Jan  Suraaj Official", "picture"), ("जन सुराज", "picture"),
            ("Live Cities", "picture"), ("", "picture"), ("Live Cities", "speech")]]
        self.assertEqual(t.other_channels(found), ["ANEWS BIHAR", "Live Cities", "unknown channel"])
        for own in ("BaatBiharKii", "Baat Bihar Ki", "बात बिहार की"):
            self.assertEqual(t.other_channels([{"name": own, "where": "picture"}]), [])
        with mock.patch.object(t, "SKIP_MICROPHONE_LOGOS", False):
            self.assertEqual(t.other_channels(found), ["Live Cities", "unknown channel"])


class PowerCut(BaseException):
    pass


class FreeRenderTests(Base):
    """A server without a disk: every restart begins with the exported files."""

    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(t, "NO_DISK", True),):
            patch.start()
            self.addCleanup(patch.stop)

    async def restarted(self, tg, exported=None):
        """The same Telegram account, but all files are as they were on the first day."""
        for file in list(Path(".").glob("*.json")) + list(t.DOWNLOADS.iterdir()):
            file.unlink()
        app = t.App("grp", None, tg, "k")
        await app.restore_history(exported)
        return app

    async def first(self, *messages):
        app = await self.filled(*messages)
        await app.save_history()
        return app

    async def test_history_queue_and_choices_survive_a_restart(self):
        app = await self.first(*[FakeMessage(i, f"Title {i}") for i in (1, 2, 3)])
        app.dashboard_action("remove", "grp:2")
        await app.run_slot("2026-01-01", "06:00")
        await app.save_history()
        self.assertEqual(len(app.tg.saved), 1)  # only the newest copy stays
        sent = app.tg.sent
        await app.save_history()
        self.assertEqual(app.tg.sent, sent)  # nothing new, nothing sent
        app = await self.restarted(app.tg)
        self.assertEqual(list(app.uploaded), ["grp:1"])
        self.assertEqual([(v["message_id"], v["status"], v["path"]) for v in app.queue],
                         [(2, "cancelled", None), (3, "queued", None)])
        self.assertIsNone(app.due_slot(datetime(2026, 1, 1, 6, 10, tzinfo=t.IST)))
        await app.scan()
        self.assertEqual(len(app.queue), 2)

    async def cut_power_while_uploading(self, app, finished):
        original = self.yt.request

        def request(*args, **kwargs):
            result = original(*args, **kwargs)
            if self.yt.videos if finished else self.yt.sessions and list(self.yt.sessions.values())[0]["data"]:
                if finished or len(app.tg.saved) and "upload.invalid" in str(app.queue[0]["session_uri"]):
                    raise PowerCut
            return result

        with mock.patch.object(self.yt, "request", request), self.assertRaises(PowerCut):
            await app.run_slot("2026-01-01", "06:00")

    async def upload_loop_until(self, app, done):
        with mock.patch.object(app, "due_slot", lambda now: None):
            loop = asyncio.create_task(app.upload_loop())
            async with asyncio.timeout(15):
                while not done():
                    await asyncio.sleep(0)
            loop.cancel()

    async def test_restart_after_youtube_had_everything_does_not_upload_twice(self):
        app = await self.first(FakeMessage(1, "a"))
        await self.cut_power_while_uploading(app, finished=True)
        app = await self.restarted(app.tg)
        self.assertEqual(app.uploaded, {})
        self.assertIsNone(app.next_download())  # not before YouTube has answered
        self.yt.fail = [("ask", (503, "busy")), ("ask", ConnectionResetError())]
        await self.upload_loop_until(app, lambda: app.uploaded)
        self.assertEqual((len(self.yt.videos), app.queue), (1, []))
        self.assertEqual(app.uploaded["grp:1"]["slot"], "06:00")
        self.assertEqual(app.uploaded["grp:1"]["video_id"], "vid0")

    async def test_restart_in_the_middle_of_an_upload_starts_it_again(self):
        app = await self.first(FakeMessage(1, "a"))
        await self.cut_power_while_uploading(app, finished=False)
        app = await self.restarted(app.tg)
        await self.upload_loop_until(app, lambda: not app.queue[0]["session_uri"])
        self.assertEqual(self.yt.videos, [])
        await app.download(app.next_download())
        await self.prepared(app)
        self.assertTrue(await app.run_slot("2026-01-01", "09:00"))
        self.assertEqual(len(self.yt.videos), 1)

    async def test_no_upload_can_finish_while_the_history_cannot_be_saved(self):
        app = await self.first(FakeMessage(1, "a"))
        with mock.patch.object(app.tg, "send_file", mock.AsyncMock(side_effect=ConnectionError)):
            self.assertFalse(await app.run_slot("2026-01-01", "06:00"))
            self.assertFalse(await app.run_slot("2026-01-01", "06:00"))
        self.assertEqual(self.yt.videos, [])
        self.assertTrue(await app.run_slot("2026-01-01", "06:00"))
        self.assertEqual(len(self.yt.videos), 1)

    async def test_a_lost_history_stops_the_app(self):
        app = await self.first(FakeMessage(1, "a"))
        app.tg.saved.clear()
        long_ago = (datetime.now(t.IST) - timedelta(days=4)).isoformat()
        with self.assertRaisesRegex(SystemExit, "not found"):
            await self.restarted(app.tg, long_ago)
        await self.restarted(app.tg, datetime.now(t.IST).isoformat())  # right after the export it is normal

    async def test_a_new_export_never_forgets_uploads(self):
        app = await self.first(FakeMessage(1, "a"), FakeMessage(2, "b"))
        await app.run_slot("2026-01-01", "06:00")
        await app.save_history()
        for file in Path(".").glob("*.json"):
            file.unlink()
        t.save_json(t.UPLOADED, {"grp:9": {}})
        t.save_json(t.PENDING, {"last_message_id": 1, "videos": [{**app.queue[0], "key": "grp:1"}, app.queue[0]]})
        app = t.App("grp", None, app.tg, "k")
        await app.restore_history((datetime.now(t.IST) + timedelta(minutes=1)).isoformat())
        self.assertEqual(set(app.uploaded), {"grp:1", "grp:9"})
        self.assertEqual([v["key"] for v in app.queue], ["grp:2"])

    async def test_reading_waits_for_telegram(self):
        app = await self.first(FakeMessage(1, "a"))
        good = app.read_history
        answers = [ConnectionError(), errors.FloodWaitError(None, 5), good]

        async def read():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return await answer()
        with mock.patch.object(app, "read_history", read):
            await app.restore_history()
        self.assertEqual(answers, [])

    async def test_buttons_wait_for_the_history(self):
        app = await self.first(FakeMessage(1, "a"))
        app.starting = True
        self.assertIn("starting", app.dashboard_action("remove", "grp:1"))
        app.dashboard_action("pause")
        self.assertFalse(app.paused)

    async def test_start_order_and_saving_when_render_stops_the_app(self):
        steps, answers = [], ["old copy", "old copy", OSError(), t.COPY_ID]

        def visit(address, timeout):
            self.assertEqual(address, "https://x.onrender.com/health")
            steps.append("visit")
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(json.dumps({"copy": answer}).encode())

        tg = FakeTelegram(FakeMessage(1, "a"))
        tg.connect = mock.AsyncMock(side_effect=lambda: steps.append("telegram"))
        tg.is_user_authorized = mock.AsyncMock(return_value=True)
        tg.disconnect = mock.AsyncMock(side_effect=lambda: steps.append("left with %s saved" % len(tg.saved)))

        async def run(app):
            steps.append("run")
            app.paused = True
            await asyncio.Event().wait()

        with mock.patch.object(t, "CLOUD", True), mock.patch.object(t.App, "run", run), \
                mock.patch.object(t.urllib.request, "urlopen", visit), \
                mock.patch.object(t, "TelegramClient", lambda *a, **k: tg), \
                mock.patch.object(t, "start_dashboard", lambda *a: steps.append("dashboard")), \
                mock.patch.dict(os.environ, {"TG_API_ID": "1", "TG_API_HASH": "h", "EXPORTED": datetime.now(t.IST).isoformat(),
                                             "RENDER_EXTERNAL_HOSTNAME": "x.onrender.com"}):
            task = asyncio.create_task(t.start("grp", None, "k"))
            async with asyncio.timeout(15):
                while "run" not in steps:
                    await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(steps, ["dashboard"] + ["visit"] * 4 + ["telegram", "run", "left with 1 saved"])
        saved = json.loads(await tg.saved[1].download_media(file=bytes))
        self.assertTrue(saved["pending"]["paused"])


class RenderTests(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"TG_API_ID": "1", "TG_API_HASH": "h", "TG_CHANNEL": "@grp"})
        env.start()
        self.addCleanup(env.stop)

    async def test_moving_to_render_keeps_logins_history_and_queue(self):
        app = await self.filled(FakeMessage(1, "a"), FakeMessage(2, "b"))
        await app.run_slot("2026-01-01", "06:00")
        key = "AIza" + "x" * 30
        Path(".env").write_text(f"GEMINI_API_KEY={key}\n")
        Path("token.json").write_text('{"token": "yt"}')
        session = t.SQLiteSession("tg")
        session.set_dc(2, "149.154.167.51", 443)
        session.auth_key = AuthKey(bytes(range(256)))
        session.save()
        session.close()
        with mock.patch("builtins.print"):
            t.export_for_render()
        self.assertTrue(t.MOVED.exists())
        seed = Path("render_secret.json").resolve()
        server = Path("server")
        server.mkdir()
        os.chdir(server)
        try:
            with mock.patch.object(t, "SEED", seed), mock.patch.dict(os.environ, {}):
                self.assertEqual(t.find_ai_key(t.import_on_render()), key)
                self.assertGreaterEqual(len(os.environ["DASHBOARD_PASSWORD"]), 12)
                moved = t.App("grp")
                self.assertEqual(list(moved.uploaded), ["grp:1"])
                self.assertEqual([(v["status"], v["path"]) for v in moved.queue], [("queued", None)])
                session = t.SQLiteSession("tg")
                self.assertEqual((session.dc_id, session.auth_key.key), (2, bytes(range(256))))
                session.close()
                # A restart keeps what happened on the server since then.
                moved.uploaded["grp:2"] = {}
                t.save_json(t.UPLOADED, moved.uploaded)
                Path("token.json").write_text("refreshed")
                t.import_on_render()
                self.assertEqual(Path("token.json").read_text(), "refreshed")
                # New logins from a later export are used, the history still stays.
                t.save_json(seed, {**t.load_json(seed, None), "made": "later"})
                t.import_on_render()
                self.assertIn("yt", Path("token.json").read_text())
                self.assertEqual(len(t.App("grp").uploaded), 2)
        finally:
            os.chdir(self.dir)

    async def test_ping_keeps_render_awake_and_survives_errors(self):
        visited, waits, real_sleep = [], [], asyncio.sleep

        def visit(address, timeout):
            visited.append(address)
            if len(visited) == 2:
                raise urllib.error.URLError("down")
            return io.BytesIO(b"ok")

        async def sleep(seconds):
            waits.append(seconds)
            await real_sleep(0)

        await self.app().ping_loop()  # does nothing on a normal computer
        with mock.patch.object(t, "CLOUD", True), mock.patch.object(t.urllib.request, "urlopen", visit), \
                mock.patch.object(t.asyncio, "sleep", sleep), \
                mock.patch.dict(os.environ, {"RENDER_EXTERNAL_HOSTNAME": "x.onrender.com"}):
            loop = asyncio.create_task(self.app().ping_loop())
            async with asyncio.timeout(15):
                while len(visited) < 4:
                    await real_sleep(0)
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        self.assertEqual(set(visited), {"https://x.onrender.com/health"})
        self.assertLess(max(waits), 15 * 60)

    async def test_render_without_a_disk_does_not_start(self):
        with mock.patch.object(t, "CLOUD", True), mock.patch.dict(os.environ, {"DATA_DIR": self.dir}), \
                mock.patch.object(t, "NO_DISK", False), \
                self.assertRaisesRegex(SystemExit, "no disk"):
            t.main()

    async def test_export_waits_for_an_unfinished_upload(self):
        app = await self.filled(FakeMessage(1, "a"))
        app.queue[0]["session_uri"] = "x"
        app.save_queue()
        with self.assertRaises(SystemExit):
            t.export_for_render()

    async def test_dashboard_on_render_needs_the_password(self):
        app = await self.filled(FakeMessage(1, "a"))
        loop = asyncio.get_running_loop()
        env = {"PORT": "0", "RENDER_EXTERNAL_HOSTNAME": "x.onrender.com", "DASHBOARD_PASSWORD": "short"}
        with mock.patch.object(t, "CLOUD", True), mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit):
                t.start_dashboard(app, loop)
            os.environ["DASHBOARD_PASSWORD"] = "correct-password"
            server = t.start_dashboard(app, loop)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            def ask(path, password=None, host="x.onrender.com", body=None):
                headers = {"Host": host, "X-Dashboard": "1"}
                if password is not None:
                    headers["Authorization"] = "Basic " + t.base64.b64encode(f"me:{password}".encode()).decode()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}{path}", body, headers)
                try:
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code

            pause = b'{"action": "pause"}'
            for args, expected in [(("/health",), 200), (("/health", None, "other"), 200), (("/",), 401),
                                   (("/api/state",), 401), (("/api/state", "wrong"), 401), (("/api/state", ""), 401),
                                   (("/picture/1",), 401), (("/api/action", None, "x.onrender.com", pause), 401),
                                   (("/", "correct-password", "evil.example"), 403),
                                   (("/", "correct-password"), 200), (("/api/state", "correct-password"), 200)]:
                self.assertEqual(await asyncio.to_thread(ask, *args), expected, args)
            self.assertFalse(app.paused)


class WholeAppTests(Base):
    async def test_live_message_is_published_by_the_running_app(self):
        app = self.app()
        tg = app.tg
        tg.is_connected = lambda: True
        tg.get_dialogs = tg.get_entity = mock.AsyncMock()
        tg.add_event_handler = mock.Mock()
        with mock.patch.object(t, "SLOTS", [datetime.now(t.IST).strftime("%H:%M")]):
            running = asyncio.create_task(app.run())
            tg.messages[1] = FakeMessage(1, "Live video")
            await app.on_message(None)
            try:
                async with asyncio.timeout(20):
                    while not app.uploaded:
                        self.assertFalse(running.done())
                        await asyncio.sleep(0)
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
        self.assertEqual(self.yt.videos[0]["meta"]["snippet"]["title"], "Live video")
        self.assertEqual(list(t.DOWNLOADS.iterdir()), [])


class OfflineClient(TelegramClient):
    """The real Telethon client. Only the replies of Telegram's servers are simulated."""

    def __init__(self, *messages):
        super().__init__(MemorySession(), 1, "hash")
        self.server = {m.id: m for m in messages}
        self.failures, self.requests = [], []

    def is_connected(self):
        return True

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(type(request).__name__)
        group = tl.Channel(id=77, title="Group", photo=tl.ChatPhotoEmpty(), date=None,
                           access_hash=5, megagroup=True, username="grp")
        if isinstance(request, functions.messages.GetDialogsRequest):
            return tl.messages.Dialogs([], [], [], [])
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return tl.contacts.ResolvedPeer(tl.PeerChannel(77), [group], [])
        if isinstance(request, functions.channels.GetChannelsRequest):
            return tl.messages.Chats([group])
        if isinstance(request, functions.users.GetUsersRequest):
            return [tl.User(id=1, is_self=True, access_hash=1)]
        if isinstance(request, functions.messages.GetHistoryRequest):
            newest = sorted(self.server.values(), key=lambda m: -m.id)
            first = sum(1 for m in newest if request.offset_id and m.id >= request.offset_id)
            first += request.add_offset
            page = newest[max(first, 0):max(first + request.limit, 0)]
            return tl.messages.ChannelMessages(1, len(newest), page, [], [group], [])
        if isinstance(request, functions.channels.GetMessagesRequest):
            found = [self.server.get(i) or tl.MessageEmpty(i, None) for i in request.id]
            return tl.messages.ChannelMessages(1, len(found), found, [], [group], [])
        if isinstance(request, functions.upload.GetFileRequest):
            if self.failures:
                raise self.failures.pop(0)
            data = content(request.location.id)[request.offset:request.offset + request.limit]
            return tl.upload.File(tl.storage.FileMp4(), 0, data)
        raise AssertionError(f"unexpected request {request}")


def content(file_id):
    return bytes([file_id % 251]) * 1_300_000  # needs several download requests


def document(id, mime="video/mp4", *attributes):
    return tl.Document(id=id, access_hash=1, file_reference=b"r", date=None, mime_type=mime,
                       size=1_300_000, dc_id=2, attributes=list(attributes))


def post(id, text="", doc=None, media=None, channel=77):
    if doc:
        media = tl.MessageMediaDocument(document=doc)
    return tl.Message(id=id, peer_id=tl.PeerChannel(channel), date=datetime.now(t.IST),
                      message=text, media=media)


VIDEO = tl.DocumentAttributeVideo(duration=30.5, w=720, h=1280)


class RealTelethonTests(Base):
    def client(self, *messages):
        tg = OfflineClient(*messages)
        tg.session.set_dc(2, "server.invalid", 443)  # a real login does this
        return tg

    async def ready(self, *messages):
        app = t.App("grp", None, self.client(*messages), "k")
        app.entity = tl.InputPeerChannel(77, 5)
        await app.scan()
        return app

    async def run_until(self, loop, done):
        task = asyncio.create_task(loop)
        try:
            async with asyncio.timeout(15):
                while not done():
                    if task.done():
                        task.result()
                    await asyncio.sleep(0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_detection_with_real_message_types(self):
        name = tl.DocumentAttributeFilename
        page = tl.WebPage(id=1, url="u", display_url="u", hash=0, document=document(50, "video/mp4", VIDEO))
        app = await self.ready(
            post(1, "native", document(10, "video/mp4", VIDEO)),
            post(2, "as document", document(11, "video/x-matroska", name("a.mkv"))),
            post(3, "unknown type", document(12, "application/octet-stream", name("b.MOV"))),
            post(4, "gif", document(13, "video/mp4", VIDEO, tl.DocumentAttributeAnimated())),
            post(5, "sticker", document(14, "video/webm", VIDEO, tl.DocumentAttributeSticker(
                "x", tl.InputStickerSetEmpty()))),
            post(6, "link", media=tl.MessageMediaWebPage(page)),
            post(7, "pdf", document(15, "application/pdf", name("c.pdf"))),
            post(8, "text"),
            tl.MessageService(id=9, peer_id=tl.PeerChannel(77), date=None,
                              action=tl.MessageActionChatDeletePhoto()))
        self.assertEqual([v["message_id"] for v in app.queue], [1, 2, 3])
        self.assertEqual([v["file_id"] for v in app.queue], [10, 11, 12])
        self.assertTrue(t.is_short(app.queue[0]))
        self.assertEqual(self.app().queue, app.queue)  # everything could be saved to disk

    async def test_catches_up_over_several_pages(self):
        messages = [post(i, f"v{i}", document(1000 + i, "video/mp4", VIDEO)) for i in range(1, 351)]
        app = await self.ready(*messages[:20])
        app.tg.server = {m.id: m for m in messages}
        await app.scan()
        self.assertEqual([v["message_id"] for v in app.queue], list(range(1, 351)))

    async def test_download_with_expired_reference(self):
        app = await self.ready(post(1, "a", document(10, "video/mp4", VIDEO)))
        app.tg.failures = [errors.FileReferenceExpiredError(None)]
        await app.download(app.queue[0])
        self.assertEqual(Path("downloads/1.mp4").read_bytes(), content(10))
        self.assertGreater(app.tg.requests.count("GetFileRequest"), 2)

    async def test_deleted_post(self):
        app = await self.ready(post(1, "a", document(10, "video/mp4", VIDEO)))
        app.tg.server.clear()
        await app.download(app.queue[0])
        self.assertEqual(app.queue[0]["status"], "cancelled")

    async def test_outage_or_lost_access_does_not_burn_the_queue(self):
        app = await self.ready(post(1, "a", document(10, "video/mp4", VIDEO)))
        app.tg.failures = [errors.ChannelPrivateError(None), errors.AuthKeyUnregisteredError(None),
                           errors.ServerError(None, "INTERNAL", 500), ConnectionError(),
                           errors.FloodWaitError(None, 100)] * 2
        await self.run_until(app.download_loop(), lambda: app.with_status("downloaded"))
        self.assertEqual(app.tg.failures, [])

    async def test_broken_file_is_set_aside(self):
        app = await self.ready(post(1, "a", document(10, "video/mp4", VIDEO)))
        app.tg.failures = [errors.FileIdInvalidError(None)] * 3
        await self.run_until(app.download_loop(), lambda: app.with_status("failed"))

    async def test_whole_app_with_a_live_message(self):
        tg = self.client(post(1, "hello"))
        app = t.App("grp", None, tg, "k")
        live = post(2, "Live from Telegram", document(20, "video/mp4", VIDEO))
        wakes = []

        async def scenario():
            running = asyncio.create_task(app.run())
            try:
                while not app.scanned:
                    if running.done():
                        running.result()
                    await asyncio.sleep(0)
                tg._event_builders[0] = (tg._event_builders[0][0], self.count(wakes, app.on_message))
                other = post(5, "other group", document(21, "video/mp4", VIDEO), channel=88)
                for message in (other, live):
                    if message is live:
                        self.assertEqual(wakes, [])
                        tg.server[2] = live
                    update = tl.UpdateNewChannelMessage(message, 1, 1)
                    update._entities = {}
                    await tg._dispatch_update(update)
                await running
            finally:
                running.cancel()

        with mock.patch.object(t, "SLOTS", [datetime.now(t.IST).strftime("%H:%M")]), \
                mock.patch.object(t.App, "close_slot", self.keep_open(t.App.close_slot)):
            await self.run_until(scenario(), lambda: app.uploaded)
        self.assertEqual(len(wakes), 1)
        self.assertEqual(self.yt.videos[0]["meta"]["snippet"]["title"], "Live from Telegram")
        self.assertEqual(self.yt.videos[0]["data"], content(20))

    @staticmethod
    def count(calls, handler):
        async def counted(event):
            calls.append(event)
            await handler(event)
        return counted

    @staticmethod
    def keep_open(original):
        """Do not let the still empty queue use up the only slot of this test."""
        def close_slot(app, day, slot, result):
            if "empty" not in result:
                original(app, day, slot, result)
        return close_slot


class DashboardTests(Base):
    NOW = datetime(2026, 1, 1, 9, 20, tzinfo=t.IST)

    def states(self, app, now=NOW):
        return [s["state"] for s in app.dashboard_state(now)["slots"]]

    async def test_plan_matches_what_really_happens(self):
        app = await self.filled(*[FakeMessage(i, f"Title {i}") for i in range(1, 11)])
        await app.run_slot("2026-01-01", "06:00")
        state = app.dashboard_state(self.NOW)
        self.assertEqual(self.states(app), ["missed", "published", "next"] + ["planned"] * 4)
        promised = [(v["when"], v["title"]) for v in state["queue"]]
        self.assertEqual(promised[0], ("Today, 9:00 AM", "Title 2"))
        self.assertEqual(promised[5], ("Tomorrow, 12:00 AM", "Title 7"))
        now, happened = self.NOW, []
        while app.queue:
            due = app.due_slot(now)
            if due:
                await app.run_slot(*due)
                happened.append(self.yt.videos[-1]["meta"]["snippet"]["title"])
            now += timedelta(minutes=5)
        self.assertEqual(happened, [title for _, title in promised])

    async def test_videos_with_real_titles_go_first(self):
        clips = [FakeMessage(i, "", f"20261217_1329{i:02}.mp4") for i in range(1, 11)]
        app = self.app(*clips, *[FakeMessage(i, f"Real title {i}") for i in range(11, 14)])
        await app.scan()
        loop = asyncio.create_task(app.download_loop())
        for _ in range(3000):
            await asyncio.sleep(0)
        loop.cancel()
        # Seven untitled ones may wait on disk, but never instead of the titled ones.
        self.assertEqual([v["message_id"] for v in app.in_order("downloaded")][:3], [11, 12, 13])
        app.dashboard_action("first", "grp:10")
        planned = [v["id"] for v in app.dashboard_state(self.NOW)["queue"]]
        self.assertEqual(planned[:5], [10, 11, 12, 13, 1])

    async def test_checks_wait_for_google(self):
        app = self.app(FakeMessage(1, ""), FakeMessage(2, ""))
        await app.scan()
        for video in app.queue:
            await app.download(video)
        busy = [t.AiUnavailable("429")] * 3
        answer = {"title": "Written title", "description": "D", "hashtags": ["#Own"], "channels": []}

        def ask(key, path, duration, caption):
            if path.stem == "2":
                raise RuntimeError("no answer")
            if busy:
                raise busy.pop()
            return dict(answer)

        with mock.patch.object(t, "ask_ai", ask):
            loop = asyncio.create_task(app.prepare_loop())
            async with asyncio.timeout(15):
                while app.to_prepare():
                    await asyncio.sleep(0)
            loop.cancel()
        self.assertEqual([v["status"] for v in app.queue], ["downloaded", "skipped"])
        self.assertNotIn("AI", app.problems)
        await app.run_slot("2026-01-01", "06:00")
        self.assertEqual([v["meta"]["snippet"]["title"] for v in self.yt.videos], ["Written title"])

    async def test_small_downloads_first_until_three_are_ready(self):
        app = self.app(*[FakeMessage(i, f"Real title {i}", data=b"x" * size) for i, size in
                         enumerate([9000, 700, 8000, 500, 600, 7000], 1)], FakeMessage(7, "", data=b"x"))
        await app.scan()
        order = []
        while item := app.next_download():
            order.append(item["message_id"])
            await app.download(item)
        self.assertEqual(order, [4, 5, 2, 1, 3, 6, 7])

    async def test_daily_limit_is_shown(self):
        app = await self.filled(*[FakeMessage(i, "a") for i in range(1, 5)])
        with mock.patch.object(t, "MAX_PER_DAY", 2):
            self.assertEqual(self.states(app)[2:], ["next", "planned", "closed", "closed", "closed"])

    async def test_buttons(self):
        app = await self.filled(*[FakeMessage(i, f"Title {i}") for i in (1, 2, 3)])
        path = Path(app.queue[0]["path"])
        self.assertIsNone(app.dashboard_action("title", "grp:2", "  My <b> own\ntitle "))
        self.assertIsNone(app.dashboard_action("first", "grp:2"))
        self.assertIsNone(app.dashboard_action("remove", "grp:1"))
        self.assertFalse(path.exists())
        self.assertIsNone(app.dashboard_action("pause"))
        again = self.app(*app.tg.messages.values())  # every change survives a restart
        self.assertTrue(again.paused)
        self.assertEqual([v["title"] for v in again.dashboard_state()["queue"]], ["My b own title", "Title 3"])
        await again.run_slot("2026-01-01", "06:00")
        self.assertEqual(self.yt.videos[0]["meta"]["snippet"]["title"], "My b own title")
        self.assertIsNone(again.dashboard_action("restore", "grp:1"))
        self.assertEqual(len(again.with_status("queued")), 1)
        self.assertTrue(again.dashboard_action("remove", "grp:99"))
        self.assertTrue(again.dashboard_action("nonsense", "grp:3"))

    async def test_a_video_being_uploaded_cannot_be_changed(self):
        app = await self.filled(FakeMessage(1, "a"))
        app.uploading = "grp:1"
        for action in ("title", "first", "remove"):
            self.assertIn("already being uploaded", app.dashboard_action(action, "grp:1"))

    async def test_removed_while_downloading(self):
        app = self.app(FakeMessage(1, "a"))
        await app.scan()
        original = app.tg.messages[1].download_media

        async def removed_meanwhile(**kwargs):
            app.dashboard_action("remove", "grp:1")
            return await original(**kwargs)

        app.tg.messages[1].download_media = removed_meanwhile
        await app.download(app.queue[0])
        self.assertEqual(app.queue[0]["status"], "cancelled")
        self.assertEqual(list(t.DOWNLOADS.iterdir()), [])

    async def test_paused_app_uploads_nothing(self):
        app = await self.filled(FakeMessage(1, "a"))
        app.dashboard_action("pause")
        with mock.patch.object(t, "SLOTS", [datetime.now(t.IST).strftime("%H:%M")]):
            loop = asyncio.create_task(app.upload_loop())
            for _ in range(200):
                await asyncio.sleep(0)
            self.assertEqual(self.yt.videos, [])
            app.dashboard_action("resume")
            async with asyncio.timeout(15):
                while not self.yt.videos:
                    await asyncio.sleep(0)
            loop.cancel()

    async def test_server_answers_only_its_own_page(self):
        app = await self.filled(FakeMessage(1, "<script>alert(1)</script> हिन्दी"))
        with mock.patch.object(t, "DASHBOARD_PORT", 0), mock.patch.object(t, "OPEN_DASHBOARD", False):
            server = t.start_dashboard(app, asyncio.get_running_loop())
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def ask(path, body=None, **headers):
            headers = {k.replace("_", "-"): v for k, v in headers.items()}
            request = urllib.request.Request(base + path, body, headers)
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, e.read()

        async def fetch(*args, **kwargs):
            return await asyncio.to_thread(ask, *args, **kwargs)

        pause = b'{"action": "pause"}'
        self.assertIn(b"<title>Upload schedule", (await fetch("/"))[1])
        status, body = await fetch("/api/state")
        video = json.loads(body)["queue"][0]
        self.assertEqual(await fetch(video["picture"]), (200, t.thumbnail_words(app.queue[0]).encode()))
        self.assertEqual(video["title"], "scriptalert(1)/script हिन्दी")
        self.assertEqual(video["caption"], "<script>alert(1)</script> हिन्दी")
        self.assertEqual(video["description"], t.make_text(app.queue[0])[1])
        self.assertEqual((await fetch("/api/state", Host="evil.example"))[0], 403)
        self.assertEqual((await fetch("/api/action", pause))[0], 403)
        for path in ("/picture/../token.json", "/picture/1.mp4", "/token.json", "/.env", "/picture/2", "/picture/1?x"):
            self.assertEqual((await fetch(path))[0], 404, path)
        self.assertEqual((await fetch("/api/action", b"[]", X_Dashboard="1"))[0], 400)
        self.assertFalse(app.paused)
        self.assertEqual((await fetch("/api/action", pause, X_Dashboard="1"))[0], 200)
        self.assertTrue(app.paused)


def item(caption="", name="", duration=30, width=720, height=1280, **extra):
    return {"caption": caption, "file_name": name, "duration": duration, "width": width,
            "height": height, "added": "2026-01-05T10:00:00+05:30", **extra}


class TextTests(unittest.TestCase):
    def test_caption_cleaning(self):
        title, text, _ = t.make_text(item(
            "Join @spamchannel for more\nKohli hits a <big> six #Kohli\nCredit: @rahul\n"
            "Watch here: https://t.me/abc/1\nMail me@site.com"))
        self.assertEqual(title, "Kohli hits a big six")
        self.assertNotIn("spamchannel", text)
        self.assertNotIn("t.me", text)
        self.assertNotIn("Watch here", text)
        self.assertIn("Credit: rahul", text)
        self.assertIn("me@site.com", text)

    def test_hindi_words_stay_whole(self):
        title, text, tags = t.make_text(item("बिहार में चुनाव की तैयारी #बिहार_बदलाव"))
        self.assertEqual(title, "बिहार में चुनाव की तैयारी")
        self.assertIn("बिहार_बदलाव", tags)
        self.assertIn("BiharElection", tags)

    def test_channel_topics(self):
        tags = t.make_text(item("Prashant Kishor interview in Patna"))[2]
        self.assertIn("PrashantKishor", tags)
        self.assertNotIn("Prashant", tags)
        self.assertNotIn("Kishor", tags)
        self.assertNotIn("NitishKumar", tags)  # not named in the caption
        tags = t.make_text(item("छात्रों से मिले पीके, बड़ा बयान, Patna mein"))[2]
        self.assertFalse({"मिले", t.unicodedata.normalize("NFC", "बड़ा"), "Mein"} & set(tags))
        for topic, (keywords, topic_tags) in t.TOPICS.items():
            for keyword in keywords:  # every keyword, Hindi included, must be findable
                self.assertIn(topic_tags[0][1:], t.make_text(item(f"आज {keyword} पर"))[2], keyword)

    def test_shorts_rule(self):
        for duration, width, height, expected in [
                (30, 720, 1280, True), (30, 1280, 720, True), (130, 720, 1280, True),
                (131, 720, 1280, False), (0, 0, 0, False)]:
            it = item("Some title #shorts", duration=duration, width=width, height=height)
            self.assertEqual(t.is_short(it), expected)
            self.assertEqual("#shorts" in t.make_text(it)[1].lower().split("\n\n")[-1], expected)

    def test_youtube_limits(self):
        title, text, tags = t.make_text(item("🔥" * 90 + "\n" + "नमस्ते दुनिया " * 900 + "#a1b " * 3))
        self.assertLessEqual(len(title.encode("utf-16-le")) // 2, 100)
        self.assertLessEqual(len(text.encode()), 5000)
        self.assertIn("#Shorts", text)
        self.assertLessEqual(len(",".join(tags)), 500)

    def test_hashtags_are_limited_and_unique(self):
        tags = t.pick_hashtags("x", " ".join(f"#tag{i} #TAG{i}" for i in range(40)), [], True)
        self.assertEqual(len(tags), t.MAX_HASHTAGS)
        self.assertEqual(len({x.lower() for x in tags}), len(tags))
        self.assertIn("#Shorts", tags)

    def test_titles_without_caption(self):
        for name, expected in [("Holi_celebration_2025.mp4", "Holi celebration 2025"),
                               ("VID_20250101_123456.mp4", f"{t.FALLBACK_TITLE} | 1 January 2025"),
                               ("WhatsApp Video 2025-02-03 at 10.00.00 PM.mp4", f"{t.FALLBACK_TITLE} | 3 February 2025"),
                               ("1797588333605662.mp4", f"{t.FALLBACK_TITLE} | 5 January 2026"),
                               ("SPEECH 03.mp4", f"Speech 3 | {t.FALLBACK_TITLE} | 5 January 2026"),
                               ("BBK YT 01_HD.mp4", f"{t.FALLBACK_TITLE} | 5 January 2026"),
                               ("", f"{t.FALLBACK_TITLE} | 5 January 2026")]:
            self.assertEqual(t.make_text(item(name=name))[0], expected)
        self.assertEqual(t.make_text(item())[2], ["Shorts"] + [tag[1:] for tag in t.BASE_HASHTAGS])
        ai = {"title": "Boy flies a kite", "description": "A boy.", "hashtags": ["#Kite"]}
        self.assertEqual(t.make_text(item(ai=ai))[0], "Boy flies a kite")
        self.assertEqual(t.make_text(item("Mine", ai=ai))[0], "Mine")

    def test_captions_that_say_nothing(self):
        for caption, expected in [("BTS", "Behind the scenes | "), ("PC QnA 1", "Q&A 1 | "), ("QnA 2", "Q&A 2 | ")]:
            it = item(caption, part=3)
            self.assertTrue(t.make_text(it)[0].startswith(expected + t.FALLBACK_TITLE), t.make_text(it)[0])
            self.assertEqual(t.App.rank(it), 3)
        self.assertEqual(t.App.rank(item("Media byte Patna")), 1)
        self.assertEqual(t.App.rank(item("BTS", title="BTS")), 1)  # typed by hand is always kept
        self.assertEqual(t.App.rank(item("BTS", front=True)), 0)

    def test_ai_texts(self):
        ai = {"title": "पटना में सड़क पर लोगों से बातचीत", "description": "लोग अपनी समस्याएं बताते हैं।",
              "hashtags": ["#PatnaRoad", "जनसंवाद", "#Shorts"]}
        title, text, tags = t.make_text(item("", "20261217_132932.mp4", part=4, ai=ai))
        self.assertEqual(title, ai["title"])  # its own title, so no "(4)"
        self.assertEqual(text, "लोग अपनी समस्याएं बताते हैं।\n\n#PatnaRoad #जनसंवाद #Shorts")
        self.assertEqual(tags, ["PatnaRoad", "जनसंवाद", "Shorts"])
        title, text, _ = t.make_text(item("Caption from the client\nMore #OwnTag", ai=ai))
        self.assertEqual(title, "Caption from the client")
        self.assertTrue(text.startswith("Caption from the client\nMore #OwnTag\n\nलोग अपनी"))
        self.assertIn("#OwnTag #PatnaRoad", text)
        self.assertEqual([t.App.rank(item(c, ai=a)) for c, a in (("Real words", None), ("", ai), ("", None))], [1, 2, 3])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is missing")
class ProbeTests(unittest.TestCase):
    def test_real_files(self):
        with tempfile.TemporaryDirectory() as folder:
            wide, turned, broken = (Path(folder) / n for n in ("wide.mp4", "turned.mp4", "broken.mp4"))
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=2",
                            "-pix_fmt", "yuv420p", str(wide)], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", str(wide),
                            "-c", "copy", str(turned)], check=True)
            broken.write_bytes(b"not a video")
            info = t.probe(wide)
            self.assertEqual((info["width"], info["height"]), (320, 180))
            self.assertAlmostEqual(info["duration"], 2, delta=0.1)
            info = t.probe(turned)
            self.assertEqual((info["width"], info["height"]), (180, 320))
            t.save_thumbnail(wide)
            self.assertGreater(wide.with_suffix(".jpg").stat().st_size, 500)
            with self.assertRaises(t.SkipVideo):
                t.probe(broken)

    def test_conversion_and_thumbnail(self):
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / "a clip.mov"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=321x180:d=2:r=5", "-f", "lavfi",
                            "-i", "sine=d=2", "-c:v", "mpeg4", str(clip)], check=True)
            new = t.reshape(clip, (1080, 1920))
            self.assertEqual([f.name for f in Path(folder).iterdir()], ["a clip.mp4"])
            info = t.probe(new)
            self.assertEqual((info["width"], info["height"]), (1080, 1920))
            self.assertAlmostEqual(info["duration"], 2, delta=0.3)
            streams = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of",
                                      "csv=p=0", str(new)], capture_output=True, text=True).stdout.split()
            self.assertEqual(sorted(streams), ["audio", "video"])
            pictures = {}
            for vertical, text in [(True, "शिक्षकों को वेतन"), (False, "शिक्षकों को वेतन"), (False, "")]:
                t.make_thumbnail(new, 1, vertical, text)
                size = t.probe(new.with_suffix(".jpg"))
                self.assertEqual((size["width"], size["height"]), (1080, 1920) if vertical else (1280, 720))
                pictures[vertical, text] = new.with_suffix(".jpg").read_bytes()
                self.assertLess(len(pictures[vertical, text]), 2_000_000)  # YouTube's limit
            self.assertEqual(len(set(pictures.values())), 3)
            broken = Path(folder) / "broken.mp4"
            broken.write_bytes(b"no")
            with self.assertRaises(RuntimeError):
                t.reshape(broken, (1080, 1920))
            self.assertTrue(broken.exists())

    def ask(self, *replies):
        """Ask about a real two-second video. Google's replies are simulated."""
        replies, asked = list(replies), []

        def post(key, model, body):
            asked.append((model, body))
            reply = replies.pop(0)
            if isinstance(reply, int):
                message = json.dumps({"error": {"message": "busy SECRET"}}).encode()
                raise urllib.error.HTTPError("u", reply, "x", {}, io.BytesIO(message))
            return {"candidates": [{"content": {"parts": [{"text": reply}]}}]}

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(t, "post_to_ai", post):
            path = Path(folder) / "a.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=2", "-f", "lavfi",
                            "-i", "sine=d=2", "-pix_fmt", "yuv420p", str(path)], check=True)
            return t.ask_ai("SECRET", path, 2, "मेरा कैप्शन"), asked

    def test_ai_request(self):
        def reply(**changes):
            return json.dumps({"speech": "", "screen": "", "channels": [], "title": "T", "description": "D",
                               "thumbnail_text": "Big news", "picture": 3, "hashtags": ["#a"] * 20, **changes})

        good = reply()
        answer, asked = self.ask(503, 429, good)
        self.assertEqual([m for m, _ in asked], t.AI_MODELS)
        self.assertEqual((answer["title"], len(answer["hashtags"])), ("T", 10))
        parts = asked[0][1]["contents"][0]["parts"]
        self.assertEqual([p["inline_data"]["mime_type"] for p in parts if "inline_data" in p],
                         ["image/jpeg"] * t.AI_PICTURES + ["audio/mp3"])
        self.assertIn("मेरा कैप्शन", parts[-1]["text"])
        self.assertEqual((answer["picture"], answer["thumbnail_text"], answer["channels"]), (3, "Big news", []))
        self.assertNotIn("SECRET", json.dumps(asked[0][1]))
        with self.assertRaises(t.AiUnavailable) as caught:
            self.ask(503, 429, 403)
        self.assertNotIn("SECRET", str(caught.exception))
        for bad in ("not json", "{}"):
            with self.assertRaises(RuntimeError):
                self.ask(bad)
        # A leader may be named only if the video or caption names them.
        guess = reply(description="प्रशांत किशोर ने वादा किया", speech="हम वेतनमान दिलाएंगे")
        proven = reply(hashtags=["#PrashantKishor"], speech="मैं प्रशांत किशोर बोल रहा हूँ")
        self.assertEqual(self.ask(guess, proven)[0]["hashtags"], ["#PrashantKishor"])
        self.assertTrue(self.ask(reply(description="प्रशांत किशोर ने मुद्दा उठाया", speech="प्रशांत जी ने उठाया था"))[0]["title"])
        answer = self.ask(guess, reply(hashtags=["#prashantkishor"]), reply(title="PK का बयान"))[0]
        self.assertEqual((answer["title"], answer["channels"]), ("", []))  # checked, but without texts
        self.assertEqual(self.ask(reply(thumbnail_text="PK का वादा"))[0]["thumbnail_text"], "")
        # The channel check survives rejected texts, and a broken answer counts as no check.
        logo = [{"name": "News 24", "where": "picture"}]
        answer, asked = self.ask(reply(title="PK का बयान", channels=logo))
        self.assertEqual((answer["channels"], answer["title"], len(asked)), (["News 24"], "", 1))
        broken = reply(description="तुडू की ओर से वेतन नहीं " * 5)
        self.assertEqual(self.ask(broken, good)[0]["title"], "T")
        with self.assertRaises(RuntimeError):
            self.ask(broken, broken, broken)
        partly = reply(description="वक्ता ने वादा किया। प्रशांत किशोर ने कहा। शिक्षक खुश हैं।",
                       hashtags=["#प्रशांतकिशोर", "#शिक्षक"])
        answer = self.ask(partly)[0]
        self.assertEqual((answer["description"], answer["hashtags"]),
                         ("वक्ता ने वादा किया। शिक्षक खुश हैं।", ["#शिक्षक"]))


class ThumbnailWordsTests(unittest.TestCase):
    def test_words(self):
        ai = {"title": "Long title", "thumbnail_text": "{\\b1}शिक्षकों का\nहक! 🔥"}
        self.assertEqual(t.thumbnail_words(item(ai=ai)), "b1 शिक्षकों का हक!")  # no control characters left
        self.assertEqual(t.thumbnail_words(item("Caption #tag", ai={})), "Caption")
        self.assertEqual(t.thumbnail_words(item("Caption", ai=ai, title="By hand | X")), "By hand")
        self.assertLessEqual(len(t.thumbnail_words(item("शब्द " * 40))), 48)

    def test_lines_fit(self):
        for text in ("हक", "शिक्षकों को सातवां वेतनमान", "a" * 48, "एक दो तीन चार पाँच छह सात आठ"):
            size, lines = t.fit_lines(text, 1180, 330)
            self.assertEqual(" ".join(lines), text)
            self.assertLessEqual(size * len(lines) * 1.3, 331)
            self.assertGreater(size, 30)


if __name__ == "__main__":
    unittest.main()
