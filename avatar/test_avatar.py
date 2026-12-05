"""make と set のテスト。HTTP とキーチェーンを差し替え、実際の Discord には接続しない。

実行: python3 -m unittest discover -s avatar -v
"""

import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

import avatar_common as common

HERE = Path(__file__).resolve().parent
TOKEN = "test-token-not-real"
ALL_MEMBERS = ["general-affairs", "president", "producer", "talent-01"]


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(f"avatar_{name}", str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


make = load_script("make")
set_avatar = load_script("set")
discord = set_avatar.discord


def decode_png(data):
    """PNG を (幅, 高さ, ビット深度, 色の種類, パレット, 行のデータ) に分ける。CRC も確かめる。"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    chunks = {}
    position = 8
    while position < len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        kind = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        (crc,) = struct.unpack(">I", data[position + 8 + length : position + 12 + length])
        assert crc == zlib.crc32(kind + body)
        chunks[kind] = body
        position += 12 + length
    width, height, depth, color_type = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    return width, height, depth, color_type, chunks[b"PLTE"], zlib.decompress(chunks[b"IDAT"])


class ImageTest(unittest.TestCase):
    def test_png_is_valid_and_512_square(self):
        width, height, depth, color_type, palette, rows = decode_png(common.provisional_png("president"))
        self.assertEqual((width, height, depth, color_type), (512, 512, 1, 3))
        self.assertEqual(len(palette), 6)
        self.assertEqual(len(rows), 512 * (1 + 512 // 8))

    def test_same_bytes_every_time(self):
        self.assertEqual(common.provisional_png("talent-01"), common.provisional_png("talent-01"))

    def test_committed_files_match_generator_and_ledger(self):
        ledger = json.loads(common.LEDGER_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(ledger["members"]),
            common.members(),
            "members/ と台帳のメンバーが合いません。avatar/make を実行してください。",
        )
        for member, entry in ledger["members"].items():
            data = (common.REPO_DIR / entry["file"]).read_bytes()
            self.assertEqual(common.sha256(data), entry["sha256"], member)
            if entry["kind"] == common.KIND_PROVISIONAL:
                self.assertEqual(data, common.provisional_png(member, entry.get("hue")), member)

    def test_color_comes_from_model_number_only(self):
        self.assertEqual(
            [common.hue(member) for member in ALL_MEMBERS],
            [184, 110, 303, 25],
        )
        self.assertEqual(common.color("president"), common.color("president"))

    def test_four_members_are_distinct(self):
        common.check_distinct(ALL_MEMBERS)
        self.assertEqual([common.mark(member) for member in ALL_MEMBERS], ["GEN", "PRE", "PRO", "TAL"])

    def test_close_hues_are_refused(self):
        with mock.patch.object(common, "hue", side_effect=lambda member: {"a": 10, "b": 350}[member]):
            with self.assertRaisesRegex(common.AvatarError, "20 度"):
                common.check_distinct(["a", "b"])

    def test_same_mark_is_refused(self):
        with mock.patch.object(common, "hue", side_effect=lambda member: {"talent-01": 0, "talent-02": 180}[member]):
            with self.assertRaisesRegex(common.AvatarError, "印が同じ"):
                common.check_distinct(["talent-01", "talent-02"])

    def test_drawing_stays_inside_the_circle(self):
        """Discord は円に切り抜く。線が内接円の外に出ていないこと。"""
        pixels = common.draw("general-affairs")
        for y, line in enumerate(pixels):
            for x, value in enumerate(line):
                if value:
                    dx, dy = 2 * x + 1 - common.SIZE, 2 * y + 1 - common.SIZE
                    self.assertLessEqual(dx * dx + dy * dy, common.SIZE**2)

    def test_ring_is_dashed(self):
        pixels = common.draw("president")
        middle = common.SIZE // 2
        radius = (common.RING_OUTER + common.RING_INNER) // 2
        self.assertEqual(pixels[middle + 10][middle + radius], 1)  # 0 度の少し先: 線
        self.assertEqual(pixels[middle + radius - 80][middle + radius - 80], 0)  # 45 度の手前: 切れ目


class Workspace:
    """members/、台帳、アイコン、変更の時刻のファイルを、一時フォルダに差し替える。"""

    def __init__(self, test, members=("president", "producer", "talent-01")):
        root = Path(tempfile.mkdtemp())
        test.addCleanup(lambda: __import__("shutil").rmtree(root))
        (root / "members").mkdir()
        for member in members:
            (root / "members" / f"{member}.md").write_text("", encoding="utf-8")
        avatar = root / "avatar"
        avatar.mkdir()
        cache = root / "cache"
        patches = [
            mock.patch.object(common, "REPO_DIR", root),
            mock.patch.object(common, "AVATAR_DIR", avatar),
            mock.patch.object(common, "MEMBERS_DIR", root / "members"),
            mock.patch.object(common, "PROVISIONAL_DIR", avatar / "provisional"),
            mock.patch.object(common, "LEDGER_PATH", avatar / "ledger.json"),
            mock.patch.object(discord, "MEMBERS_DIR", root / "members"),
            mock.patch.object(discord, "CACHE_DIR", cache),
            mock.patch.object(set_avatar, "STATE_PATH", cache / "avatar-state.json"),
            mock.patch.object(set_avatar, "LOCK_PATH", cache / "avatar.lock"),
            mock.patch.object(discord, "get_token", return_value=TOKEN),
            mock.patch.object(discord.time, "sleep"),
        ]
        for patch in patches:
            patch.start()
            test.addCleanup(patch.stop)
        self.root = root
        self.ledger_path = avatar / "ledger.json"
        self.state_path = cache / "avatar-state.json"

    def ledger(self):
        return json.loads(self.ledger_path.read_text(encoding="utf-8"))


def run(module, argv=()):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = module.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class MakeTest(unittest.TestCase):
    def test_makes_every_member_and_writes_ledger(self):
        workspace = Workspace(self)
        code, out, _ = run(make)
        self.assertEqual(code, 0)
        ledger = workspace.ledger()["members"]
        self.assertEqual(sorted(ledger), ["president", "producer", "talent-01"])
        for member, entry in ledger.items():
            self.assertEqual(entry["kind"], "provisional")
            self.assertEqual(entry["command"], "avatar/make")
            self.assertEqual(entry["file"], f"avatar/provisional/{member}.png")
            data = (workspace.root / entry["file"]).read_bytes()
            self.assertEqual(common.sha256(data), entry["sha256"])
            self.assertRegex(entry["created_on"], r"^\d{4}-\d{2}-\d{2}$")

    def test_new_member_is_added_without_touching_others(self):
        workspace = Workspace(self)
        run(make)
        before = workspace.ledger()["members"]
        before["president"]["created_on"] = "2000-01-01"
        before["president"]["discord_avatar"] = "abc"
        workspace.ledger_path.write_text(json.dumps({"members": before}), encoding="utf-8")
        (workspace.root / "members" / "general-affairs.md").write_text("", encoding="utf-8")

        code, out, _ = run(make)
        self.assertEqual(code, 0)
        after = workspace.ledger()["members"]
        self.assertEqual(sorted(after), ALL_MEMBERS)
        self.assertEqual(after["president"], before["president"])
        self.assertIn("president: avatar/provisional/president.png 印 PRE 色相 110 度 変わりません", out)

    def test_new_member_with_close_hue_moves_and_others_stay(self):
        """composer の型番の色相は 90 度で、president（110 度）と近い。空くまで 30 度ずつ進める。"""
        workspace = Workspace(self, members=ALL_MEMBERS)
        run(make)
        before = workspace.ledger()["members"]
        (workspace.root / "members" / "composer.md").write_text("", encoding="utf-8")

        code, out, _ = run(make)
        self.assertEqual(code, 0)
        after = workspace.ledger()["members"]
        self.assertEqual(common.hue("composer"), 90)
        self.assertEqual(after["composer"]["hue"], 150)
        self.assertIn("composer: avatar/provisional/composer.png 印 COM 色相 150 度 作りました", out)
        for member in ALL_MEMBERS:
            self.assertEqual(after[member], before[member])
            self.assertNotIn("hue", after[member])
        data = (workspace.root / "avatar/provisional/composer.png").read_bytes()
        self.assertEqual(data, common.provisional_png("composer", 150))

        # もう一度作っても、進めた色相のまま変わらない。
        code, out, _ = run(make)
        self.assertEqual(code, 0)
        self.assertEqual(workspace.ledger()["members"], after)
        self.assertIn("composer: avatar/provisional/composer.png 印 COM 色相 150 度 変わりません", out)

    def test_no_free_hue_is_refused(self):
        taken = {f"m{index:02d}": {"hue": index * 30} for index in range(12)}
        with self.assertRaisesRegex(common.AvatarError, "色相がありません"):
            common.assign_hues(sorted(taken) + ["composer"], taken)

    def test_changed_file_is_restored(self):
        workspace = Workspace(self)
        run(make)
        path = workspace.root / "avatar/provisional/producer.png"
        path.write_bytes(b"broken")
        run(make)
        self.assertEqual(path.read_bytes(), common.provisional_png("producer"))

    def test_production_avatar_is_not_overwritten(self):
        workspace = Workspace(self)
        entry = {"kind": "production", "file": "avatar/production/talent-01.png", "sha256": "x"}
        workspace.ledger_path.write_text(json.dumps({"members": {"talent-01": entry}}), encoding="utf-8")
        code, out, _ = run(make)
        self.assertEqual(code, 0)
        self.assertEqual(workspace.ledger()["members"]["talent-01"], entry)
        self.assertFalse((workspace.root / "avatar/provisional/talent-01.png").exists())

    def test_refuses_when_members_are_not_distinct(self):
        workspace = Workspace(self, members=("talent-01", "talent-02"))
        code, _, err = run(make)
        self.assertEqual(code, 1)
        self.assertIn("エラー", err)
        self.assertFalse(workspace.ledger_path.exists())


def response(status, data, headers=None):
    return status, headers or {}, json.dumps(data).encode("utf-8")


class FakeDiscord:
    """http_send の代わり。ボットのアイコンを持ち、受けたリクエストを記録する。"""

    def __init__(self, avatar=None, queued=()):
        self.avatar = avatar
        self.queued = list(queued)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if self.queued:
            return self.queued.pop(0)
        if method == "PATCH":
            self.avatar = "hash-" + common.sha256(body)[:8]
        return response(200, {"id": "111", "avatar": self.avatar})

    def patches(self):
        return [call for call in self.calls if call[0] == "PATCH"]


class SetTest(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(self)
        run(make)

    def fake(self, **kwargs):
        fake = FakeDiscord(**kwargs)
        patch = mock.patch.object(discord, "http_send", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return fake

    def test_sets_png_as_data_uri_and_records_in_ledger(self):
        fake = self.fake()
        code, out, _ = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 0)
        (method, url, headers, body), = fake.patches()
        self.assertEqual(url, "https://discord.com/api/v10/users/@me")
        self.assertEqual(headers["Authorization"], f"Bot {TOKEN}")
        prefix = "data:image/png;base64,"
        avatar = json.loads(body)["avatar"]
        self.assertTrue(avatar.startswith(prefix))
        self.assertEqual(base64.b64decode(avatar[len(prefix) :]), common.provisional_png("president"))
        entry = self.workspace.ledger()["members"]["president"]
        self.assertEqual(entry["discord_avatar"], fake.avatar)
        self.assertRegex(entry["set_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$")
        self.assertNotIn(TOKEN, out)

    def test_check_changes_nothing(self):
        fake = self.fake()
        before = self.workspace.ledger_path.read_bytes()
        code, out, _ = run(set_avatar, ["--as", "president", "--check"])
        self.assertEqual(code, 1)
        self.assertIn("Discord にアイコンが設定されていません", out)
        self.assertEqual([call[0] for call in fake.calls], ["GET"])
        self.assertEqual(self.workspace.ledger_path.read_bytes(), before)
        self.assertFalse(self.workspace.state_path.exists())

    def test_check_reports_each_state(self):
        fake = self.fake()
        run(set_avatar, ["--as", "producer"])
        code, out, _ = run(set_avatar, ["--as", "producer", "--check"])
        self.assertEqual(code, 0)
        self.assertIn("台帳どおりに設定されています", out)

        fake.avatar = "someone-changed-it"
        code, out, _ = run(set_avatar, ["--as", "producer", "--check"])
        self.assertEqual(code, 1)
        self.assertIn("台帳の設定の記録と違います", out)

        fake.avatar = "set-by-hand"
        code, out, _ = run(set_avatar, ["--as", "talent-01", "--check"])
        self.assertEqual(code, 1)
        self.assertIn("台帳に設定の記録がありません", out)

    def test_already_set_is_not_sent_again(self):
        fake = self.fake()
        run(set_avatar, ["--as", "president"])
        self.workspace.state_path.unlink()
        code, out, _ = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 0)
        self.assertIn("変えませんでした", out)
        self.assertEqual(len(fake.patches()), 1)

    def test_does_not_change_twice_in_a_row(self):
        fake = self.fake()
        run(set_avatar, ["--as", "president"])
        fake.avatar = "someone-changed-it"
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("続けて変えません", err)
        self.assertEqual(len(fake.patches()), 1)
        # ほかのメンバーは別に数える。
        code, _, _ = run(set_avatar, ["--as", "producer"])
        self.assertEqual(code, 0)

    def test_failed_attempt_counts_and_ledger_is_untouched(self):
        fake = self.fake(queued=[response(200, {"id": "111", "avatar": None}), response(400, {"message": "bad"})])
        before = self.workspace.ledger_path.read_bytes()
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("HTTP 400", err)
        self.assertEqual(self.workspace.ledger_path.read_bytes(), before)
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertIn("続けて変えません", err)
        self.assertEqual(len(fake.patches()), 1)

    def test_allowed_again_after_interval(self):
        fake = self.fake()
        run(set_avatar, ["--as", "president"])
        fake.avatar = "someone-changed-it"
        old = time.time() - set_avatar.MIN_INTERVAL_SECONDS - 1
        self.workspace.state_path.write_text(json.dumps({"president": old}), encoding="utf-8")
        code, _, _ = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.patches()), 2)

    def test_parallel_sets_of_different_members_both_stay_in_ledger(self):
        """2 人ぶんを並行して設定しても、後の保存が先の記録を消さない。"""
        fake = self.fake()
        # 2 つの起動が、どちらも設定を始める前の同じ台帳を見ている状態を作る。
        ready = threading.Barrier(2, timeout=10)

        def token(member):
            ready.wait()
            return TOKEN

        codes = {}

        def work(member):
            codes[member] = set_avatar.main(["--as", member])

        threads = [threading.Thread(target=work, args=(member,)) for member in ("president", "producer")]
        with mock.patch.object(discord, "get_token", side_effect=token):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
        self.assertEqual(codes, {"president": 0, "producer": 0})
        self.assertEqual(len(fake.patches()), 2)
        ledger = self.workspace.ledger()["members"]
        for member in ("president", "producer"):
            self.assertIn("discord_avatar", ledger[member], member)
            self.assertIn("set_at", ledger[member], member)

    def test_clock_going_back_does_not_pass_the_interval(self):
        """最後の試みが今より先の時刻になっていたら、間隔を確かめられないので設定しない。"""
        fake = self.fake()
        self.workspace.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace.state_path.write_text(json.dumps({"president": time.time() + 1}), encoding="utf-8")
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("続けて変えません", err)
        self.assertEqual(fake.patches(), [])

    def test_broken_state_file_refuses(self):
        fake = self.fake()
        self.workspace.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace.state_path.write_text("{broken", encoding="utf-8")
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("設定しませんでした", err)
        self.assertEqual(fake.patches(), [])

    def test_file_changed_after_ledger_is_refused(self):
        fake = self.fake()
        (self.workspace.root / "avatar/provisional/president.png").write_bytes(b"other image")
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("台帳の SHA-256 と違います", err)
        self.assertEqual(fake.calls, [])

    def test_file_outside_avatar_is_refused(self):
        fake = self.fake()
        ledger = self.workspace.ledger()
        ledger["members"]["president"]["file"] = "members/president.md"
        self.workspace.ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
        code, _, err = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 1)
        self.assertIn("avatar/ の外", err)
        self.assertEqual(fake.calls, [])

    def test_unknown_member_and_member_without_avatar(self):
        fake = self.fake()
        code, _, err = run(set_avatar, ["--as", "nobody"])
        self.assertEqual(code, 1)
        self.assertIn("members/ にありません", err)
        (self.workspace.root / "members" / "general-affairs.md").write_text("", encoding="utf-8")
        code, _, err = run(set_avatar, ["--as", "general-affairs"])
        self.assertEqual(code, 1)
        self.assertIn("先に avatar/make", err)
        self.assertEqual(fake.calls, [])

    def test_rate_limit_is_waited_and_retried(self):
        fake = self.fake(
            queued=[response(200, {"id": "111", "avatar": None}), response(429, {"retry_after": 2})]
        )
        code, _, _ = run(set_avatar, ["--as", "president"])
        self.assertEqual(code, 0)
        discord.time.sleep.assert_called_with(2.0)
        self.assertEqual(len(fake.patches()), 2)

    def test_token_is_not_shown_in_errors(self):
        self.fake(queued=[response(401, {"message": f"bad token {TOKEN}"})])
        code, out, err = run(set_avatar, ["--as", "president", "--check"])
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, out + err)


if __name__ == "__main__":
    unittest.main()
