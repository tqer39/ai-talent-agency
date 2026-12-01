"""say と read のテスト。HTTP とキーチェーンを差し替え、実際の Discord には接続しない。

実行: python3 -m unittest discover -s discord -v
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import tempfile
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

    def __init__(self, history=(), queued=()):
        self.history = list(history)  # 新しい順
        self.queued = list(queued)  # 先に返す応答（429 など）
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if self.queued:
            return self.queued.pop(0)
        if url.endswith("/users/@me"):
            return response(200, {"id": BOT_ID})
        if method == "POST":
            return response(200, {"id": "5000"})
        return response(200, self.history)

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

    def test_accepts_2000_characters(self):
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 2000]
        code, _, _ = self.run_command(say, argv, discord)

        self.assertEqual(code, 0)
        self.assertEqual(len(discord.posts()[0]["content"]), 2000)

    def test_rejects_more_than_2000_characters(self):
        discord = FakeDiscord()
        argv = ["--as", "president", "--channel", "会議室", "--text", "あ" * 2001]
        code, _, stderr = self.run_command(say, argv, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("2001 文字", stderr)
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


class ReadTest(DiscordTestCase):
    def test_prints_oldest_first(self):
        history = [
            message(2, "222", "プロデューサー", "二番目", minutes_ago=1),
            message(1, BOT_ID, "社長", "一番目", minutes_ago=2),
        ]
        discord = FakeDiscord(history)
        argv = ["--as", "producer", "--channel", "会議室", "--limit", "30"]
        code, stdout, _ = self.run_command(read, argv, discord)

        self.assertEqual(code, 0)
        lines = stdout.splitlines()
        time = common.sent_at(history[1]).astimezone().strftime("%Y-%m-%d %H:%M")
        self.assertEqual(lines[0], f"{time} 社長: 一番目")
        self.assertTrue(lines[1].endswith(" プロデューサー: 二番目"))
        method, url, headers, _ = discord.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, f"{common.API_BASE}/channels/{CHANNEL_ID}/messages?limit=30")
        self.assertEqual(headers["Authorization"], f"Bot {TOKEN}")

    def test_rejects_limit_over_100(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            read.main(["--as", "producer", "--channel", "会議室", "--limit", "101"])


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

    def test_reports_discord_error_without_token(self):
        discord = FakeDiscord(queued=[response(403, {"message": "Missing Access", "code": 50001})])
        code, _, stderr = self.run_command(read, self.ARGV, discord)

        self.assertNotEqual(code, 0)
        self.assertIn("HTTP 403 Missing Access", stderr)


if __name__ == "__main__":
    unittest.main()
