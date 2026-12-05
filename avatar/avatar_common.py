"""make と set が共有する部品: メンバーの一覧、仮のアイコンの絵、PNG、台帳。"""

import colorsys
import hashlib
import json
import os
import struct
import zlib
from pathlib import Path

AVATAR_DIR = Path(__file__).resolve().parent
REPO_DIR = AVATAR_DIR.parent
MEMBERS_DIR = REPO_DIR / "members"
PROVISIONAL_DIR = AVATAR_DIR / "provisional"
LEDGER_PATH = AVATAR_DIR / "ledger.json"

KIND_PROVISIONAL = "provisional"
KIND_PRODUCTION = "production"

# Discord は画像を 16〜4096 の 2 の冪の大きさで配る。512 は 2 の冪で、
# プロフィールの拡大表示でも粗く見えず、圧縮なしでも 1 枚 33 KB ほどに収まる。
SIZE = 512
# 文字、破線の輪に使う色。全員同じ。
INK = (0x1E, 0x1F, 0x22)
# 地の色の明るさと鮮やかさ。全員同じで、色相だけが型番で変わる。
LIGHTNESS = 0.62
SATURATION = 0.65
# 2 人の色相がこれより近いと、小さいアイコンで見分けにくい。作らずにエラーにする。
MIN_HUE_DISTANCE = 30
# 印は型番の先頭 3 文字。頭文字 1 つだと president と producer が同じ P になる。
MARK_LENGTH = 3
# 仮であることを示す、全員共通の印。破線の輪と、この文字。
PROVISIONAL_TEXT = "KARI"

# 破線の輪。Discord はアイコンを円に切り抜くので、絵は内接円の内側に収める。
RING_OUTER = 240
RING_INNER = 216
MARK_CELL = 20
MARK_CENTER_Y = SIZE // 2 - 30
TEXT_CELL = 8
TEXT_CENTER_Y = SIZE // 2 + 108

# 5x7 の点の字。型番に使える文字（英大文字、数字、ハイフン）だけを持つ。
FONT = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01111"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "00010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
}
FONT_WIDTH = 5
FONT_HEIGHT = 7


class AvatarError(Exception):
    """利用者にそのまま見せるエラー。"""


def members():
    """members/ にいる全員の型番。"""
    return sorted(path.stem for path in MEMBERS_DIR.glob("*.md"))


def hue(member):
    """型番の文字列から決まる色相（0〜359 度）。SHA-256 の先頭 4 バイトを 360 で割った余り。"""
    digest = hashlib.sha256(member.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 360


def hue_distance(first, second):
    difference = abs(first - second) % 360
    return min(difference, 360 - difference)


def assign_hues(names, ledger_members):
    """全員の色相を決める。台帳にいる人の色相は変えない。

    新しい人は型番の色相から始め、すでに決まった誰かと近ければ、
    MIN_HUE_DISTANCE 度ずつ進めて、最初に空いた色相にする。
    すでに Discord に設定したアイコンを、後から加わった人のために変えないため。
    """
    hues = {}
    for member in names:
        entry = ledger_members.get(member)
        if isinstance(entry, dict):
            hues[member] = entry.get("hue", hue(member))
    for member in names:
        if member in hues:
            continue
        for step in range(0, 360, MIN_HUE_DISTANCE):
            candidate = (hue(member) + step) % 360
            if all(hue_distance(candidate, taken) >= MIN_HUE_DISTANCE for taken in hues.values()):
                hues[member] = candidate
                break
        else:
            raise AvatarError(
                f"「{member}」に、ほかの全員から {MIN_HUE_DISTANCE} 度以上離れた色相がありません。"
                "色の決め方を見直してください。"
            )
    return hues


def color(member, hue_value=None):
    if hue_value is None:
        hue_value = hue(member)
    red, green, blue = colorsys.hls_to_rgb(hue_value / 360, LIGHTNESS, SATURATION)
    return tuple(round(value * 255) for value in (red, green, blue))


def mark(member):
    return member[:MARK_LENGTH].upper()


def check_distinct(names, hues=None):
    """全員の色と印が見分けられるかを確かめる。好みで直さず、だめなら作らない。"""
    if hues is None:
        hues = {member: hue(member) for member in names}
    for index, first in enumerate(names):
        for second in names[index + 1 :]:
            distance = hue_distance(hues[first], hues[second])
            if distance < MIN_HUE_DISTANCE:
                raise AvatarError(
                    f"「{first}」と「{second}」の色相が {distance} 度しか離れていません"
                    f"（{MIN_HUE_DISTANCE} 度以上が要る）。色の決め方を見直してください。"
                )
            if mark(first) == mark(second):
                raise AvatarError(
                    f"「{first}」と「{second}」の印が同じ「{mark(first)}」です。印の決め方を見直してください。"
                )


def _draw_text(pixels, text, cell, center_y):
    for character in text:
        if character not in FONT:
            raise AvatarError(f"文字「{character}」の字形がありません。使えるのは英字、数字、ハイフンです。")
    width = (len(text) * (FONT_WIDTH + 1) - 1) * cell
    left = (SIZE - width) // 2
    top = center_y - FONT_HEIGHT * cell // 2
    for index, character in enumerate(text):
        for row, line in enumerate(FONT[character]):
            for column, bit in enumerate(line):
                if bit != "1":
                    continue
                x0 = left + (index * (FONT_WIDTH + 1) + column) * cell
                y0 = top + row * cell
                for y in range(y0, y0 + cell):
                    for x in range(x0, x0 + cell):
                        pixels[y][x] = 1


def _on_dash(dx, dy):
    """点が、輪を 16 等分したうちの 1 つおきの区間（破線の線の側）にあるか。

    浮動小数点の角度を使わず、整数の比較だけで決める。どの環境でも同じ絵になる。
    区間の境は 22.5 度刻み。tan(22.5 度) = sqrt(2) - 1 なので、
    low / high < tan(22.5 度)  ⇔  (low + high)^2 < 2 * high^2。
    """
    ax, ay = abs(dx), abs(dy)
    high, low = max(ax, ay), min(ax, ay)
    near_axis = (low + high) ** 2 < 2 * high * high
    # 象限が 1 つ進むたびに、線と切れ目の並びが入れ替わる。
    return (near_axis == (ax >= ay)) != (dx * dy < 0)


def draw(member):
    """仮のアイコンの絵。SIZE x SIZE で、0 が地、1 が線。"""
    pixels = [[0] * SIZE for _ in range(SIZE)]
    # 画素の中心で測るため、座標を 2 倍して整数のまま扱う。
    outer, inner = (2 * RING_OUTER) ** 2, (2 * RING_INNER) ** 2
    for y in range(SIZE):
        dy = 2 * y + 1 - SIZE
        for x in range(SIZE):
            dx = 2 * x + 1 - SIZE
            if inner <= dx * dx + dy * dy <= outer and _on_dash(dx, dy):
                pixels[y][x] = 1
    _draw_text(pixels, mark(member), MARK_CELL, MARK_CENTER_Y)
    _draw_text(pixels, PROVISIONAL_TEXT, TEXT_CELL, TEXT_CENTER_Y)
    return pixels


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _stored(data):
    """圧縮なしの zlib の形にする。

    zlib.compress の出力は zlib の実装と版で変わりうる。圧縮しない形を自分で書けば、
    どの環境でも 1 バイトも違わないファイルになる。
    """
    out = bytearray(b"\x78\x01")
    for start in range(0, len(data), 0xFFFF):
        block = data[start : start + 0xFFFF]
        final = 1 if start + 0xFFFF >= len(data) else 0
        out += struct.pack("<BHH", final, len(block), len(block) ^ 0xFFFF) + block
    out += struct.pack(">I", zlib.adler32(data))
    return bytes(out)


def png(pixels, palette):
    """1 ビットのパレット色の PNG。pixels は 0 か 1 の行の並び、palette は 2 色。"""
    height, width = len(pixels), len(pixels[0])
    rows = bytearray()
    for line in pixels:
        rows.append(0)  # フィルターなし
        for start in range(0, width, 8):
            byte = 0
            for bit in line[start : start + 8]:
                byte = byte << 1 | bit
            rows.append(byte << (8 - len(line[start : start + 8])))
    header = struct.pack(">IIBBBBB", width, height, 1, 3, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"PLTE", bytes(palette[0]) + bytes(palette[1]))
        + _chunk(b"IDAT", _stored(bytes(rows)))
        + _chunk(b"IEND", b"")
    )


def provisional_png(member, hue_value=None):
    return png(draw(member), (color(member, hue_value), INK))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def load_ledger():
    try:
        text = LEDGER_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"members": {}}
    try:
        ledger = json.loads(text)
    except json.JSONDecodeError as error:
        raise AvatarError(f"台帳 {LEDGER_PATH} を JSON として読めません: {error}") from None
    if not isinstance(ledger, dict) or not isinstance(ledger.get("members"), dict):
        raise AvatarError(f"台帳 {LEDGER_PATH} に members がありません。")
    return ledger


def save_ledger(ledger):
    text = json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    # 途中で止まっても、台帳が半分だけ書かれた形にならないようにする。
    temporary = LEDGER_PATH.with_name(LEDGER_PATH.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, LEDGER_PATH)


def ledger_entry(ledger, member):
    entry = ledger["members"].get(member)
    if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
        raise AvatarError(
            f"台帳に「{member}」のアイコンがありません。先に avatar/make で作ってください。"
        )
    return entry


def read_image(entry, member):
    """台帳のファイルを読む。台帳の SHA-256 と違えば、設定に使わせない。"""
    path = (REPO_DIR / entry["file"]).resolve()
    if AVATAR_DIR.resolve() not in path.parents:
        raise AvatarError(f"台帳の「{member}」のファイルが avatar/ の外を指しています。")
    try:
        data = path.read_bytes()
    except OSError as error:
        raise AvatarError(f"アイコンのファイル {entry['file']} を読めません: {error.strerror}") from None
    if sha256(data) != entry.get("sha256"):
        raise AvatarError(
            f"アイコンのファイル {entry['file']} が、台帳の SHA-256 と違います。"
            "台帳とファイルのどちらが正しいかを確かめてください。"
        )
    return data
