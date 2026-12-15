"""sync のテスト。op と security を差し替え、実際の 1Password とキーチェーンには触らない。

実行: python3 -m unittest discover -s keychain -v
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(f"keychain_{name}", str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


sync = load_script("sync")
REAL_RUN_COMMAND = sync.run_command

# どれも作り物の値。
SERVICE_TOKEN = "ops_service-account-token-NOT-REAL"
VALUES = {
    "president": "value-president-NOT-REAL",
    "producer": "value-producer-NOT-REAL",
    "talent-01": "value-talent-01-NOT-REAL",
    "general-affairs": "value-general-affairs-NOT-REAL",
    "composer": "value-composer-NOT-REAL",
    "identity": "value-identity-NOT-REAL",
}
# 対応表（map.json）の、「まだ」（pending）ではない項目の件数。メンバーが増えたら VALUES に足す。
TOTAL = len(VALUES)
OLD_VALUE = "old-value-NOT-REAL"
DISCORD_SERVICE = "ai-talent-agency-discord"
OP_ITEM = (sync.OP_KEYCHAIN_SERVICE, sync.OP_KEYCHAIN_ACCOUNT)


def reference(member):
    return f"op://mujin-geinou/discord-{member}/credential"


class FakeSystem:
    """op と security の代わり。run_command と同じ引数を受け、同じ形で返す。"""

    def __init__(self):
        self.vault = {reference(member): value for member, value in VALUES.items()}
        self.keychain = {OP_ITEM: SERVICE_TOKEN}
        self.calls = []
        self.op_failure = None  # (終了コード, 標準エラー)
        self.read_failure = None  # (service, account) を読むと失敗する
        self.write_status = 0
        self.write_other_value = False

    def __call__(self, command, stdin_text=None, extra_env=None):
        self.calls.append((list(command), stdin_text, extra_env))
        if command[0] == "op":
            return self._op(command, extra_env)
        if command[:2] == ["security", "find-generic-password"]:
            return self._find(command)
        if command == ["security", "-i"]:
            return self._interactive(stdin_text)
        raise AssertionError(f"想定していないコマンド: {command[:2]}")

    def _op(self, command, extra_env):
        assert command[:3] == ["op", "read", "--no-newline"], command
        assert extra_env == {sync.OP_TOKEN_ENV: SERVICE_TOKEN}
        if self.op_failure:
            return self.op_failure[0], "", self.op_failure[1]
        target = command[3]
        if target not in self.vault:
            # 本物の op の文言に似せる。値が混ざった出力も表示されないことを確かめるため、値を入れる。
            return 1, "", f'[ERROR] "x" isn\'t an item in the "mujin-geinou" vault {SERVICE_TOKEN}'
        return 0, self.vault[target], ""

    def _find(self, command):
        assert command[2] == "-s" and command[4] == "-a" and command[6:] == ["-w"], command
        key = (command[3], command[5])
        if key == self.read_failure:
            return 36, "", f"security: 失敗 {self.keychain.get(key, '')}"
        if key not in self.keychain:
            return 44, "", "security: SecKeychainSearchCopyNext: The specified item could not be found"
        return 0, self.keychain[key] + "\n", ""

    def _interactive(self, stdin_text):
        assert stdin_text.endswith("\n") and stdin_text.count("\n") == 1, "1 行だけを渡すこと"
        # 本物の security -i と同じく、語の中の \ は次の 1 文字のエスケープ。
        words = shlex.split(stdin_text)
        assert words[:2] == ["add-generic-password", "-U"], words[:2]
        assert words[2] == "-s" and words[4] == "-a" and words[6] == "-w" and len(words) == 8, len(words)
        if self.write_status:
            return self.write_status, "", f"security: 失敗 {words[7]}"
        self.keychain[(words[3], words[5])] = "other-NOT-REAL" if self.write_other_value else words[7]
        return 0, "", ""

    def commands(self, name):
        return [call for call in self.calls if call[0][0] == name]

    def writes(self):
        return [call for call in self.calls if call[0] == ["security", "-i"]]


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        self.system = FakeSystem()
        self.secrets = [SERVICE_TOKEN, OLD_VALUE, *VALUES.values()]
        patcher = mock.patch.object(sync, "run_command", self.system)
        patcher.start()
        self.addCleanup(patcher.stop)
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(sync.OP_TOKEN_ENV, None)

    def run_sync(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = sync.main(list(argv))
        self.assert_no_leak(stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_no_leak(self, output):
        """どの実行でも、値が表示にも、コマンドの引数にも、自分の環境にも出ないこと。"""
        for secret in self.secrets:
            self.assertNotIn(secret, output)
            for command, _, extra_env in self.system.calls:
                self.assertNotIn(secret, " ".join(command))
                if command[0] != "op":
                    self.assertIsNone(extra_env)
        self.assertNotIn(sync.OP_TOKEN_ENV, os.environ)

    def use_map(self, items):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "map.json"
        path.write_text(json.dumps({"items": items}), encoding="utf-8")
        patcher = mock.patch.object(sync, "MAP_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self, member):
        return self.system.keychain.get((DISCORD_SERVICE, member))


class SyncTest(SyncTestCase):
    def test_copies_every_item(self):
        code, out, err = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        for member, value in VALUES.items():
            self.assertEqual(self.stored(member), value)
            self.assertIn(f"写しました: discord-{member}", out)
        self.assertIn(f"{TOTAL} 件のうち {TOTAL} 件を写しました。", out)
        self.assertEqual(len(self.system.commands("op")), TOTAL)

    def test_overwrites_existing_value(self):
        self.system.keychain[(DISCORD_SERVICE, "president")] = OLD_VALUE
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.stored("president"), VALUES["president"])

    def test_value_goes_through_stdin_not_arguments(self):
        self.run_sync()
        writes = self.system.writes()
        self.assertEqual(len(writes), TOTAL)
        self.assertIn(VALUES["president"], writes[0][1])

    def test_quotes_and_backslashes_survive(self):
        value = "a\\b\"c'd$e#f"
        self.secrets.append(value)
        self.system.vault[reference("president")] = value
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.stored("president"), value)

    def test_continues_after_one_item_fails(self):
        del self.system.vault[reference("producer")]
        code, out, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("discord-producer", err)
        self.assertIn("見つかりません", err)
        self.assertIn(reference("producer"), err)
        self.assertIsNone(self.stored("producer"))
        self.assertEqual(self.stored("talent-01"), VALUES["talent-01"])
        self.assertIn(f"{TOTAL} 件のうち {TOTAL - 1} 件を写しました。", out)


class CheckTest(SyncTestCase):
    def test_reports_match_mismatch_and_missing(self):
        self.system.keychain[(DISCORD_SERVICE, "president")] = VALUES["president"]
        self.system.keychain[(DISCORD_SERVICE, "producer")] = OLD_VALUE
        before = dict(self.system.keychain)
        code, out, _ = self.run_sync("--check")
        self.assertEqual(code, 1)
        self.assertIn("一致: discord-president", out)
        self.assertIn("不一致: discord-producer", out)
        self.assertIn("キーチェーンにない: discord-talent-01", out)
        self.assertIn("何も書いていません", out)
        self.assertEqual(self.system.keychain, before)
        self.assertEqual(self.system.writes(), [])

    def test_all_match(self):
        for member, value in VALUES.items():
            self.system.keychain[(DISCORD_SERVICE, member)] = value
        code, out, err = self.run_sync("--check")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn(f"一致 {TOTAL} 件", out)

    def test_missing_reference(self):
        del self.system.vault[reference("president")]
        code, _, err = self.run_sync("--check")
        self.assertEqual(code, 1)
        self.assertIn("見つかりません", err)


class ErrorTest(SyncTestCase):
    def assert_stops(self, expected, *argv):
        code, out, err = self.run_sync(*argv)
        self.assertEqual(code, 1)
        self.assertIn(expected, err)
        self.assertEqual(out, "")
        self.assertEqual(self.system.writes(), [])
        return err

    def test_service_account_token_missing(self):
        del self.system.keychain[OP_ITEM]
        err = self.assert_stops("サービスアカウントのトークンがありません")
        self.assertIn("keychain/README.md", err)
        self.assertEqual(self.system.commands("op"), [])

    def test_service_account_token_with_space(self):
        self.system.keychain[OP_ITEM] = "bad token-NOT-REAL"
        self.secrets.append("bad token-NOT-REAL")
        self.assert_stops("入れ直してください")
        self.assertEqual(self.system.commands("op"), [])

    def test_op_not_installed(self):
        def run(command, **kwargs):
            if command[0] == "security":
                return self.system(command, **kwargs)
            with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("op")):
                return REAL_RUN_COMMAND(command, **kwargs)

        with mock.patch.object(sync, "run_command", run):
            err = self.assert_stops("op コマンド（1Password CLI）がありません")
        self.assertIn("keychain/README.md", err)
        self.assertEqual(err.count("エラー"), 1)

    def test_rate_limit_stops_everything(self):
        self.system.op_failure = (1, f"[ERROR] Too many requests {SERVICE_TOKEN}")
        self.assert_stops("上限")
        self.assertEqual(len(self.system.commands("op")), 1)

    def test_other_op_failure_hides_output(self):
        self.system.op_failure = (1, f"[ERROR] something {SERVICE_TOKEN} {VALUES['president']}")
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("op の終了コード 1", err)
        self.assertIn("トークンが有効か", err)

    def test_rejects_bad_values(self):
        for value, expected in (
            ("", "空です"),
            ("two words-NOT-REAL", "改行か空白"),
            ("line-NOT-REAL\n", "改行か空白"),
            ("tab\there-NOT-REAL", "改行か空白"),
            ("全角-NOT-REAL", "ASCII"),
            ("bell\x07-NOT-REAL", "ASCII"),
        ):
            with self.subTest(value=repr(value)):
                self.system.calls.clear()
                self.system.keychain.pop((DISCORD_SERVICE, "president"), None)
                self.system.vault[reference("president")] = value
                if value:
                    self.secrets.append(value)
                code, _, err = self.run_sync()
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
                self.assertIn("写しませんでした", err)
                self.assertIsNone(self.stored("president"))
                self.assertEqual(len(self.system.writes()), TOTAL - 1)

    def line_length(self, member, value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("'", "\\'")
        line = f"add-generic-password -U -s {DISCORD_SERVICE} -a {member} -w {escaped}\n"
        return len(line.encode())

    def value_filling_line(self, member, length, character="x"):
        """コマンド 1 行全体が、ちょうど length バイトになる値を作る。"""
        per_character = self.line_length(member, character) - self.line_length(member, "")
        count, rest = divmod(length - self.line_length(member, ""), per_character)
        self.assertEqual(rest, 0)
        value = character * count
        self.secrets.append(value)
        return value

    def test_line_at_the_limit_is_written(self):
        value = self.value_filling_line("president", sync.MAX_SECURITY_LINE_BYTES)
        self.system.vault[reference("president")] = value
        code, _, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.stored("president"), value)

    def test_line_over_the_limit_is_rejected_before_security_runs(self):
        value = self.value_filling_line("president", sync.MAX_SECURITY_LINE_BYTES + 1)
        self.system.keychain[(DISCORD_SERVICE, "president")] = OLD_VALUE
        self.system.vault[reference("president")] = value
        code, out, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("discord-president", err)
        self.assertIn("長すぎ", err)
        self.assertIn("写しませんでした", err)
        self.assertEqual(self.stored("president"), OLD_VALUE)
        self.assertEqual(len(self.system.writes()), TOTAL - 1)
        self.assertIn(f"{TOTAL} 件のうち {TOTAL - 1} 件を写しました。", out)

    def test_limit_counts_the_escaped_line(self):
        # エスケープ前は上限に収まるが、エスケープすると 2 倍になって越える。
        value = self.value_filling_line("president", sync.MAX_SECURITY_LINE_BYTES + 1, character="'")
        self.assertLess(len(value) + self.line_length("president", ""), sync.MAX_SECURITY_LINE_BYTES)
        self.system.vault[reference("president")] = value
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("長すぎ", err)
        self.assertIsNone(self.stored("president"))
        self.assertEqual(len(self.system.writes()), TOTAL - 1)

    def test_limit_counts_names_from_the_map(self):
        # 値は短くても、対応表の名前が長いと 1 行に収まらない。
        item = {**MapTest.ITEM, "keychain_account": "a" * sync.MAX_SECURITY_LINE_BYTES}
        self.system.vault[item["op_reference"]] = "x-value-NOT-REAL"
        self.secrets.append("x-value-NOT-REAL")
        self.use_map([item])
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("長すぎ", err)
        self.assertEqual(self.system.writes(), [])

    def test_keychain_write_failure(self):
        self.system.write_status = 45
        code, out, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("書けません（security の終了コード 45）", err)
        self.assertIn(f"{TOTAL} 件のうち 0 件", out)

    def test_write_is_verified_by_reading_back(self):
        self.system.write_other_value = True
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("値が一致しません", err)

    def test_keychain_read_failure(self):
        self.system.keychain[(DISCORD_SERVICE, "president")] = OLD_VALUE
        self.system.read_failure = (DISCORD_SERVICE, "president")
        code, _, err = self.run_sync("--check")
        self.assertEqual(code, 1)
        self.assertIn("読めません（security の終了コード 36）", err)

    def test_unexpected_failure_shows_only_type_name(self):
        def explode(*args, **kwargs):
            raise RuntimeError(f"中身に値がある {SERVICE_TOKEN}")

        with mock.patch.object(sync, "run_command", explode):
            code, out, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err, "エラー: 想定外の失敗です（RuntimeError）。\n")


class MapTest(SyncTestCase):
    ITEM = {
        "name": "x-api-key",
        "op_reference": "op://mujin-geinou/x-api/credential",
        "keychain_service": "ai-talent-agency-x",
        "keychain_account": "api-key",
    }

    def assert_rejected(self, items, expected):
        self.use_map(items)
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn(expected, err)
        self.assertEqual(self.system.calls, [])

    def test_repository_map_has_the_three_discord_items(self):
        items = sync.load_map()
        self.assertEqual(
            [
                (item["op_reference"], item["keychain_service"], item["keychain_account"])
                for item in items
                if not item.get("pending")
            ],
            [(reference(member), DISCORD_SERVICE, member) for member in VALUES],
        )

    def test_pending_item_is_not_read_and_not_counted(self):
        """1Password にアイテムが無い項目。読まず、ほかの項目の結果だけで終了コードを決める。"""
        self.system.vault[self.ITEM["op_reference"]] = "x-value-NOT-REAL"
        self.secrets.append("x-value-NOT-REAL")
        pending = {
            "name": "discord-composer",
            "op_reference": reference("composer"),
            "keychain_service": DISCORD_SERVICE,
            "keychain_account": "composer",
            "pending": True,
        }
        self.use_map([self.ITEM, pending])

        code, out, err = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("まだ: discord-composer", out)
        self.assertIn("1 件のうち 1 件を写しました。", out)
        self.assertEqual(len(self.system.commands("op")), 1)
        self.assertIsNone(self.stored("composer"))

        code, out, err = self.run_sync("--check")
        self.assertEqual(code, 0)
        self.assertIn("まだ: discord-composer", out)
        self.assertIn("1 件を確かめました: 一致 1 件。", out)

    def test_all_pending_needs_no_service_account(self):
        """読む項目が無ければ、サービスアカウントのトークンも読まない。無くても失敗にしない。"""
        del self.system.keychain[OP_ITEM]
        self.use_map([dict(self.ITEM, pending=True)])
        for argv, summary in (((), "0 件のうち 0 件を写しました。"), (("--check",), "0 件を確かめました")):
            code, out, err = self.run_sync(*argv)
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("まだ: x-api-key", out)
            self.assertIn(summary, out)
        self.assertEqual(self.system.calls, [])

    def test_pending_does_not_hide_failures_of_other_items(self):
        pending = dict(self.ITEM, name="later", keychain_account="later", pending=True)
        self.use_map([self.ITEM, pending])
        code, _, err = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("x-api-key", err)

    def test_pending_must_be_true_or_false(self):
        self.assert_rejected([dict(self.ITEM, pending="yes")], "pending")

    def test_new_kind_of_item_can_be_added(self):
        self.system.vault[self.ITEM["op_reference"]] = "x-value-NOT-REAL"
        self.secrets.append("x-value-NOT-REAL")
        self.use_map([self.ITEM])
        code, out, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.system.keychain[("ai-talent-agency-x", "api-key")], "x-value-NOT-REAL")
        self.assertIn("1 件のうち 1 件を写しました。", out)

    def test_rejects_unsafe_strings(self):
        for key, value in (
            ("name", "has space"),
            ("op_reference", "mujin-geinou/x/credential"),
            ("op_reference", "op://mujin-geinou/x"),
            ("op_reference", "op://mujin-geinou/x y/credential"),
            ("keychain_service", "-w"),
            ("keychain_account", "a\nb"),
            ("keychain_account", 1),
        ):
            with self.subTest(key=key, value=value):
                self.assert_rejected([{**self.ITEM, key: value}], f"{key} が使えない形")

    def test_rejects_missing_key_and_empty_map(self):
        item = dict(self.ITEM)
        del item["op_reference"]
        self.assert_rejected([item], "op_reference が使えない形")
        self.assert_rejected([], "項目がありません")

    def test_rejects_service_account_slot_as_destination(self):
        item = {**self.ITEM, "keychain_service": sync.OP_KEYCHAIN_SERVICE}
        self.assert_rejected([item], "写し先にできません")

    def test_rejects_duplicates(self):
        other = {**self.ITEM, "name": "other"}
        self.assert_rejected([self.ITEM, other], "重なっています")


class RunCommandTest(unittest.TestCase):
    """差し替えていない run_command そのもの。害のないコマンドだけを動かす。"""

    SHOW = "import os, sys; sys.stdout.write(os.environ.get('OP_SERVICE_ACCOUNT_TOKEN', 'なし'))"
    DUMP = "import json, os, sys; json.dump(dict(os.environ), sys.stdout)"

    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(sync.OP_TOKEN_ENV, None)

    def child_environment(self, **kwargs):
        command = [sys.executable, "-c", self.DUMP]
        status, output, _ = sync.run_command(command, **kwargs)
        self.assertEqual(status, 0)
        return json.loads(output)

    def test_extra_env_reaches_only_that_child(self):
        command = [sys.executable, "-c", self.SHOW]
        result = sync.run_command(command, extra_env={sync.OP_TOKEN_ENV: SERVICE_TOKEN})
        self.assertEqual(result, (0, SERVICE_TOKEN, ""))
        self.assertNotIn(sync.OP_TOKEN_ENV, os.environ)
        self.assertEqual(sync.run_command(command), (0, "なし", ""))

    def test_parent_credentials_do_not_reach_children(self):
        parent = {
            "OP_CONNECT_HOST": "https://connect.invalid",
            "OP_CONNECT_TOKEN": "connect-token-NOT-REAL",
            "OP_SERVICE_ACCOUNT_TOKEN": "parent-token-NOT-REAL",
            "OP_SESSION_example": "session-NOT-REAL",
            "OP_ACCOUNT": "example",
            "AWS_SECRET_ACCESS_KEY": "aws-NOT-REAL",
            "DISCORD_TOKEN": "discord-NOT-REAL",
        }
        os.environ.update(parent)
        before = dict(os.environ)

        # security のように、何も足さない子: 親の認証情報が 1 つも渡らない。
        plain = self.child_environment()
        for name in parent:
            self.assertNotIn(name, plain)
        self.assertEqual([name for name in plain if name.startswith("OP_")], [])

        # op のように、トークンを足す子: OP_ で始まるのは、渡したトークンだけ。
        with_token = self.child_environment(extra_env={sync.OP_TOKEN_ENV: SERVICE_TOKEN})
        self.assertEqual(
            {name: value for name, value in with_token.items() if name.startswith("OP_")},
            {sync.OP_TOKEN_ENV: SERVICE_TOKEN},
        )
        for name in ("AWS_SECRET_ACCESS_KEY", "DISCORD_TOKEN"):
            self.assertNotIn(name, with_token)

        self.assertEqual(dict(os.environ), before)

    def test_children_get_only_the_listed_variables(self):
        os.environ["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        os.environ["HOME"] = os.environ.get("HOME", "/tmp")
        os.environ["SOMETHING_ELSE"] = "x"
        child = self.child_environment()
        self.assertEqual(child["PATH"], os.environ["PATH"])
        self.assertEqual(child["HOME"], os.environ["HOME"])
        self.assertNotIn("SOMETHING_ELSE", child)

    def test_stdin_text_is_passed(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"]
        self.assertEqual(sync.run_command(command, stdin_text="abc\n"), (0, "ABC\n", ""))

    def test_missing_command(self):
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("security")):
            with self.assertRaises(sync.StopSync) as caught:
                sync.run_command(["security", "-i"], stdin_text="x\n")
        self.assertIn("security コマンドがありません", str(caught.exception))

    def test_timeout_hides_output(self):
        error = subprocess.TimeoutExpired(["op", "read"], 60, output=SERVICE_TOKEN)
        with mock.patch.object(subprocess, "run", side_effect=error):
            with self.assertRaises(sync.StopSync) as caught:
                sync.run_command(["op", "read", "--no-newline", reference("president")])
        self.assertNotIn(SERVICE_TOKEN, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
