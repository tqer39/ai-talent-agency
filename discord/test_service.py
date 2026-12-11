"""service のテスト。launchctl と Orca の CLI は偽物にし、この Mac の launchd には触らない。

実行: python3 -m unittest discover -s discord -v
"""

import os
import plistlib
import signal
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import discord_common as common
import test_discord as base

service = base.load_script("service")

TOKEN = "fake-secret-" + "0123456789abcdef" * 3  # トークンらしい長い文字列（本物の形にはしない）
CONFIG = {
    "channels": {"会議室": "999"},
    "service": {"notify_bot": "一次請け", "notify_chat": "chat-1"},
}


def write_script(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class Temporary(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        for name, value in {
            "PLIST_DIR": str(self.dir / "LaunchAgents"),
            "LOG_DIR": str(self.dir / "Logs"),
            "STATE_PATH": self.dir / "Caches" / "service-state.json",
        }.items():
            patcher = mock.patch.object(service, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class RenderTest(unittest.TestCase):
    def render(self, **kwargs):
        options = dict(label="com.example.listen", command="run", keep_alive=True, log_name="service.log",
                       python="/opt/py/bin/python3", orca="/Apps/O&ca/bin/orca")
        options.update(kwargs)
        return service.render(**options)

    def test_fills_every_name(self):
        text = self.render()
        self.assertNotRegex(text, r"@[A-Z_]+@")
        data = plistlib.loads(text.encode())
        self.assertEqual(data["Label"], "com.example.listen")
        self.assertEqual(data["ProgramArguments"],
                         ["/opt/py/bin/python3", str(common.DISCORD_DIR / "service"), "run"])
        self.assertIs(data["KeepAlive"], True)
        self.assertIs(data["RunAtLoad"], True)
        self.assertEqual(data["ThrottleInterval"], 30)
        environment = data["EnvironmentVariables"]
        self.assertEqual(environment["ORCA_TERMINAL_HANDLE"], service.SENDER)
        # & を含むパスも、壊れずに入る。
        self.assertEqual(environment["ORCA_CLI_COMMAND"], "/Apps/O&ca/bin/orca")
        self.assertEqual(environment["PATH"].split(":")[:2], ["/opt/py/bin", "/Apps/O&ca/bin"])
        self.assertIn("/usr/bin", environment["PATH"].split(":"))
        self.assertEqual(data["StandardOutPath"], f"{service.LOG_DIR}/service.log")
        self.assertEqual(data["StandardErrorPath"], data["StandardOutPath"])

    def test_check_job_runs_once(self):
        data = plistlib.loads(self.render(command="check", keep_alive=False, log_name="check.log").encode())
        self.assertIs(data["KeepAlive"], False)
        self.assertEqual(data["ProgramArguments"][-1], "check")

    def test_template_has_no_personal_values(self):
        # ひな形はリポジトリに入るので、この Mac のパスを持たない。
        text = service.TEMPLATE.read_text(encoding="utf-8")
        self.assertNotIn(service.HOME, text)
        self.assertNotIn("/Users/", text)


class FailureCountTest(unittest.TestCase):
    def test_third_failure_in_window_notifies(self):
        state = {"failures": [], "last_notice": None}
        self.assertFalse(service.record_failure(state, 1000))
        self.assertFalse(service.record_failure(state, 1100))
        self.assertTrue(service.record_failure(state, 1200))
        self.assertEqual(state["last_notice"], 1200)

    def test_failures_spread_over_window_do_not_notify(self):
        state = {"failures": [], "last_notice": None}
        window = service.FAILURE_WINDOW_SECONDS
        self.assertFalse(service.record_failure(state, 0))
        self.assertFalse(service.record_failure(state, window - 1))
        # 最初の失敗は窓の外に出たので、数えるのは 2 回。
        self.assertFalse(service.record_failure(state, window + 1))
        self.assertEqual(state["failures"], [window - 1, window + 1])

    def test_notice_at_most_once_an_hour(self):
        state = {"failures": [], "last_notice": None}
        for at in (0, 10, 20):
            service.record_failure(state, at)
        self.assertEqual(state["last_notice"], 20)
        for at in range(30, 3600, 30):  # 続けて落ちても、1 時間のうちは起こさない
            self.assertFalse(service.record_failure(state, at))
        self.assertTrue(service.record_failure(state, 3620))
        self.assertEqual(state["last_notice"], 3620)

    def test_broken_state_starts_over(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("{壊れている", encoding="utf-8")
            with mock.patch.object(service, "STATE_PATH", path):
                self.assertEqual(service.load_state(), {"failures": [], "last_notice": None})
                service.save_state({"failures": [1.5], "last_notice": 2})
                self.assertEqual(service.load_state(), {"failures": [1.5], "last_notice": 2})


class TailTest(Temporary):
    def test_hides_outside_input_and_tokens(self):
        path = self.dir / "listen.err.log"
        Path(f"{path}.1").write_text("古い行\n", encoding="utf-8")
        path.write_text(
            "2026-12-12 10:00:00 会議室 スレッド「秘密の話題」（123） エラー: HTTP 500\n"
            f"エラー: {TOKEN}\n"
            "制御\x1b[31m文字\n",
            encoding="utf-8",
        )
        lines = service.safe_tail(str(path))
        text = "\n".join(lines)
        self.assertEqual(lines[0], "古い行")
        self.assertNotIn("秘密の話題", text)
        self.assertIn("スレッド「…」（123） エラー: HTTP 500", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("\x1b", text)

    def test_keeps_only_last_lines(self):
        path = self.dir / "listen.err.log"
        path.write_text("".join(f"{n}\n" for n in range(100)), encoding="utf-8")
        self.assertEqual(service.safe_tail(str(path), count=3), ["97", "98", "99"])

    def test_missing_log(self):
        self.assertEqual(service.safe_tail(str(self.dir / "none.log")), [])


class RotatingLogTest(Temporary):
    def test_rotates_and_keeps_one_generation(self):
        path = str(self.dir / "out.log")
        log = service.RotatingLog(path, limit=10)
        for chunk in (b"12345\n", b"67890\n", b"abcde\n", b"fghij\n"):
            log.write(chunk)
        log.close()
        self.assertEqual(Path(path).read_bytes(), b"fghij\n")
        self.assertEqual(Path(f"{path}.1").read_bytes(), b"abcde\n")
        self.assertFalse(os.path.exists(f"{path}.2"))


class LaunchctlTest(Temporary):
    def fake(self):
        calls = []

        def launchctl(*args):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        patcher = mock.patch.object(service, "launchctl", launchctl)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def args(self, *argv):
        parsed = mock.Mock(label="com.example.listen", dry_run=False)
        for key, value in argv:
            setattr(parsed, key, value)
        return parsed

    def test_install_writes_plist_and_bootstraps(self):
        calls = self.fake()
        with mock.patch.object(service, "orca_cli", return_value="/bin/orca"), \
                mock.patch("sys.stdout"):
            service.install(self.args())
        path = os.path.join(service.PLIST_DIR, "com.example.listen.plist")
        self.assertEqual(plistlib.loads(Path(path).read_bytes())["Label"], "com.example.listen")
        uid = os.getuid()
        self.assertEqual(calls, [("bootout", f"gui/{uid}/com.example.listen"), ("bootstrap", f"gui/{uid}", path)])
        self.assertTrue(os.path.isdir(service.LOG_DIR))

    def test_dry_run_changes_nothing(self):
        calls = self.fake()
        with mock.patch.object(service, "orca_cli", return_value="/bin/orca"), \
                mock.patch("sys.stdout") as out:
            service.install(self.args(("dry_run", True)))
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(service.PLIST_DIR))
        self.assertIn("com.example.listen", "".join(c.args[0] for c in out.write.call_args_list))

    def test_bootstrap_failure_is_reported(self):
        def launchctl(*args):
            return subprocess.CompletedProcess(args, 5 if args[0] == "bootstrap" else 0, "", "Input/output error")

        with mock.patch.object(service, "launchctl", launchctl), \
                mock.patch.object(service, "orca_cli", return_value="/bin/orca"):
            with self.assertRaisesRegex(common.DiscordError, "終了コード 5"):
                service.install(self.args())

    def test_uninstall_boots_out_and_removes(self):
        calls = self.fake()
        os.makedirs(service.PLIST_DIR)
        path = os.path.join(service.PLIST_DIR, "com.example.listen.plist")
        Path(path).write_text("x", encoding="utf-8")
        with mock.patch("sys.stdout"):
            service.uninstall(self.args())
        self.assertFalse(os.path.exists(path))
        self.assertEqual(calls, [("bootout", f"gui/{os.getuid()}/com.example.listen")])

    def test_status_lines_are_the_job_itself(self):
        printed = "gui/501/x = {\n\tstate = running\n\tpid = 12\n\tendpoints = {\n\t\tstate = active\n\t}\n}\n"
        with mock.patch.object(service, "launchctl",
                               return_value=subprocess.CompletedProcess([], 0, printed, "")):
            self.assertEqual(service.launchd_lines("x"), ["state = running", "pid = 12"])

    def test_label_must_be_plain(self):
        with self.assertRaises(common.DiscordError):
            service.check_label("../evil")


class RunTest(Temporary):
    """偽物の受信係と偽物の orca で、run を通しで動かす。"""

    def setUp(self):
        super().setUp()
        self.record = self.dir / "orca-calls.txt"
        self.orca = write_script(
            self.dir / "orca",
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" >> "{self.record}"\n'
            'while [ $# -gt 0 ]; do if [ "$1" = --body-file ]; then cat "$2" >> '
            f'"{self.record}"; fi; shift; done\n',
        )
        self.clock = [10000.0]
        for target, value in {
            "orca_cli": mock.Mock(return_value=self.orca),
            "now": lambda: self.clock[0],
        }.items():
            patcher = mock.patch.object(service, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(common, "load_config", return_value=CONFIG)
        patcher.start()
        self.addCleanup(patcher.stop)
        for number in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def listen(self, code):
        script = write_script(
            self.dir / f"listen-{code}",
            "#!/usr/bin/env python3\nimport sys\n"
            "print('2026-12-12 10:00:00 会議室 オーナー → president を起こしました')\n"
            f"print('エラー: スレッド「本文に近い名前」 {TOKEN}', file=sys.stderr)\n"
            f"sys.exit({code})\n",
        )
        return mock.patch.object(service, "LISTEN", Path(script))

    def run_once(self, code):
        with self.listen(code), mock.patch("sys.stderr"):
            return service.run_listen(None)

    def calls(self):
        return self.record.read_text(encoding="utf-8") if self.record.exists() else ""

    def test_writes_logs(self):
        self.assertEqual(self.run_once(0), 0)
        out = Path(service.LOG_DIR, service.OUT_LOG).read_text(encoding="utf-8")
        err = Path(service.LOG_DIR, service.ERR_LOG).read_text(encoding="utf-8")
        self.assertIn("president を起こしました", out)
        self.assertIn("エラー:", err)
        # 正常に終わったものは、失敗に数えない。
        self.assertEqual(service.load_state()["failures"], [])

    def test_wakes_after_third_failure_once_an_hour(self):
        for _ in range(2):
            self.assertEqual(self.run_once(1), 1)
            self.clock[0] += 60
        self.assertEqual(self.calls(), "")
        self.run_once(1)
        calls = self.calls()
        self.assertIn("--from\nmujin-geinou-listen\n", calls)
        self.assertIn("--to\nbot:一次請け\n", calls)
        self.assertIn("--chat\nchat-1\n", calls)
        self.assertIn("--type\nhandoff\n", calls)
        self.assertIn("直近 10 分に 3 回止まりました", calls)
        self.assertIn("最後の終了コード: 1", calls)
        self.assertNotIn(TOKEN, calls)
        self.assertNotIn("本文に近い名前", calls)
        # 本文のファイルは、送った後に残さない。
        self.assertEqual(calls.count("--body-file"), 1)

        self.record.unlink()
        for _ in range(10):  # 1 時間のうちは、続けて落ちても起こさない
            self.clock[0] += 300
            self.run_once(1)
        self.assertEqual(self.calls(), "")
        self.clock[0] += 600
        for _ in range(3):  # 1 時間たって、また 10 分に 3 回落ちたら、起こす
            self.clock[0] += 60
            self.run_once(1)
        self.assertEqual(self.calls().count("--type\nhandoff\n"), 1)
        self.assertIn("--type\nhandoff\n", self.calls())

    def test_no_notify_bot_means_no_wake(self):
        with mock.patch.object(common, "load_config", return_value={"channels": {}}):
            for _ in range(3):
                self.run_once(1)
        self.assertEqual(self.calls(), "")

    def test_cannot_start_counts_as_failure(self):
        with mock.patch.object(service, "LISTEN", self.dir / "none"), \
                mock.patch.object(service.sys, "executable", str(self.dir / "no-python")), \
                mock.patch("sys.stderr"):
            self.assertEqual(service.run_listen(None), 1)
        self.assertEqual(len(service.load_state()["failures"]), 1)


if __name__ == "__main__":
    unittest.main()
