"""check のテスト。一時フォルダに小さなリポジトリを作る。実際のリポジトリの中身には頼らない。

実行: python3 -m unittest discover -s ledger -v
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(f"ledger_{name}", str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


check = load_script("check")

MEMBERS = ("alpha", "beta")


def member_file(member, head="v0.2", last="v0.2"):
    return (
        f"# {member}\n\n## 型番と版\n\n{member} {head}\n\n説明の文。\n\n"
        f"## 履歴\n\n- v0.1 / 2026-01-01 / 性格 / お題 / [記録](../meetings/2026-01-01-first.md)\n"
        f"- {last} / 2026-01-02 / 目標 / お題 / [記録](../meetings/2026-01-01-first.md)\n\n"
        "## やってよいこと\n\n- 仕事をする。\n"
    )


def accounts_file(members):
    rows = "".join(f"| {m} | discord | 未確認 |\n" for m in members)
    return f"# アカウント\n\n| 型番 | サービス | 表示名 |\n| --- | --- | --- |\n{rows}"


def channels_file(names):
    rows = "".join(f"| {n} | 未確認 |\n" for n in names)
    return f"# チャンネル\n\n| 名前 | 役割 |\n| --- | --- |\n{rows}\n## 決め方\n\n1. 案。\n"


def good_files():
    """食い違いの無い、小さなリポジトリの中身。"""
    return {
        "README.md": "# 見本\n\n[会社](company/)、[ルール](company/rules.md#予算)、[外](https://example.com/)、[見出し](#見本)\n",
        "company/rules.md": "# ルール\n\n## 予算\n\n[戻る](../README.md)\n",
        "members/alpha.md": member_file("alpha"),
        "members/beta.md": member_file("beta"),
        "keychain/map.json": json.dumps(
            {
                "items": [
                    {"keychain_service": "ai-talent-agency-discord", "keychain_account": m}
                    for m in MEMBERS
                ]
                + [{"keychain_service": "other-service", "keychain_account": "x-api"}]
            }
        ),
        "discord/config.example.json": json.dumps(
            {
                "channels": {"会議室": "0", "一般": "0"},
                "listen": {"orca_bots": {m: "<ボット名>" for m in MEMBERS}},
            },
            ensure_ascii=False,
        ),
        "avatar/ledger.json": json.dumps({"members": {m: {"kind": "provisional"} for m in MEMBERS}}),
        "ledger/accounts.md": accounts_file(MEMBERS),
        "ledger/channels.md": channels_file(["会議室", "一般"]),
        "canon/history.md": "# 正史\n\n書き方の説明。\n\n- 2026-01-01: 設立した。\n- 2026-01-01: 同じ日の出来事。\n- 2026-01-02: 次の日の出来事。\n",
        "meetings/README.md": (
            "# 会議記録\n\n## 記録\n\n- [2026-01-01 最初の会議](2026-01-01-first.md)\n\n"
            "## ひな形\n\n```markdown\n[見本](none.md)\n```\n\n`[見本](none.md)` と書く。\n"
        ),
        "meetings/2026-01-01-first.md": "# 最初の会議\n",
    }


class CheckTest(unittest.TestCase):
    def setUp(self):
        # フックの中などで GIT_DIR や GIT_INDEX_FILE が渡されていると、
        # 一時フォルダではなく呼び出し元のリポジトリを触ってしまうので、外す。
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        for path, text in good_files().items():
            self.write(path, text)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def write(self, path, text, track=True):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        if track:
            self.git("add", "--", path)

    def outside(self, text):
        """リポジトリの外に作ったファイルのパスを返す。"""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target = Path(temp.name) / "outside.md"
        target.write_text(text, encoding="utf-8")
        return target

    def symlink(self, path, target):
        """path を target への symlink にして、追跡する。"""
        link = self.root / path
        if link.exists():
            link.unlink()
        link.symlink_to(target)
        self.git("add", "--", path)

    def remove(self, path):
        self.git("rm", "-q", "--cached", "--", path)
        (self.root / path).unlink()

    def problems(self):
        return check.find_problems(self.root)[0]

    def assert_one(self, *words):
        """食い違いが 1 件だけで、その行に words が全部入っていること。"""
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        for word in words:
            self.assertIn(word, problems[0])

    def run_main(self):
        stdout = io.StringIO()
        with mock.patch.object(check, "ROOT", self.root), contextlib.redirect_stdout(stdout):
            code = check.main([])
        return code, stdout.getvalue()

    # そろっている場合

    def test_no_problems(self):
        self.assertEqual(check.find_problems(self.root), ([], []))

    def test_main_returns_zero_when_everything_matches(self):
        code, stdout = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "食い違いはありません。\n")

    def test_main_prints_one_line_per_problem_and_returns_nonzero(self):
        self.write("ledger/accounts.md", accounts_file(["alpha"]))
        self.write("ledger/channels.md", channels_file(["会議室"]))
        code, stdout = self.run_main()
        self.assertEqual(code, 1)
        lines = stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.startswith("食い違い: ") for line in lines[:2]))
        self.assertEqual(lines[2], "2 件の食い違いがあります。")

    def test_does_not_change_any_file(self):
        self.write("ledger/accounts.md", accounts_file(["alpha"]))
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.run_main()
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_untracked_files_are_not_read(self):
        # 直下にあるほかの worktree のフォルダなど、追跡されていないものは見ない。
        self.write("other-worktree/members/gamma.md", member_file("gamma"), track=False)
        self.write("other-worktree/README.md", "[切れている](none.md)\n", track=False)
        self.write("meetings/2026-01-05-untracked.md", "# 追跡されていない\n", track=False)
        self.assertEqual(self.problems(), [])

    def test_main_returns_two_outside_a_repository(self):
        with tempfile.TemporaryDirectory() as temp:
            stderr = io.StringIO()
            with mock.patch.object(check, "ROOT", Path(temp)), contextlib.redirect_stderr(stderr):
                with mock.patch.dict("os.environ", {"GIT_CEILING_DIRECTORIES": str(Path(temp).parent)}):
                    code = check.main([])
        self.assertEqual(code, 2)
        self.assertIn("git ls-files", stderr.getvalue())

    def test_main_returns_two_when_git_cannot_run(self):
        stderr = io.StringIO()
        with mock.patch.object(check, "ROOT", self.root), contextlib.redirect_stderr(stderr):
            with mock.patch.object(check.subprocess, "run", side_effect=PermissionError("denied")):
                code = check.main([])
        self.assertEqual(code, 2)
        self.assertIn("PermissionError", stderr.getvalue())

    def test_inherited_git_environment_is_not_used(self):
        self.assertFalse([name for name in os.environ if name.startswith("GIT_")])

    # 型番

    def test_member_missing_from_keychain_map(self):
        self.write(
            "keychain/map.json",
            json.dumps({"items": [{"keychain_service": "ai-talent-agency-discord", "keychain_account": "alpha"}]}),
        )
        self.assert_one("型番", "beta", "keychain/map.json")

    def test_member_missing_from_orca_bots(self):
        self.write(
            "discord/config.example.json",
            json.dumps({"channels": {"会議室": "0", "一般": "0"}, "listen": {"orca_bots": {"alpha": "x"}}}),
        )
        self.assert_one("型番", "beta", "listen.orca_bots")

    def test_member_missing_from_avatar_ledger(self):
        self.write("avatar/ledger.json", json.dumps({"members": {"alpha": {}}}))
        self.assert_one("型番", "beta", "avatar/ledger.json")

    def test_member_missing_from_accounts(self):
        self.write("ledger/accounts.md", accounts_file(["alpha"]))
        self.assert_one("型番", "beta", "ledger/accounts.md")

    def test_extra_member_in_accounts(self):
        self.write("ledger/accounts.md", accounts_file(["alpha", "beta", "gamma"]))
        self.assert_one("型番", "gamma", "members/ に無い")

    def test_new_member_file_is_missing_everywhere_else(self):
        self.write("members/gamma.md", member_file("gamma"))
        problems = self.problems()
        self.assertEqual(len(problems), 4, problems)
        self.assertTrue(all("gamma" in p for p in problems))

    def test_missing_avatar_ledger_is_a_note_not_a_problem(self):
        self.remove("avatar/ledger.json")
        problems, notes = check.find_problems(self.root)
        self.assertEqual(problems, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("avatar/ledger.json", notes[0])
        code, stdout = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("確かめていない: ", stdout)

    def test_missing_accounts_file_is_a_problem(self):
        self.remove("ledger/accounts.md")
        self.assert_one("型番", "ledger/accounts.md が無い")

    def test_broken_json_is_a_problem(self):
        self.write("keychain/map.json", "{")
        self.assert_one("型番", "keychain/map.json", "JSON")

    def test_unexpected_json_shape_is_a_problem(self):
        self.write("avatar/ledger.json", json.dumps({"alpha": {}}))
        self.assert_one("型番", "avatar/ledger.json", "形が違う")

    def test_non_string_member_ids_are_a_problem(self):
        config = {"channels": {"会議室": "0", "一般": "0"}, "listen": {"orca_bots": ["retired-bot", None]}}
        self.write("discord/config.example.json", json.dumps(config, ensure_ascii=False))
        self.assert_one("型番", "listen.orca_bots", "形が違う")

    def test_missing_avatar_ledger_link_is_not_a_problem(self):
        self.remove("avatar/ledger.json")
        self.write("company/rules.md", "[アイコンの台帳](../avatar/ledger.json)\n")
        self.assertEqual(self.problems(), [])

    # 版

    def test_version_differs_from_last_history_line(self):
        self.write("members/alpha.md", member_file("alpha", head="v0.3", last="v0.2"))
        self.assert_one("版", "members/alpha.md", "v0.3", "v0.2")

    def test_version_line_missing(self):
        self.write("members/alpha.md", "# alpha\n\n## 型番と版\n\n## 履歴\n\n- v0.1 / 2026-01-01\n")
        self.assert_one("版", "members/alpha.md", "型番と版")

    def test_history_section_empty(self):
        self.write("members/alpha.md", "# alpha\n\n## 型番と版\n\nalpha v0.1\n\n## 履歴\n\n## 次\n")
        self.assert_one("版", "members/alpha.md", "履歴")

    def test_model_name_differs_from_file_name(self):
        self.write("members/alpha.md", member_file("alpha").replace("alpha v0.2", "alfa v0.2"))
        self.assert_one("版", "members/alpha.md", "alfa")

    # 正史

    def test_history_item_without_date(self):
        self.write("canon/history.md", "# 正史\n\n- 2026-01-01: 設立した。\n- 日付の無い項目。\n")
        self.assert_one("正史", "4 行目")

    def test_history_item_with_impossible_date(self):
        self.write("canon/history.md", "# 正史\n\n- 2026-02-30: ありえない日付。\n")
        self.assert_one("正史", "3 行目")

    def test_history_item_out_of_order(self):
        self.write("canon/history.md", "# 正史\n\n- 2026-01-02: 後の日。\n- 2026-01-01: 前の日。\n")
        self.assert_one("正史", "4 行目", "2026-01-01", "2026-01-02")

    # 会議記録

    def test_meeting_file_not_listed(self):
        self.write("meetings/2026-01-03-second.md", "# 2 回目\n")
        self.assert_one("会議記録", "meetings/2026-01-03-second.md", "「記録」に無い")

    def test_listed_meeting_file_missing(self):
        self.remove("meetings/2026-01-01-first.md")
        problems = self.problems()
        self.assertTrue(any(p.startswith("会議記録: ") and "2026-01-01-first.md" in p for p in problems), problems)

    def test_meetings_readme_without_list_heading(self):
        self.write("meetings/README.md", "# 会議記録\n")
        self.assert_one("会議記録", "「記録」の見出し")

    # リンク

    def test_broken_link(self):
        self.write("company/rules.md", "# ルール\n\n1 行目。\n[無い](../members/none.md)\n")
        self.assert_one("リンク", "company/rules.md", "4 行目", "../members/none.md")

    def test_broken_link_with_heading(self):
        self.write("company/rules.md", "[無い](none.md#見出し)\n")
        self.assert_one("リンク", "none.md#見出し")

    def test_link_to_untracked_file_is_broken(self):
        self.write("company/local.md", "# 追跡されていない\n", track=False)
        self.write("company/rules.md", "[追跡されていない](local.md)\n")
        self.assert_one("リンク", "local.md")

    def test_link_to_directory_outside_repository_is_broken(self):
        self.write("company/rules.md", "[外](../../outside/)\n")
        self.assert_one("リンク", "../../outside/")

    def test_http_heading_and_code_links_are_skipped(self):
        self.write(
            "company/rules.md",
            "[外](http://example.com/none.md) [メール](mailto:someone@example.com) [見出し](#none)\n"
            "`[コード](none.md)`\n\n```text\n[コード](none.md)\n```\n",
        )
        self.assertEqual(self.problems(), [])

    def test_link_to_tracked_file_missing_from_worktree_is_broken(self):
        # Markdown でない添付は本文を読まないので、リンクの側で実体を確かめる。
        self.write("company/attachment.txt", "添付\n")
        self.write("company/rules.md", "[添付](attachment.txt)\n")
        self.assertEqual(self.problems(), [])
        (self.root / "company/attachment.txt").unlink()
        self.assert_one("リンク", "company/rules.md", "attachment.txt")

    def test_link_to_tracked_directory_missing_from_worktree_is_broken(self):
        self.write("files/attachment.txt", "添付\n")
        self.write("company/rules.md", "[フォルダ](../files/)\n")
        self.assertEqual(self.problems(), [])
        (self.root / "files/attachment.txt").unlink()
        (self.root / "files").rmdir()
        self.assert_one("リンク", "../files/")

    def test_link_to_tracked_symlink_is_broken(self):
        self.symlink("company/attachment.txt", self.outside("添付\n"))
        self.write("company/rules.md", "[添付](attachment.txt)\n")
        self.assert_one("リンク", "attachment.txt")

    def test_broken_link_with_title(self):
        self.write("company/rules.md", "[無い](none.md \"題\") [ある](../README.md '題') [無い](<none2.md>)\n")
        problems = self.problems()
        self.assertEqual(len(problems), 2, problems)
        self.assertIn("none.md", problems[0])
        self.assertIn("none2.md", problems[1])

    def test_listed_meeting_link_with_title(self):
        self.write(
            "meetings/README.md",
            "# 会議記録\n\n## 記録\n\n- [2026-01-01 最初の会議](2026-01-01-first.md \"最初\")\n",
        )
        self.assertEqual(self.problems(), [])

    def test_shorter_fence_does_not_close_longer_fence(self):
        self.write(
            "company/rules.md",
            "````markdown\n```text\n[コード](none.md)\n```\n[コード](none.md)\n````\n[無い](after.md)\n",
        )
        self.assert_one("リンク", "7 行目", "after.md")

    def test_different_fence_character_does_not_close_fence(self):
        self.write("company/rules.md", "```text\n~~~\n[コード](none.md)\n```\n[無い](after.md)\n")
        self.assert_one("リンク", "5 行目", "after.md")

    # symlink

    def test_tracked_symlink_to_outside_is_not_read(self):
        self.symlink("company/rules.md", self.outside("[外の本文のリンク](outside-none.md)\n"))
        problems = self.problems()
        self.assertFalse(any("outside-none.md" in p for p in problems), problems)
        self.assertTrue(any("company/rules.md" in p and "symlink" in p for p in problems), problems)

    def test_tracked_symlink_to_untracked_file_is_not_read(self):
        self.write("company/local.md", "[追跡されていない本文のリンク](untracked-none.md)\n", track=False)
        self.symlink("company/extra.md", self.root / "company/local.md")
        problems = self.problems()
        self.assertFalse(any("untracked-none.md" in p for p in problems), problems)
        self.assertTrue(any("company/extra.md" in p and "symlink" in p for p in problems), problems)

    def test_parent_directory_replaced_by_symlink_is_not_read(self):
        outside = Path(self.outside("[外の本文のリンク](outside-none.md)\n"))
        outside.rename(outside.parent / "rules.md")
        (self.root / "company/rules.md").unlink()
        (self.root / "company").rmdir()
        (self.root / "company").symlink_to(outside.parent, target_is_directory=True)
        problems = self.problems()
        self.assertFalse(any("outside-none.md" in p for p in problems), problems)
        self.assertTrue(any("company/rules.md" in p and "symlink" in p for p in problems), problems)

    def test_symlinked_json_is_not_read(self):
        (self.root / "keychain/map.json").unlink()
        (self.root / "keychain/map.json").symlink_to(self.outside("{}"))
        self.assert_one("型番", "keychain/map.json", "symlink")

    # チャンネル

    def test_channel_missing_from_ledger(self):
        self.write("ledger/channels.md", channels_file(["会議室"]))
        self.assert_one("チャンネル", "一般", "ledger/channels.md に無い")

    def test_channel_missing_from_config(self):
        self.write("ledger/channels.md", channels_file(["会議室", "一般", "制作"]))
        self.assert_one("チャンネル", "制作", "channels に無い")

    def test_channels_file_without_table(self):
        self.write("ledger/channels.md", "# チャンネル\n")
        self.assert_one("チャンネル", "表が無い")

    def test_decisions_table_that_follows_the_rule(self):
        self.write("ledger/decisions.md", decisions_file(*DECISION_ROWS))
        self.assertEqual(self.problems(), [])

    def test_empty_ledger_cell(self):
        self.write("ledger/accounts.md", accounts_file(MEMBERS).replace("| beta | discord |", "| beta |  |"))
        self.assert_one("台帳の欄", "ledger/accounts.md", "「サービス」が空欄")

    def test_ledger_row_with_wrong_number_of_cells(self):
        self.write("ledger/channels.md", channels_file(["会議室", "一般"]).replace("| 一般 | 未確認 |", "| 一般 | 未確認 | 余り |"))
        self.assert_one("台帳の欄", "ledger/channels.md", "欄の数が 3 で、見出しの 2 と違う")

    def test_ledger_row_with_all_cells_empty(self):
        self.write("ledger/channels.md", channels_file(["会議室", "一般"]).replace("| 一般 | 未確認 |", "|  |  |"))
        problems = self.problems()
        self.assertEqual(len(problems), 3, problems)
        # 一般 の行を消したので、チャンネルの食い違いも 1 件出る。
        self.assertIn("台帳の欄: ledger/channels.md の 6 行目の「名前」が空欄", problems)
        self.assertIn("台帳の欄: ledger/channels.md の 6 行目の「役割」が空欄", problems)

    def test_ledger_readme_tables_are_not_checked(self):
        self.write("ledger/README.md", "# ledger\n\n| 項目 | 意味 |\n| --- | --- |\n| 型番 |  |\n")
        self.assertEqual(self.problems(), [])

    def test_escaped_pipe_stays_in_one_cell(self):
        row = "2026-01-04 | `a \\| b` の決定 | 題 4 | 経路 | まだ | まだ"
        self.write("ledger/decisions.md", decisions_file(*DECISION_ROWS, row))
        self.assertEqual(self.problems(), [])

    def test_decision_done_value_not_in_rule(self):
        row = "2026-01-04 | 決定 4 | 題 4 | 経路 | まだ | 確認中"
        self.write("ledger/decisions.md", decisions_file(*DECISION_ROWS, row))
        self.assert_one("台帳の欄", "ledger/decisions.md の 8 行目", "「済み」「一部」「まだ」で始まっていない")

    def test_decision_done_without_link_in_repository(self):
        for place in ("リポジトリの外の設定で済ませた", "[外](https://example.com/)", "まだ"):
            with self.subTest(place=place):
                row = f"2026-01-04 | 決定 4 | 題 4 | 経路 | {place} | 済み"
                self.write("ledger/decisions.md", decisions_file(*DECISION_ROWS, row))
                self.assert_one("台帳の欄", "ledger/decisions.md の 8 行目", "リポジトリの中へのリンクが無い")


def decisions_file(*rows):
    header = "| 日付 | オーナーの決定 | 何についてか | 届いた経路 | 反映した場所 | 反映が済んだか |\n| --- | --- | --- | --- | --- | --- |\n"
    return "# オーナーの決定\n\n" + header + "".join(f"| {row} |\n" for row in rows)


DECISION_ROWS = (
    "2026-01-01 | 決定 1 | 題 1 | 経路 | [ルール](../company/rules.md) の「予算」 | 済み",
    "2026-01-02 | 決定 2 | 題 2 | 経路 | [ルール](../company/rules.md)。細かい決まりは案 | 一部（分担は済み）",
    "2026-01-03 | 決定 3 | 題 3 | 経路 | まだ（リポジトリの外では済み） | まだ",
)


if __name__ == "__main__":
    unittest.main()
