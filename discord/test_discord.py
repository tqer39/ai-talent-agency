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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import discord_common as common

HERE = Path(__file__).resolve().parent
TOKEN = "test-token-not-real"
BOT_ID = "111"
CHANNEL_ID = "999"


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


class FakeDiscord:
    """http_send の代わり。履歴を持ち、受けたリクエストを記録する。"""

    def __init__(self, history=None, queued=(), delay=0):
        if history is None:
            history = [message(1, "222", "プロデューサー", "やあ", minutes_ago=5)]
        self.history = list(history)  # 新しい順
        self.queued = list(queued)  # 先に返す応答（429 など）
        self.delay = delay  # 履歴を返すまでの遅れ（同時実行の再現用）
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if self.queued:
            return self.queued.pop(0)
        if url.endswith("/users/@me"):
            return response(200, {"id": BOT_ID})
        if method == "POST":
            self.history.insert(0, message(5000, BOT_ID, "社長", "投稿", minutes_ago=0))
            return response(200, {"id": "5000"})
        history = list(self.history)
        if self.delay:
            threading.Event().wait(self.delay)
        return response(200, history)

    def posts(self):
        return [json.loads(body) for method, _, _, body in self.calls if method == "POST"]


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
        self.assertIn("before=99", discord.calls[-1][1])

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
