"""say と read のテスト。HTTP とキーチェーンを差し替え、実際の Discord には接続しない。

実行: python3 -m unittest discover -s discord -v
"""

import contextlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import discord_common as common

HERE = Path(__file__).resolve().parent
TOKEN = "test-token-not-real"
BOT_ID = "111"
CHANNEL_ID = "999"
GUILD_ID = "700"
# 設定に thread_channels が無いときの、本来の既定。テストでは空にして、直下への投稿も確かめる。
REAL_DEFAULT_THREAD_CHANNELS = common.DEFAULT_THREAD_CHANNELS


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(f"discord_{name}", str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


say = load_script("say")
read = load_script("read")


def response(status, data, headers=None):
    return status, headers or {}, json.dumps(data).encode("utf-8")


def message(message_id, author_id, name, content, minutes_ago):
    sent = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return {
        "id": str(message_id),
        "author": {"id": author_id, "username": name},
        "content": content,
        "timestamp": sent.isoformat(),
    }


def snowflake(minutes_ago):
    """その時刻に作られた Discord の ID。スレッドの「最後の発言」の時刻は、ID から読まれる。"""
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return str((int(moment.timestamp() * 1000) - common.DISCORD_EPOCH_MS) << 22)


def thread(thread_id, name, parent=CHANNEL_ID, archived=False, last=None, archived_minutes_ago=0, kind=None):
    """Discord の返すスレッドの形。last は最後の発言の ID。"""
    moment = datetime.now(timezone.utc) - timedelta(minutes=archived_minutes_ago)
    return {
        "id": str(thread_id),
        "type": common.PUBLIC_THREAD if kind is None else kind,
        "name": name,
        "parent_id": parent,
        "last_message_id": last,
        "thread_metadata": {"archived": archived, "archive_timestamp": moment.isoformat()},
    }


def error(status, code, text):
    return response(status, {"message": text, "code": code})


class FakeDiscord:
    """http_send の代わり。直下の履歴とスレッドを持ち、受けたリクエストを記録する。"""

    def __init__(self, history=None, queued=(), delay=0, threads=(), archived=()):
        if history is None:
            history = [message(1, "222", "プロデューサー", "やあ", minutes_ago=5)]
        self.history = list(history)  # チャンネルの直下の発言。新しい順
        self.threads = list(threads)  # 進行中のスレッド
        self.archived = list(archived)  # アーカイブ済みのスレッド。アーカイブの新しい順
        self.thread_history = {}  # スレッド ID → 中の発言。新しい順
        self.archived_page_size = 100
        self.failures = {}  # 操作の名前 → 代わりに返す応答（権限の不足など）
        self.queued = list(queued)  # 先に返す応答（429 など）
        self.delay = delay  # 履歴を返すまでの遅れ（同時実行の再現用）
        self.next_id = 5000
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if self.queued:
            return self.queued.pop(0)
        parts = urllib.parse.urlsplit(url)
        path = parts.path.removeprefix("/api/v10").strip("/").split("/")
        query = dict(urllib.parse.parse_qsl(parts.query))
        operation = self.operation(method, path)
        if operation in self.failures:
            return self.failures[operation]
        return getattr(self, operation)(path, query, json.loads(body) if body else None)

    @staticmethod
    def operation(method, path):
        if path == ["users", "@me"]:
            return "me"
        if path[0] == "guilds":
            return "list_active"
        if path[-3:] == ["threads", "archived", "public"]:
            return "list_archived"
        if len(path) == 2:
            return "get_channel"
        if len(path) == 3:
            return "post" if method == "POST" else "messages"
        if len(path) == 4:
            return "delete" if method == "DELETE" else "get_message"
        return "start_thread"

    def find_thread(self, thread_id):
        return next((item for item in self.threads + self.archived if item["id"] == thread_id), None)

    def me(self, path, query, payload):
        return response(200, {"id": BOT_ID})

    def list_active(self, path, query, payload):
        # サーバーのすべてのスレッドが返る。非公開スレッドや、ほかのチャンネルのものも混ざる。
        return response(200, {"threads": list(self.threads), "members": []})

    def list_archived(self, path, query, payload):
        older = [
            item
            for item in self.archived
            if "before" not in query or item["thread_metadata"]["archive_timestamp"] < query["before"]
        ]
        page = older[: self.archived_page_size]
        return response(200, {"threads": page, "members": [], "has_more": len(older) > len(page)})

    def get_channel(self, path, query, payload):
        if path[1] == CHANNEL_ID:
            return response(200, {"id": CHANNEL_ID, "type": 0, "guild_id": GUILD_ID})
        found = self.find_thread(path[1])
        return response(200, found) if found else error(404, 10003, "Unknown Channel")

    def messages(self, path, query, payload):
        history = list(self.history if path[1] == CHANNEL_ID else self.thread_history.get(path[1], []))
        if self.delay:
            threading.Event().wait(self.delay)
        return response(200, history)

    def get_message(self, path, query, payload):
        found = next((item for item in self.history if item["id"] == path[3]), None)
        return response(200, found) if found and path[1] == CHANNEL_ID else error(404, 10008, "Unknown Message")

    def post(self, path, query, payload):
        self.next_id += 1
        posted = message(self.next_id, BOT_ID, "社長", payload["content"], minutes_ago=0)
        if path[1] == CHANNEL_ID:
            self.history.insert(0, posted)
        elif self.find_thread(path[1]):
            self.thread_history.setdefault(path[1], []).insert(0, posted)
            self.find_thread(path[1])["last_message_id"] = snowflake(0)
        else:
            return error(404, 10003, "Unknown Channel")
        return response(200, {"id": posted["id"]})

    def start_thread(self, path, query, payload):
        if self.find_thread(path[3]):
            return error(400, common.THREAD_ALREADY_EXISTS, "A thread has already been created for this message")
        created = thread(path[3], payload["name"], parent=path[1])
        self.threads.append(created)
        return response(201, created)

    def delete(self, path, query, payload):
        self.history = [item for item in self.history if item["id"] != path[3]]
        return 204, {}, b""

    def posts(self):
        """投稿した発言の本文（スレッドを作るリクエストは入れない）。"""
        return [
            json.loads(body)
            for method, url, _, body in self.calls
            if method == "POST" and url.endswith("/messages")
        ]

    def requests(self, method, suffix):
        """その操作を送った先（クエリを除いた URL）。"""
        urls = [url.split("?")[0] for called, url, _, _ in self.calls if called == method]
        return [url for url in urls if url.endswith(suffix)]


class DiscordTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_path = Path(directory.name) / "config.local.json"
        self.write_config({"channels": {"会議室": CHANNEL_ID}})

        self.sleeps = []
        self.keychain = subprocess.CompletedProcess([], 0, stdout=TOKEN + "\n", stderr="")
        for target, attribute, replacement in (
            (common, "CONFIG_PATH", self.config_path),
            (common, "DEFAULT_THREAD_CHANNELS", ()),
            (say, "LOCK_DIR", Path(directory.name)),
            (common.time, "sleep", self.sleeps.append),
            (common.subprocess, "run", lambda *args, **kwargs: self.keychain),
        ):
            patcher = mock.patch.object(target, attribute, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_config(self, config):
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def run_command(self, module, argv, discord):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(common, "http_send", discord),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = module.main(argv)
        self.assertNotIn(TOKEN, stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue()


class SayTest(DiscordTestCase):
    ARGV = ["--as", "president", "--channel", "会議室", "--text", "こんにちは"]

    def test_posts_one_message(self):
        discord = FakeDiscord()
        code, stdout, _ = self.run_command(say, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertIn("投稿しました", stdout)
        method, url, headers, body = discord.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(url, f"{common.API_BASE}/channels/{CHANNEL_ID}/messages")
        self.assertEqual(headers["Authorization"], f"Bot {TOKEN}")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertRegex(headers["User-Agent"], r"^DiscordBot \(https://\S+, \S+\)$")
        self.assertEqual(json.loads(body)["content"], "こんにちは")

    def test_disables_everyone_here_and_role_mentions(self):
        discord = FakeDiscord()
        self.run_command(say, self.ARGV, discord)

        parse = discord.posts()[0]["allowed_mentions"]["parse"]
        self.assertNotIn("everyone", parse)
        self.assertNotIn("roles", parse)

    def test_reads_text_from_file(self):
        text_file = self.config_path.with_name("text.txt")
        text_file.write_text("ファイルからの本文\n", encoding="utf-8")
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text-file", str(text_file)]
        code, _, _ = self.run_command(say, argv, discord)

        self.assertEqual(code, 0)
        self.assertEqual(discord.posts()[0]["content"], "ファイルからの本文")

    def test_accepts_300_characters(self):
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 300]
        code, _, _ = self.run_command(say, argv, discord)

        self.assertEqual(code, 0)
        self.assertEqual(len(discord.posts()[0]["content"]), 300)

    def test_rejects_more_than_300_characters_without_cutting(self):
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 301]
        code, _, stderr = self.run_command(say, argv, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("301 文字", stderr)
        self.assertIn("上限は 300 文字", stderr)
        self.assertEqual(discord.calls, [])

    def test_max_chars_can_be_changed_in_config(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_max_chars": 5})
        discord = FakeDiscord()
        code, _, _ = self.run_command(say, self.ARGV, discord)
        self.assertEqual(code, 0)

        argv = ["--as", "president", "--channel", "会議室", "--text", "こんにちは。"]
        code, _, stderr = self.run_command(say, argv, discord)
        self.assertNotEqual(code, 0)
        self.assertIn("6 文字", stderr)
        self.assertIn("上限は 5 文字", stderr)
        self.assertEqual(len(discord.posts()), 1)

    def test_rejects_invalid_max_chars_in_config(self):
        for value in (0, -1, 1.5, "300", True, None):
            with self.subTest(value=value):
                self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_max_chars": value})
                discord = FakeDiscord()
                code, _, stderr = self.run_command(say, self.ARGV, discord)

                self.assertNotEqual(code, 0)
                self.assertIn("say_max_chars", stderr)
                self.assertEqual(discord.calls, [])

    def test_accepts_2000_characters(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_max_chars": 2000})
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 2000]
        code, _, _ = self.run_command(say, argv, discord)

        self.assertEqual(code, 0)
        self.assertEqual(len(discord.posts()[0]["content"]), 2000)

    def test_rejects_more_than_2000_characters(self):
        # 設定で上限を上げても、Discord 自体の上限は越えられない。
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_max_chars": 5000})
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 2001]
        code, _, stderr = self.run_command(say, argv, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("2001 文字", stderr)
        self.assertIn("2000 文字", stderr)
        self.assertEqual(discord.calls, [])

    def test_refuses_when_say_limit_reached(self):
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in range(1, 11)]
        discord = FakeDiscord(history)
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("発言数の上限", stderr)
        self.assertEqual(discord.posts(), [])

    def test_refusal_at_say_limit_shows_count_and_when_the_next_post_is_allowed(self):
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in range(1, 11)]
        discord = FakeDiscord(history)
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("直近 30 分に 10 通発言しています（上限 10 通）", stderr)
        # いちばん古い 1 通（10 分前）が 30 分の外に出れば、次の 1 通を送れる。
        allowed = common.sent_at(history[-1]) + timedelta(minutes=30)
        self.assertIn(f"次の 1 通を送れるのは {common.format_time(say.next_minute_after(allowed))} 以降", stderr)
        self.assertIn("この発言は届いていません", stderr)

    def test_next_allowed_time_when_already_over_the_limit(self):
        # 上限を下げた直後などで、すでに上限より多いとき。古いほうから 2 通が外に出るまで送れない。
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_limit": 2})
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in (5, 10, 20)]
        discord = FakeDiscord(history)
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("3 通発言しています（上限 2 通）", stderr)
        allowed = common.sent_at(history[1]) + timedelta(minutes=30)
        self.assertIn(f"次の 1 通を送れるのは {common.format_time(say.next_minute_after(allowed))} 以降", stderr)

    def test_next_allowed_time_is_never_shown_earlier_than_it_is(self):
        moment = datetime(2026, 12, 3, 3, 30, 7, tzinfo=timezone.utc)
        self.assertEqual(say.next_minute_after(moment), datetime(2026, 12, 3, 3, 31, tzinfo=timezone.utc))
        # 30 分ちょうどの発言はまだ数えるので、秒が 0 でも、その分ではなく次の分を案内する。
        on_the_minute = datetime(2026, 12, 3, 3, 30, tzinfo=timezone.utc)
        self.assertEqual(say.next_minute_after(on_the_minute), datetime(2026, 12, 3, 3, 31, tzinfo=timezone.utc))

    def say_at(self, now, discord):
        """時計を now に止めて say を走らせる。"""

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        with mock.patch.object(say, "datetime", Clock):
            return self.run_command(say, self.ARGV, discord)

    def test_post_passes_at_exactly_the_announced_time(self):
        # 23:40 JST に、1〜10 分前の 10 通。いちばん古い 1 通は 23:30:00 ちょうど。
        now = datetime(2026, 12, 3, 14, 40, tzinfo=timezone.utc)
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=0) for i in range(1, 11)]
        for index, item in enumerate(history, start=1):
            item["timestamp"] = (now - timedelta(minutes=index)).isoformat()
        discord = FakeDiscord(history)

        code, _, stderr = self.say_at(now, discord)
        self.assertNotEqual(code, 0)
        self.assertIn("次の 1 通を送れるのは 2026-12-04 00:01 以降です（あと約 21 分）", stderr)

        # 30 分ちょうど（00:00:00）は、既存の判定どおり、まだ断る。
        code, _, _ = self.say_at(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc), discord)
        self.assertNotEqual(code, 0)
        self.assertEqual(discord.posts(), [])

        # 案内した時刻ちょうど（00:01:00）に試すと通る。
        code, _, stderr = self.say_at(datetime(2026, 12, 3, 15, 1, tzinfo=timezone.utc), discord)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(discord.posts()), 1)

    def test_say_limit_ignores_old_and_other_members_posts(self):
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in range(1, 10)]
        history.insert(0, message(100, "222", "プロデューサー", "発言", minutes_ago=0))
        history.append(message(101, BOT_ID, "社長", "古い発言", minutes_ago=31))
        discord = FakeDiscord(history)
        code, _, _ = self.run_command(say, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(len(discord.posts()), 1)

    def test_say_limit_can_be_changed_in_config(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_limit": 2})
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in range(1, 3)]
        discord = FakeDiscord(history)
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("上限 2 通", stderr)
        self.assertEqual(discord.posts(), [])

    def test_say_limit_counts_beyond_one_page(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "say_limit": 101})
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=1) for i in range(100)]
        discord = FakeDiscord(history, queued=[response(200, {"id": BOT_ID}), response(200, history)])
        discord.history = [message(200, BOT_ID, "社長", "発言", minutes_ago=2)]
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("101 通発言", stderr)
        self.assertTrue(any("before=99" in url for _, url, _, _ in discord.calls))

    def test_fails_when_token_is_not_in_keychain(self):
        self.keychain = subprocess.CompletedProcess([], 44, stdout="", stderr="not found")
        discord = FakeDiscord()
        code, _, stderr = self.run_command(say, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("キーチェーン", stderr)
        self.assertEqual(discord.calls, [])

    def test_rejects_unknown_member_and_channel(self):
        discord = FakeDiscord()
        code, _, stderr = self.run_command(
            say, ["--as", "nobody", "--channel", "会議室", "--text", "x"], discord
        )
        self.assertNotEqual(code, 0)
        self.assertIn("members/", stderr)

        code, _, stderr = self.run_command(
            say, ["--as", "president", "--channel", "屋上", "--text", "x"], discord
        )
        self.assertNotEqual(code, 0)
        self.assertIn("屋上", stderr)
        self.assertEqual(discord.calls, [])


    def test_refuses_when_history_is_empty(self):
        # READ_MESSAGE_HISTORY がないと、Discord は 403 ではなく空配列を返す。
        discord = FakeDiscord(history=[])
        for _ in range(11):
            code, _, stderr = self.run_command(say, self.ARGV, discord)
            self.assertNotEqual(code, 0)
            self.assertIn("履歴", stderr)
        self.assertEqual(discord.posts(), [])

    def test_lock_location_does_not_depend_on_environment(self):
        locations = []
        for _ in range(2):
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            environment = {name: directory.name for name in ("TMPDIR", "TEMP", "TMP", "HOME")}
            with mock.patch.dict(os.environ, environment), mock.patch.object(tempfile, "tempdir", None):
                locations.append(load_script("say").LOCK_DIR)
            self.assertNotIn(Path(directory.name).resolve(), locations[-1].resolve().parents)

        self.assertEqual(locations[0], locations[1])

    def test_concurrent_says_do_not_exceed_limit(self):
        history = [message(i, BOT_ID, "社長", "発言", minutes_ago=i) for i in range(1, 10)]
        discord = FakeDiscord(history, delay=0.05)
        codes = []
        with (
            mock.patch.object(common, "http_send", discord),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            threads = [
                threading.Thread(target=lambda: codes.append(say.main(self.ARGV)))
                for _ in range(2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(discord.posts()), 1)
        self.assertEqual(sorted(codes), [0, 1])


class ThreadSayTest(DiscordTestCase):
    """スレッドで会話するチャンネルでの say。"""

    BASE = ["--as", "president", "--channel", "会議室", "--text", "こんにちは"]

    def setUp(self):
        super().setUp()
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "thread_channels": ["会議室"]})

    def say(self, discord, *options, expect=0):
        code, stdout, stderr = self.run_command(say, self.BASE + list(options), discord)
        self.assertEqual(code != 0, expect != 0, stderr)
        return stdout, stderr

    def test_default_thread_channel_is_the_meeting_room(self):
        self.assertEqual(REAL_DEFAULT_THREAD_CHANNELS, ("会議室",))

    def test_refuses_to_post_directly_under_a_thread_channel(self):
        discord = FakeDiscord()
        _, stderr = self.say(discord, expect=1)

        self.assertIn("スレッドの中で会話します", stderr)
        for option in ("--new-thread", "--reply-to", "--thread"):
            self.assertIn(option, stderr)
        self.assertEqual(discord.calls, [])

    def test_channels_outside_thread_channels_accept_direct_posts(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "thread_channels": []})
        discord = FakeDiscord()
        self.say(discord)

        self.assertEqual(len(discord.posts()), 1)

    def test_rejects_invalid_thread_channels_in_config(self):
        for value in ("会議室", [1], {"会議室": True}):
            with self.subTest(value=value):
                self.write_config({"channels": {"会議室": CHANNEL_ID}, "thread_channels": value})
                discord = FakeDiscord()
                _, stderr = self.say(discord, expect=1)
                self.assertIn("thread_channels", stderr)
                self.assertEqual(discord.calls, [])

    def test_new_thread_posts_first_message_then_starts_thread_from_it(self):
        discord = FakeDiscord()
        stdout, _ = self.say(discord, "--new-thread", "デビュー曲の方向")

        writes = [(method, url) for method, url, _, _ in discord.calls if method != "GET"]
        self.assertEqual(
            writes,
            [
                ("POST", f"{common.API_BASE}/channels/{CHANNEL_ID}/messages"),
                ("POST", f"{common.API_BASE}/channels/{CHANNEL_ID}/messages/5001/threads"),
            ],
        )
        self.assertEqual(json.loads(discord.calls[-1][3]), {"name": "デビュー曲の方向"})
        self.assertEqual(discord.posts()[0]["allowed_mentions"], {"parse": ["users"]})
        self.assertIn("スレッドを作りました: 会議室 のスレッド「デビュー曲の方向」（スレッド ID 5001）", stdout)
        self.assertIn("投稿しました: 会議室（メッセージ ID 5001）", stdout)

    def test_new_thread_takes_back_first_message_when_thread_cannot_be_started(self):
        discord = FakeDiscord()
        discord.failures["start_thread"] = error(403, 50013, "Missing Permissions")
        stdout, stderr = self.say(discord, "--new-thread", "話題", expect=1)

        self.assertIn("スレッドを作る権限が足りません", stderr)
        self.assertIn("「公開スレッドの作成」", stderr)
        self.assertIn("取り消しました", stderr)
        self.assertEqual(len(discord.requests("DELETE", "/messages/5001")), 1)
        self.assertEqual([item["id"] for item in discord.history], ["1"])
        self.assertEqual(stdout, "")

    def test_new_thread_tells_when_first_message_could_not_be_taken_back(self):
        discord = FakeDiscord()
        discord.failures["start_thread"] = error(403, 50013, "Missing Permissions")
        discord.failures["delete"] = error(500, 0, "Internal Server Error")
        _, stderr = self.say(discord, "--new-thread", "話題", expect=1)

        self.assertIn("メッセージ ID 5001", stderr)
        self.assertIn("直下に残っています", stderr)
        self.assertIn("--reply-to 5001", stderr)

    def test_thread_by_id_posts_inside_the_thread(self):
        discord = FakeDiscord(threads=[thread(4000, "デビュー曲の方向")])
        stdout, _ = self.say(discord, "--thread", "4000")

        self.assertEqual(discord.requests("POST", "/messages"), [f"{common.API_BASE}/channels/4000/messages"])
        self.assertEqual(discord.posts()[0], {"content": "こんにちは", "allowed_mentions": {"parse": ["users"]}})
        self.assertIn("投稿しました: 会議室 のスレッド「デビュー曲の方向」（スレッド ID 4000）（メッセージ ID 5001）", stdout)

    def test_thread_by_name_finds_active_and_archived_threads(self):
        for name, thread_id in (("進行中の話題", "4000"), ("終わった話題", "4001")):
            with self.subTest(name=name):
                discord = FakeDiscord(
                    threads=[thread(4000, "進行中の話題"), thread(4002, "進行中の話題", parent="555")],
                    archived=[thread(4001, "終わった話題", archived=True, archived_minutes_ago=600)],
                )
                self.say(discord, "--thread", name)
                self.assertEqual(
                    discord.requests("POST", "/messages"), [f"{common.API_BASE}/channels/{thread_id}/messages"]
                )

    def test_thread_by_name_reads_all_pages_of_archived_threads(self):
        discord = FakeDiscord(
            archived=[
                thread(4000 + index, f"話題 {index}", archived=True, archived_minutes_ago=100 * (index + 1))
                for index in range(3)
            ]
        )
        discord.archived_page_size = 1
        self.say(discord, "--thread", "話題 2")

        self.assertEqual(discord.requests("POST", "/messages"), [f"{common.API_BASE}/channels/4002/messages"])

    def test_same_name_threads_are_listed_without_posting(self):
        discord = FakeDiscord(
            threads=[thread(4000, "新曲", last=snowflake(3))],
            archived=[thread(4001, "新曲", archived=True, archived_minutes_ago=600)],
        )
        _, stderr = self.say(discord, "--thread", "新曲", expect=1)

        self.assertIn("「新曲」という名前のスレッドが 2 つあります", stderr)
        self.assertIn("ID 4000（進行中", stderr)
        self.assertIn("ID 4001（アーカイブ済み", stderr)
        self.assertEqual(discord.posts(), [])

    def test_unknown_or_foreign_threads_are_refused_without_posting(self):
        cases = (
            ("無い名前", "という名前のスレッドはありません"),
            ("4999", "ID 4999 のスレッドはありません"),
            ("4002", "このチャンネルのスレッドではありません"),  # ほかのチャンネルのスレッド
            ("4003", "このチャンネルのスレッドではありません"),  # 非公開スレッド
            (CHANNEL_ID, "このチャンネルのスレッドではありません"),  # チャンネルそのもの
            ("非公開", "という名前のスレッドはありません"),
        )
        for spec, expected in cases:
            with self.subTest(spec=spec):
                discord = FakeDiscord(
                    threads=[thread(4002, "よその話題", parent="555"), thread(4003, "非公開", kind=12)]
                )
                _, stderr = self.say(discord, "--thread", spec, expect=1)
                self.assertIn(expected, stderr)
                self.assertEqual(discord.posts(), [])

    def test_reply_to_starts_thread_from_the_message_and_posts_inside(self):
        source = message(3000, "900", "オーナー", "ひみつの本文", minutes_ago=2)
        discord = FakeDiscord(history=[source])
        stdout, _ = self.say(discord, "--reply-to", "3000", "--thread-name", "新曲の相談")

        writes = [(method, url) for method, url, _, _ in discord.calls if method != "GET"]
        self.assertEqual(
            writes,
            [
                ("POST", f"{common.API_BASE}/channels/{CHANNEL_ID}/messages/3000/threads"),
                ("POST", f"{common.API_BASE}/channels/3000/messages"),
            ],
        )
        self.assertEqual(json.loads(discord.calls[-2][3]), {"name": "新曲の相談"})
        self.assertIn("スレッドを作りました: 会議室 のスレッド「新曲の相談」（スレッド ID 3000）", stdout)
        self.assertIn("投稿しました: 会議室 のスレッド「新曲の相談」", stdout)
        # チャンネルの直下には、答えを投稿しない。
        self.assertEqual([item["id"] for item in discord.history], ["3000"])

    def test_reply_to_default_thread_name_does_not_copy_the_message_text(self):
        source = message(3000, "900", "オーナー", "ひみつの本文", minutes_ago=2)
        source["timestamp"] = "2026-12-03T12:05:00+00:00"
        discord = FakeDiscord(history=[source])
        self.say(discord, "--reply-to", "3000")

        self.assertEqual(json.loads(discord.calls[-2][3]), {"name": "2026-12-03 21:05 の発言"})

    def test_reply_to_posts_into_the_existing_thread_of_the_message(self):
        source = message(3000, "900", "オーナー", "本文", minutes_ago=2)
        source["thread"] = thread(3000, "すでにある話題")
        discord = FakeDiscord(history=[source], threads=[source["thread"]])
        stdout, _ = self.say(discord, "--reply-to", "3000", "--thread-name", "使われない名前")

        self.assertEqual(discord.requests("POST", "/threads"), [])
        self.assertEqual(discord.requests("POST", "/messages"), [f"{common.API_BASE}/channels/3000/messages"])
        self.assertNotIn("スレッドを作りました", stdout)
        self.assertIn("スレッド「すでにある話題」", stdout)

    def test_reply_to_uses_thread_started_by_someone_else_in_the_meantime(self):
        # 発言には thread が付いていないが、作ろうとしたら「すでにある」と断られる場合。
        source = message(3000, "900", "オーナー", "本文", minutes_ago=2)
        discord = FakeDiscord(history=[source], threads=[thread(3000, "先に作られた話題")])
        stdout, _ = self.say(discord, "--reply-to", "3000")

        self.assertEqual(discord.requests("POST", "/messages"), [f"{common.API_BASE}/channels/3000/messages"])
        self.assertIn("スレッド「先に作られた話題」", stdout)

    def test_reply_to_unknown_message_is_refused_without_posting(self):
        discord = FakeDiscord()
        _, stderr = self.say(discord, "--reply-to", "3999", expect=1)

        self.assertIn("直下に、ID 3999 の発言はありません", stderr)
        self.assertEqual(discord.requests("POST", "/threads") + discord.posts(), [])

    def test_rejects_bad_option_combinations_before_sending(self):
        cases = (
            (["--thread", "4000", "--thread-name", "名前"], "--reply-to と一緒に"),
            (["--new-thread", " "], "スレッド名は 1〜100 文字"),
            (["--new-thread", "あ" * 101], "スレッド名は 1〜100 文字"),
            (["--reply-to", "3000", "--thread-name", "あ" * 101], "スレッド名は 1〜100 文字"),
            (["--reply-to", "名前"], "メッセージ ID（数字）"),
        )
        for options, expected in cases:
            with self.subTest(options=options):
                discord = FakeDiscord()
                _, stderr = self.say(discord, *options, expect=1)
                self.assertIn(expected, stderr)
                self.assertEqual(discord.calls, [])

    def test_targets_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            say.main(self.BASE + ["--new-thread", "話題", "--thread", "4000"])

    def test_max_chars_applies_inside_threads(self):
        discord = FakeDiscord(threads=[thread(4000, "話題")])
        argv = ["--as", "president", "--channel", "会議室", "--thread", "4000", "--text", "あ" * 301]
        code, _, stderr = self.run_command(say, argv, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("301 文字", stderr)
        self.assertEqual(discord.calls, [])

    def own_posts(self, count, minutes_ago=1):
        return [message(snowflake(minutes_ago), BOT_ID, "社長", "発言", minutes_ago) for _ in range(count)]

    def test_say_limit_counts_channel_and_all_its_threads_together(self):
        # 直下に 4 通、進行中のスレッドに 3 通、さっきアーカイブされたスレッドに 3 通で、合わせて 10 通。
        for options in (["--thread", "4002"], ["--new-thread", "次の話題"], ["--reply-to", "1"]):
            with self.subTest(options=options):
                discord = FakeDiscord(
                    history=self.own_posts(4) + [message(1, "900", "オーナー", "本文", minutes_ago=3)],
                    threads=[thread(4000, "話題 A", last=snowflake(1)), thread(4002, "話題 C", last=snowflake(40))],
                    archived=[thread(4001, "話題 B", archived=True, last=snowflake(5), archived_minutes_ago=2)],
                )
                discord.thread_history = {"4000": self.own_posts(3), "4001": self.own_posts(3, minutes_ago=5)}
                _, stderr = self.say(discord, *options, expect=1)

                self.assertIn("「会議室」とそのスレッドで直近 30 分に 10 通発言しています（上限 10 通）", stderr)
                self.assertEqual(discord.requests("POST", "/threads") + discord.posts(), [])

    def test_say_limit_allows_ninth_post_across_threads(self):
        discord = FakeDiscord(
            history=self.own_posts(4) + [message(1, "900", "オーナー", "本文", minutes_ago=3)],
            threads=[thread(4000, "話題 A", last=snowflake(1)), thread(4002, "話題 C", last=snowflake(1))],
        )
        discord.thread_history = {"4000": self.own_posts(3), "4002": self.own_posts(2)}
        self.say(discord, "--thread", "4002")

        self.assertEqual(len(discord.posts()), 1)

    def test_say_limit_does_not_read_threads_without_recent_posts(self):
        discord = FakeDiscord(
            threads=[thread(4000, "古い話題", last=snowflake(45)), thread(4001, "発言のない話題")],
            archived=[
                thread(4002, "少し前にアーカイブ", archived=True, last=snowflake(50), archived_minutes_ago=10),
                thread(4003, "ずっと前にアーカイブ", archived=True, last=snowflake(900), archived_minutes_ago=800),
            ],
        )
        discord.archived_page_size = 1
        self.say(discord, "--thread", "4000")

        # 履歴を読むのは直下だけ。アーカイブの一覧も、30 分より前のものが出たところでやめる。
        self.assertEqual(discord.requests("GET", "/messages"), [f"{common.API_BASE}/channels/{CHANNEL_ID}/messages"])
        self.assertEqual(len(discord.requests("GET", "/threads/archived/public")), 2)

    def test_say_limit_ignores_thread_starter_marks_and_other_members(self):
        self.write_config({"channels": {"会議室": CHANNEL_ID}, "thread_channels": ["会議室"], "say_limit": 2})
        mark = message(snowflake(1), BOT_ID, "社長", "", minutes_ago=1)
        mark["type"] = common.THREAD_STARTER_MESSAGE
        other = message(snowflake(1), "222", "プロデューサー", "発言", minutes_ago=1)
        discord = FakeDiscord(threads=[thread(4000, "話題", last=snowflake(1))])
        discord.thread_history = {"4000": [other, mark] + self.own_posts(1)}
        self.say(discord, "--thread", "4000")

        self.assertEqual(len(discord.posts()), 1)

    def test_new_thread_post_is_counted_once_not_as_channel_post_plus_thread_starter(self):
        # 実際の Discord の形: --new-thread の最初の 1 通は直下にあり（thread が付く）、
        # スレッドの先頭には、別の ID の印（種類 21、元の発言への参照）が同じ発言者で入る。
        history, threads, thread_history = [message(1, "900", "オーナー", "本文", minutes_ago=9)], [], {}
        for index in range(3):
            first = message(snowflake(8 - index), BOT_ID, "社長", "最初の 1 通", minutes_ago=8 - index)
            first["thread"] = {"id": first["id"]}
            mark = message(snowflake(8 - index), BOT_ID, "社長", "", minutes_ago=8 - index)
            mark["type"] = common.THREAD_STARTER_MESSAGE
            mark["message_reference"] = {"channel_id": CHANNEL_ID, "message_id": first["id"]}
            mark["referenced_message"] = first
            history.insert(0, first)
            threads.append(thread(first["id"], f"話題 {index}", last=snowflake(1)))
            thread_history[first["id"]] = self.own_posts(2) + [mark]
        discord = FakeDiscord(history=history, threads=threads)
        discord.thread_history = thread_history

        # 3 つの話題に 3 通ずつで 9 通。10 通目は通り、11 通目で断る。
        self.say(discord, "--thread", threads[0]["id"])
        _, stderr = self.say(discord, "--thread", threads[0]["id"], expect=1)

        self.assertEqual(len(discord.posts()), 1)
        self.assertIn("10 通発言しています（上限 10 通）", stderr)

    def test_empty_thread_does_not_block_the_first_post_in_it(self):
        discord = FakeDiscord(threads=[thread(4000, "話題", last=snowflake(1))])
        self.say(discord, "--thread", "4000")

        self.assertEqual(len(discord.posts()), 1)

    def test_missing_permission_to_post_in_threads_is_named(self):
        discord = FakeDiscord(threads=[thread(4000, "話題")])
        discord.failures["post"] = error(403, 50013, "Missing Permissions")
        _, stderr = self.say(discord, "--thread", "4000", expect=1)

        self.assertIn("スレッドに投稿する権限が足りません", stderr)
        self.assertIn("「スレッドでメッセージを送信」", stderr)
        self.assertIn("HTTP 403 Missing Permissions", stderr)

    def test_missing_permission_to_post_in_channel_is_named(self):
        discord = FakeDiscord()
        discord.failures["post"] = error(403, 50013, "Missing Permissions")
        _, stderr = self.say(discord, "--new-thread", "話題", expect=1)

        self.assertIn("「メッセージを送信」", stderr)
        self.assertEqual(discord.requests("POST", "/threads"), [])

    def test_rate_limit_is_honored_when_starting_a_thread(self):
        discord = FakeDiscord()
        discord.failures["start_thread"] = response(429, {"retry_after": 900})
        _, stderr = self.say(discord, "--new-thread", "話題", expect=1)

        self.assertIn("rate limit", stderr)
        self.assertEqual(self.sleeps, [])
        # 長い待ちを求められたら、取り消しのリクエストも送らない。
        self.assertEqual(discord.requests("DELETE", "/messages/5001"), [])
        self.assertIn("直下に残っています", stderr)


class ThreadReadTest(DiscordTestCase):
    ARGV = ["--as", "producer", "--channel", "会議室"]

    def test_lists_threads_with_id_name_last_post_time_and_status(self):
        last = [snowflake(5), snowflake(90)]
        discord = FakeDiscord(
            threads=[
                thread(4001, "進行中の話題", last=last[0]),
                thread(4002, "よその話題", parent="555"),
                thread(4003, "非公開", kind=12),
            ],
            archived=[thread(4000, "終わった\x1b[2J話題", archived=True, last=last[1], archived_minutes_ago=30)],
        )
        code, stdout, _ = self.run_command(read, self.ARGV + ["--threads"], discord)

        self.assertEqual(code, 0)
        times = [common.format_time(common.snowflake_time(value)) for value in last]
        self.assertEqual(
            stdout.splitlines(),
            [
                f"4001  最後の発言 {times[0]}  進行中  進行中の話題",
                f"4000  最後の発言 {times[1]}  アーカイブ済み  終わった\\x1b[2J話題",
            ],
        )

    def test_says_so_when_there_are_no_threads(self):
        _, stdout, _ = self.run_command(read, self.ARGV + ["--threads"], FakeDiscord())

        self.assertEqual(stdout, "スレッドはありません。\n")

    def test_reads_a_thread_with_the_message_it_started_from(self):
        mark = message(3001, BOT_ID, "社長", "", minutes_ago=4)
        mark["type"] = common.THREAD_STARTER_MESSAGE
        discord = FakeDiscord(
            history=[message(3000, "900", "オーナー", "話題の提示", minutes_ago=5)],
            threads=[thread(3000, "新曲の相談")],
        )
        discord.thread_history["3000"] = [
            message(3003, "222", "プロデューサー", "二番目", minutes_ago=1),
            message(3002, BOT_ID, "社長", "一番目", minutes_ago=2),
            mark,
        ]
        for spec in ("3000", "新曲の相談"):
            with self.subTest(spec=spec):
                code, stdout, _ = self.run_command(read, self.ARGV + ["--thread", spec, "--limit", "50"], discord)

                self.assertEqual(code, 0)
                lines = stdout.splitlines()
                self.assertEqual(lines[0], "スレッド ID 3000（進行中）: 新曲の相談")
                self.assertTrue(lines[1].endswith(" オーナー: 話題の提示"))
                self.assertTrue(lines[2].endswith(" 社長: 一番目"))
                self.assertTrue(lines[3].endswith(" プロデューサー: 二番目"))
                self.assertEqual(len(lines), 4)
                self.assertIn(f"{common.API_BASE}/channels/3000/messages?limit=50", [url for _, url, _, _ in discord.calls])

    def test_reads_a_thread_whose_first_message_is_gone(self):
        discord = FakeDiscord(threads=[thread(3000, "新曲の相談")])
        discord.thread_history["3000"] = [message(3002, BOT_ID, "社長", "一番目", minutes_ago=2)]
        code, stdout, _ = self.run_command(read, self.ARGV + ["--thread", "3000"], discord)

        self.assertEqual(code, 0)
        self.assertEqual(stdout.splitlines()[1], "（スレッドの元になった発言はありません）")
        self.assertTrue(stdout.splitlines()[2].endswith(" 社長: 一番目"))

    def test_same_name_threads_are_listed_instead_of_guessing(self):
        discord = FakeDiscord(threads=[thread(4000, "新曲"), thread(4001, "新曲")])
        code, stdout, stderr = self.run_command(read, self.ARGV + ["--thread", "新曲"], discord)

        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn("ID 4000", stderr)
        self.assertIn("ID 4001", stderr)

    def test_threads_and_thread_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            read.main(self.ARGV + ["--threads", "--thread", "4000"])

    def test_missing_permission_to_list_threads_is_named(self):
        discord = FakeDiscord()
        discord.failures["list_archived"] = error(403, 50001, "Missing Access")
        code, _, stderr = self.run_command(read, self.ARGV + ["--threads"], discord)

        self.assertNotEqual(code, 0)
        self.assertIn("「メッセージ履歴を読む」", stderr)

    def test_error_keeps_status_and_code_without_showing_the_token(self):
        discord = FakeDiscord()
        discord.failures["get_channel"] = error(403, 50001, f"Missing Access {TOKEN}")
        with mock.patch.object(common, "http_send", discord), self.assertRaises(common.DiscordError) as caught:
            common.Client(TOKEN).guild_of(CHANNEL_ID)

        self.assertEqual((caught.exception.status, caught.exception.code), (403, 50001))
        self.assertNotIn(TOKEN, str(caught.exception))


class ReadTest(DiscordTestCase):
    ARGV = ["--as", "producer", "--channel", "会議室"]

    def test_prints_oldest_first(self):
        history = [
            message(2, "222", "プロデューサー", "二番目", minutes_ago=1),
            message(1, BOT_ID, "社長", "一番目", minutes_ago=2),
        ]
        discord = FakeDiscord(history)
        code, stdout, _ = self.run_command(read, self.ARGV + ["--limit", "30"], discord)

        self.assertEqual(code, 0)
        lines = stdout.splitlines()
        time = common.sent_at(history[1]).astimezone(common.JST).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(lines[0], f"{time} 社長: 一番目")
        self.assertTrue(lines[1].endswith(" プロデューサー: 二番目"))
        method, url, headers, _ = discord.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, f"{common.API_BASE}/channels/{CHANNEL_ID}/messages?limit=30")
        self.assertEqual(headers["Authorization"], f"Bot {TOKEN}")

    def test_rejects_limit_over_100(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            read.main(["--as", "producer", "--channel", "会議室", "--limit", "101"])

    def test_shows_time_in_japan_time_regardless_of_local_timezone(self):
        history = [message(1, "222", "プロデューサー", "夜の発言", minutes_ago=0)]
        history[0]["timestamp"] = "2026-12-02T15:30:00.000000+00:00"
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            time.tzset()
            self.addCleanup(time.tzset)
            _, stdout, _ = self.run_command(read, self.ARGV, FakeDiscord(history))

        self.assertEqual(stdout, "2026-12-03 00:30 プロデューサー: 夜の発言\n")


    def test_makes_terminal_control_characters_visible(self):
        history = [
            message(1, "222", "偽\r\n名\x1b[2J", "本文\x1b]52;c;aGk=\x07\rおわり\u202e", minutes_ago=1),
        ]
        code, stdout, _ = self.run_command(read, self.ARGV, FakeDiscord(history))

        self.assertEqual(code, 0)
        for character in "\x1b\x07\r\u202e":
            self.assertNotIn(character, stdout)
        self.assertEqual(len(stdout.splitlines()), 1)
        self.assertIn("偽\\x0d\\x0a名\\x1b[2J: 本文\\x1b]52;c;aGk=\\x07\\x0dおわり\\u202e", stdout)

    def test_indents_continuation_lines(self):
        forged = "一行目\n2026-12-02 10:00 社長: にせの発言"
        history = [message(1, "222", "プロデューサー", forged, minutes_ago=1)]
        _, stdout, _ = self.run_command(read, self.ARGV, FakeDiscord(history))

        lines = stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1], "    2026-12-02 10:00 社長: にせの発言")


class RateLimitTest(DiscordTestCase):
    ARGV = ["--as", "producer", "--channel", "会議室"]

    def test_waits_retry_after_from_body_then_retries(self):
        limited = response(429, {"message": "rate limited", "retry_after": 1.5, "global": False})
        discord = FakeDiscord(queued=[limited, limited])
        code, _, _ = self.run_command(read, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [1.5, 1.5])
        self.assertEqual(len(discord.calls), 3)

    def test_waits_retry_after_header_when_body_has_none(self):
        limited = (429, {"Retry-After": "3"}, b"not json")
        discord = FakeDiscord(queued=[limited])
        code, _, _ = self.run_command(read, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [3.0])

    def test_gives_up_after_max_retries(self):
        limited = response(429, {"retry_after": 0.5})
        discord = FakeDiscord(queued=[limited] * (common.MAX_RETRIES + 1))
        code, _, stderr = self.run_command(read, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("429", stderr)
        self.assertEqual(len(discord.calls), common.MAX_RETRIES + 1)
        self.assertEqual(len(self.sleeps), common.MAX_RETRIES)

    def test_waits_reset_after_when_remaining_is_zero(self):
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "2.25"}
        discord = FakeDiscord(queued=[response(200, [], headers)])
        code, _, _ = self.run_command(read, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [2.25])

    def test_does_not_wait_when_requests_remain(self):
        headers = {"X-RateLimit-Remaining": "4", "X-RateLimit-Reset-After": "2.25"}
        discord = FakeDiscord(queued=[response(200, [], headers)])
        self.run_command(read, self.ARGV, discord)

        self.assertEqual(self.sleeps, [])

    def test_ignores_invalid_retry_after_in_body_and_uses_header(self):
        for bad in ("NaN", "Infinity", "-Infinity", "1e309", "-1", '"x"'):
            with self.subTest(retry_after=bad):
                self.sleeps.clear()
                body = ('{"retry_after": %s}' % bad).encode("utf-8")
                discord = FakeDiscord(queued=[(429, {"Retry-After": "2"}, body)])
                code, _, _ = self.run_command(read, self.ARGV, discord)

                self.assertEqual(code, 0)
                self.assertEqual(self.sleeps, [2.0])

    def test_waits_default_when_no_valid_retry_after(self):
        discord = FakeDiscord(queued=[(429, {"Retry-After": "nan"}, b'{"retry_after": NaN}')])
        code, _, _ = self.run_command(read, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [common.DEFAULT_RETRY_WAIT_SECONDS])

    def test_gives_up_when_retry_after_is_too_long(self):
        discord = FakeDiscord(queued=[response(429, {"retry_after": 1e300})])
        code, _, stderr = self.run_command(read, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("待ち時間", stderr)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(discord.calls), 1)

    def test_ignores_invalid_reset_after(self):
        for bad in ("nan", "inf", "-1", "x"):
            with self.subTest(reset_after=bad):
                self.sleeps.clear()
                headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": bad}
                discord = FakeDiscord(queued=[response(200, [], headers)])
                code, _, _ = self.run_command(read, self.ARGV, discord)

                self.assertEqual(code, 0)
                self.assertEqual(self.sleeps, [])

    def test_does_not_shorten_too_long_reset_after(self):
        # 最後のリクエストなら、縮めた待ちを入れずにそのまま終わる。
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "900"}
        discord = FakeDiscord(queued=[response(200, [], headers)])
        code, _, _ = self.run_command(read, self.ARGV, discord)

        self.assertEqual(code, 0)
        self.assertEqual(self.sleeps, [])

    def test_does_not_send_next_request_before_too_long_reset_after(self):
        # 1 ページ目が 100 通で残りが 0。リセットは 900 秒後なので、2 ページ目を送らない。
        history = [message(i, "222", "プロデューサー", "発言", minutes_ago=1) for i in range(100)]
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "900"}
        discord = FakeDiscord(queued=[response(200, {"id": BOT_ID}), response(200, history, headers)])
        argv = ["--as", "president", "--channel", "会議室", "--text", "こんにちは"]
        code, _, stderr = self.run_command(say, argv, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("900 秒", stderr)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(discord.calls), 2)
        self.assertEqual(discord.posts(), [])

    def blocked_client(self, *responses):
        """長い待ちを求める応答を受ける Client と、時計を進める関数を返す。"""
        clock = [1000.0]
        patcher = mock.patch.object(common.time, "monotonic", lambda: clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        discord = FakeDiscord(queued=responses)
        patcher = mock.patch.object(common, "http_send", discord)
        patcher.start()
        self.addCleanup(patcher.stop)

        def advance(seconds):
            clock[0] += seconds

        return common.Client(TOKEN), discord, advance

    def test_does_not_resend_before_long_retry_after_passes(self):
        # 429 で 900 秒待てと言われたら、同じ Client は 900 秒たつまで送らない（常駐の受信係の再試行）。
        client, discord, advance = self.blocked_client(response(429, {"retry_after": 900}))
        with self.assertRaises(common.DiscordError):
            client.channel_messages(CHANNEL_ID, 1)
        self.assertEqual(len(discord.calls), 1)

        for seconds in (10, 889):
            advance(seconds)
            with self.assertRaisesRegex(common.DiscordError, "次に送れるまで"):
                client.channel_messages(CHANNEL_ID, 1)
        self.assertEqual(len(discord.calls), 1)

        advance(2)
        self.assertEqual(len(client.channel_messages(CHANNEL_ID, 1)), 1)
        self.assertEqual(len(discord.calls), 2)
        self.assertEqual(self.sleeps, [])

    def test_records_long_retry_after_from_the_last_retry(self):
        # 再試行を使い切った最後の 429 が 900 秒待てと言う。その待ちも、次に送ってよい時刻として覚える。
        short = response(429, {"retry_after": 1})
        last = response(429, {"retry_after": 900, "global": True})
        client, discord, advance = self.blocked_client(*[short] * common.MAX_RETRIES, last)
        with self.assertRaisesRegex(common.DiscordError, "再試行でやめました"):
            client.channel_messages(CHANNEL_ID, 1)
        self.assertEqual(len(discord.calls), common.MAX_RETRIES + 1)
        self.assertEqual(self.sleeps, [1.0] * common.MAX_RETRIES)
        self.assertAlmostEqual(client.wait_seconds(), 900)

        advance(10)
        with self.assertRaisesRegex(common.DiscordError, "次に送れるまで"):
            client.channel_messages(CHANNEL_ID, 1)
        self.assertEqual(len(discord.calls), common.MAX_RETRIES + 1)

        advance(891)
        self.assertEqual(len(client.channel_messages(CHANNEL_ID, 1)), 1)
        self.assertEqual(len(discord.calls), common.MAX_RETRIES + 2)

    def test_sends_again_after_long_reset_after_passes(self):
        # 成功の応答で残り 0・リセットまで 900 秒。期限までは送らず、過ぎたらまた送れる。
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "900"}
        client, discord, advance = self.blocked_client(response(200, [], headers))
        self.assertEqual(client.channel_messages(CHANNEL_ID, 1), [])
        self.assertAlmostEqual(client.wait_seconds(), 900)

        advance(899)
        with self.assertRaisesRegex(common.DiscordError, "次に送れるまで"):
            client.channel_messages(CHANNEL_ID, 1)
        self.assertEqual(len(discord.calls), 1)

        advance(2)
        self.assertEqual(client.wait_seconds(), 0)
        self.assertEqual(len(client.channel_messages(CHANNEL_ID, 1)), 1)
        self.assertEqual(len(discord.calls), 2)
        self.assertEqual(self.sleeps, [])

    def test_reports_discord_error_without_token(self):
        discord = FakeDiscord(queued=[response(403, {"message": "Missing Access", "code": 50001})])
        code, _, stderr = self.run_command(read, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("HTTP 403 Missing Access", stderr)


class TokenSafetyTest(DiscordTestCase):
    ARGV = ["--as", "producer", "--channel", "会議室"]

    def test_rejects_token_with_newline_or_space(self):
        for bad in ("abc\ndef", "abc def", "abc\x1bdef", "あいう", "abc\\def", "abc/def", "abc'def"):
            with self.subTest(token=bad):
                self.keychain = subprocess.CompletedProcess([], 0, stdout=bad + "\n", stderr="")
                discord = FakeDiscord()
                code, _, stderr = self.run_command(read, self.ARGV, discord)

                self.assertNotEqual(code, 0)
                self.assertIn("キーチェーン", stderr)
                self.assertNotIn("abc", stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertEqual(discord.calls, [])

    def test_hides_token_that_exception_text_would_escape(self):
        # バックスラッシュを含む値は、例外の文面で repr になると形が変わり、置き換えをすり抜ける。
        bad = "abc\\def"
        self.keychain = subprocess.CompletedProcess([], 0, stdout=bad + "\n", stderr="")
        stderr = io.StringIO()
        error = OSError(22, "fake transport failure", bad)
        with (
            mock.patch.object(common._OPENER, "open", side_effect=error) as opened,
            contextlib.redirect_stderr(stderr),
        ):
            code = read.main(self.ARGV)

        self.assertNotEqual(code, 0)
        opened.assert_not_called()
        self.assertNotIn("abc", stderr.getvalue())

    def test_hides_token_in_discord_error_message(self):
        discord = FakeDiscord(queued=[response(401, {"message": f"bad token Bot {TOKEN}"})])
        code, _, stderr = self.run_command(read, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("HTTP 401", stderr)

    def test_hides_token_when_sending_fails(self):
        errors = (
            ValueError(f"Invalid header value b'Bot {TOKEN}'"),
            OSError(f"connection failed for Bot {TOKEN}"),
            RuntimeError(f"unexpected Bot {TOKEN}"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    mock.patch.object(common._OPENER, "open", side_effect=error),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = read.main(self.ARGV)

                self.assertNotEqual(code, 0)
                self.assertNotIn(TOKEN, stdout.getvalue() + stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())

    def test_never_sends_to_other_origins(self):
        for url in (
            "https://other.invalid/collect",
            "http://discord.com/api/v10/users/@me",
            "https://discord.com.other.invalid/api",
            "https://discord.com@other.invalid/api",
        ):
            with self.subTest(url=url), mock.patch.object(common._OPENER, "open") as opened:
                with self.assertRaises(common.DiscordError):
                    common.http_send("GET", url, {"Authorization": f"Bot {TOKEN}"}, None)
                opened.assert_not_called()


class RedirectTest(DiscordTestCase):
    """手元の 2 つのサーバーで、リダイレクト先にトークンが届かないことを確かめる。"""

    def serve(self, handler):
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_does_not_follow_redirects(self):
        collected = []

        class Collector(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                collected.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")

        other = self.serve(Collector)

        class Redirector(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"{other}/collect")
                self.send_header("Content-Length", "0")
                self.end_headers()

        origin = self.serve(Redirector)
        stderr = io.StringIO()
        with (
            mock.patch.object(common, "ALLOWED_ORIGIN", origin),
            mock.patch.object(common, "API_BASE", f"{origin}/api/v10"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            code = read.main(["--as", "producer", "--channel", "会議室"])

        self.assertNotEqual(code, 0)
        self.assertIn("リダイレクト", stderr.getvalue())
        self.assertEqual(collected, [])


if __name__ == "__main__":
    unittest.main()
