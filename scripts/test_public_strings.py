"""偽物だけで、検出・例外の境界と index の検査を確かめる。"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import check_public_strings as checker


class RulesTest(unittest.TestCase):
    def test_snowflake_boundaries(self):
        for length in (17, 18, 19, 20):
            with self.subTest(length=length):
                self.assertIn("snowflake", checker.kinds("x" + "1" * length + "x"))
        for length in (16, 21):
            self.assertNotIn("snowflake", checker.kinds("1" * length))

    def test_discord_addresses(self):
        for domain in ("discord" + ".com", "discordapp" + ".com", "discord" + ".gg",
                       "cdn.discordapp" + ".net", "canary.discord" + ".com",
                       "discord" + ".gift", "discord" + ".new", "discord" + ".media"):
            for prefix in ("https://", "http://", "//", ""):
                self.assertIn("discord-url", checker.kinds(prefix + domain + "/example"))
        self.assertNotIn("discord-url", checker.kinds("https://notdiscord" + ".com/example"))

    def test_synthetic_repository_name(self):
        name = "ai-talent-agency-" + "synthetic-fixture"
        self.assertIn("repository-name", checker.kinds(name))
        self.assertIn("repository-name", checker.kinds(name.upper()))
        self.assertNotIn("repository-name", checker.kinds("ai-talent-agency"))

    def test_json_and_percent_escaped_urls_are_detected(self):
        url = "https://discord" + ".gg/example"
        for value in (url.replace("/", "\\/"), url.replace("/", "%2F"),
                      url.replace("d", "%64")):
            self.assertIn("discord-url", checker.kinds(value))

    def test_unicode_encoded_content_and_git_line_numbers(self):
        for encoding in ("utf-8", "utf-16", "utf-32"):
            text = "\v\u2028\r\n" + "1" * 18
            self.assertEqual(['"fixture.txt":2: snowflake'],
                             checker.check({"fixture.txt": text.encode(encoding)}, {}))

    def test_hash_storage_cannot_contain_a_snowflake(self):
        self.assertFalse(checker.kinds(checker.digest("作り物")))
        self.assertTrue(all(len(part) == 8 for part in checker.digest("作り物").split(":")))

    def allowance(self, text="1" * 18, kind="snowflake", path="fixture.txt"):
        return {"path": path, "kind": kind, "sha256": checker.digest(text),
                "reason": "作り物の ID のテスト"}

    def test_allowance_follows_the_string_when_lines_move(self):
        text = "1" * 18
        allowances = checker.load_allowances(json.dumps([self.allowance()]))
        for content in (text, "\n\n" + text, "前 " + text + "\n" + text + " 後"):
            with self.subTest(content=content):
                self.assertEqual([], checker.check({"fixture.txt": content.encode()}, allowances))

    def test_allowance_is_bound_to_path_kind_and_string(self):
        text = "1" * 18
        allowances = checker.load_allowances(json.dumps([self.allowance()]))
        for files in ({"fixture.txt": ("1" * 17 + "2").encode()},
                      {"fixture.txt": (text + "1").encode()},
                      {"other.txt": text.encode()}, {}):
            with self.subTest(files=files):
                self.assertTrue(checker.check(files, allowances))

    def test_allowance_cannot_hide_another_string_on_the_same_line(self):
        text = "1" * 18
        allowances = checker.load_allowances(json.dumps([self.allowance()]))
        for line in (text + " " + "2" * 18, text + " https://discord" + ".gg/example",
                     text + " ai-talent-agency-" + "synthetic-fixture"):
            with self.subTest(line=line):
                self.assertEqual(1, len(checker.check({"fixture.txt": line.encode()}, allowances)))

    def test_url_allowance_is_by_host_and_path(self):
        host = "docs.discord" + ".com"
        allowances = checker.load_allowances(json.dumps(
            [self.allowance(host + "/developers/reference", "discord-url")]))
        for line in (f"[文書](https://{host}/developers/reference#image-data)",
                     f"https://{host.upper()}/developers/reference?x=1",
                     f"//{host}/developers/reference"):
            with self.subTest(line=line):
                self.assertEqual([], checker.check({"fixture.txt": line.encode()}, allowances))
        for line in (f"https://{host}/developers/other", f"https://{host}/developers",
                     "https://discord" + ".gg/developers/reference",
                     f"https://{host}/developers/reference/" + "1" * 18,
                     f"https://{host}/developers/Reference",
                     f"https://{host}/developers/reference.",
                     f"https://{host}/developers/reference_",
                     f"https://{host}/developers/reference`",
                     f"https://{host}/developers/referenceは",
                     f"https://{host}/developers/reference）で確かめた。"):
            with self.subTest(line=line):
                self.assertTrue(checker.check({"fixture.txt": line.encode()}, allowances))

    def test_unused_allowance_fails_without_exposing_values(self):
        text = "ai-talent-agency-" + "synthetic-fixture"
        allowances = checker.load_allowances(json.dumps([self.allowance(text, "repository-name")]))
        result = checker.check({"fixture.txt": b"safe"}, allowances)
        self.assertEqual(1, len(result))
        self.assertIn("例外が不要", result[0])
        self.assertNotIn(text, result[0])

    def test_malformed_or_duplicate_allowances_fail(self):
        for data in ({}, [self.allowance(), self.allowance()],
                     [dict(self.allowance(), kind="unknown")], [dict(self.allowance(), reason="")],
                     [dict(self.allowance(), line=1)], [{"skip": True}],
                     [dict(self.allowance(), sha256="bad")], [dict(self.allowance(), path="")]):
            with self.subTest(data=data):
                with self.assertRaises(checker.CheckError):
                    checker.load_allowances(json.dumps(data))

    def test_filenames_and_binary_content_are_checked_without_exposing_values(self):
        secret = "1" * 18
        result = checker.check({secret + ".txt": b"\x00" + secret.encode()}, {})
        self.assertEqual(2, len(result))
        self.assertNotIn(secret, "\n".join(result))


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        # 親プロセスが lefthook 内でも、テスト用の index とフックだけを使う。
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git("init", "-q")
        self.write(checker.ALLOWANCES, "[]\n")
        self.git("add", checker.ALLOWANCES)

    def git(self, *args):
        # 空の blob を作る hash-object --stdin が、開いたままの標準入力を待たないように閉じる。
        return subprocess.run(["git", *args], cwd=self.root, env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, check=True)

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def run_check(self, *args):
        return subprocess.run([sys.executable, str(Path(checker.__file__).resolve()), *args],
                              cwd=self.root, env=self.env, capture_output=True, text=True)

    def test_staged_bad_content_fails_even_when_worktree_is_clean(self):
        for text in ("1" * 18, "ai-talent-agency-" + "synthetic-fixture",
                     "https://discord" + ".gg/example"):
            self.write("fixture.txt", text)
            self.git("add", "fixture.txt")
            self.write("fixture.txt", "safe\n")
            result = self.run_check()
            self.assertEqual(1, result.returncode)
            self.assertIn('"fixture.txt":1:', result.stderr)
            self.assertNotIn(text, result.stderr)

    def test_unstaged_allowance_cannot_hide_staged_content(self):
        text = "1" * 18
        self.write("fixture.txt", text)
        self.git("add", "fixture.txt")
        entry = {"path": "fixture.txt", "kind": "snowflake",
                 "sha256": checker.digest(text), "reason": "作り物"}
        self.write(checker.ALLOWANCES, json.dumps([entry]))
        self.assertEqual(1, self.run_check().returncode)
        self.git("add", checker.ALLOWANCES)
        self.assertEqual(0, self.run_check().returncode)

    def test_clean_index_passes_and_untracked_content_is_not_committed(self):
        self.write("fixture.txt", "safe\n")
        self.git("add", "fixture.txt")
        self.write("untracked.txt", "1" * 18)
        self.assertEqual(0, self.run_check().returncode)

    def test_missing_allowances_and_skip_arguments_fail(self):
        self.assertEqual(1, self.run_check("--skip").returncode)
        self.git("rm", "--cached", "-f", checker.ALLOWANCES)
        self.assertEqual(1, self.run_check().returncode)

    def test_symlink_target_is_checked_without_reading_target(self):
        (self.root / "link").symlink_to("1" * 18)
        self.git("add", "link")
        self.assertEqual(1, self.run_check().returncode)

    def test_submodule_fails_instead_of_skipping_its_content(self):
        oid = self.git("hash-object", "-w", "--stdin").stdout.decode().strip()
        self.git("update-index", "--add", "--cacheinfo", "160000", oid, "module")
        self.assertEqual(1, self.run_check().returncode)

    def test_invalid_utf8_paths_fail_closed(self):
        oid = self.git("hash-object", "-w", "--stdin").stdout.strip()
        records = b""
        for suffix in (b"\x80", b"\x81"):
            records += b"100644 " + oid + b"\tfixture-" + suffix + b"\n"
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.root,
                       env=self.env, input=records, capture_output=True, check=True)
        result = self.run_check()
        self.assertEqual(1, result.returncode)
        self.assertIn("UTF-8", result.stderr)

    def test_unmerged_index_fails_closed(self):
        oid = self.git("hash-object", "-w", "--stdin").stdout.decode().strip()
        result = subprocess.run(["git", "update-index", "--index-info"], cwd=self.root,
                                env=self.env, input=f"100644 {oid} 1\tconflict.txt\n".encode(),
                                capture_output=True)
        self.assertEqual(0, result.returncode)
        self.assertEqual(1, self.run_check().returncode)


if __name__ == "__main__":
    unittest.main()
