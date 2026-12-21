#!/usr/bin/env python3
"""公開を止める文字列を Git の index 全体から検査する。値そのものは表示しない。"""

import hashlib
import json
import os
import re
import subprocess
import sys
from urllib.parse import unquote

ALLOWANCES = "scripts/public-string-allowances.json"
RULES = {
    "snowflake": re.compile(r"(?<![0-9])[0-9]{17,20}(?![0-9])"),
    "discord-url": re.compile(
        r"(?i)(?<![a-z0-9.-])(?:https?://)?(?:[a-z0-9-]+\.)*"
        r"(?:discord(?:app)?\.(?:com|net)|discord\.(?:gg|gift|gifts|new|media))"
        r"(?=[/:?#\s\"'<>)]|$)[^\s\"'<>)]*"
    ),
    # 接尾辞を全部拾うことで、伏せる名前自体を設定に書かずに済む。
    "repository-name": re.compile(r"(?i)ai-talent-agency-[a-z0-9][a-z0-9_.-]*"),
}


class CheckError(Exception):
    """入力を検査できないときも成功にしない。"""


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, check=False)
    if result.returncode:
        raise CheckError("Git の index を読めません。競合やリポジトリの状態を確認してください。")
    return result.stdout


def digest(line):
    value = hashlib.sha256(line.encode("utf-8")).hexdigest()
    # ハッシュ自身に長い数字列が偶然現れても、例外を再帰的に増やさずに済む。
    return ":".join(value[i:i + 8] for i in range(0, 64, 8))


def decode(text):
    return unquote(text.replace("\\/", "/"))


def kinds(text):
    text = decode(text)
    return [name for name, pattern in RULES.items() if pattern.search(text)]


def allowed_text(kind, value):
    """例外に書く「許す文字列」。URL は、ホストとパスの単位にそろえる。"""
    if kind != "discord-url":
        return value
    # README で認めた正規化だけをする。スキームと「?」「#」から後ろを除き、ホストを小文字にする。
    # パスは検査に当たった部分をそのまま保つ（末尾の記号や続く文字も削らない）。
    value = re.sub(r"(?i)^(?:https?:)?//", "", value)
    value = value.split("?")[0].split("#")[0]
    host, slash, path = value.partition("/")
    return host.lower() + slash + path


def found(text):
    """行の中で、検査に当たった (種類, 許す文字列) を全部返す。"""
    text = decode(text)
    return [(name, allowed_text(name, match.group()))
            for name, pattern in RULES.items() for match in pattern.finditer(text)]


def safe_path(path):
    path = unquote(path.replace("\\/", "/"))
    for pattern in RULES.values():
        path = pattern.sub("[伏せた文字列]", path)
    return json.dumps(path, ensure_ascii=False)


def load_allowances(data):
    try:
        entries = json.loads(data)
        if not isinstance(entries, list):
            raise ValueError
        result = {}
        for entry in entries:
            if set(entry) != {"path", "kind", "sha256", "reason"}:
                raise ValueError
            path = entry["path"]
            key = path, entry["kind"], entry["sha256"]
            if (not isinstance(path, str) or not path or "\n" in path
                    or entry["kind"] not in RULES
                    or not isinstance(entry["sha256"], str)
                    or not re.fullmatch(r"(?:[a-f0-9]{8}:){7}[a-f0-9]{8}", entry["sha256"])
                    or not isinstance(entry["reason"], str) or not entry["reason"].strip()
                    or key in result):
                raise ValueError
            result[key] = entry
        return result
    except (ValueError, TypeError, KeyError):
        raise CheckError("例外の指定が不正です。path・kind・sha256・reason を確認してください。") from None


def lines(content):
    encoding = "utf-8"
    if content.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif content.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    # Git の行番号に合わせて LF で区切り、CRLF の CR だけを外す。
    text = content.decode(encoding, errors="replace")
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def check(files, allowances):
    problems = []
    used = set()
    for path, content in files.items():
        # ファイル名と symlink のリンク先も公開される。リンク先の実体は読まない。
        for kind in kinds(path):
            problems.append(f"{safe_path(path)}:0: {kind}（ファイル名）")
        for number, line in enumerate(lines(content), 1):
            # 同じ行の別の種類・別の文字列は、それぞれの例外が無ければ止める。
            for kind, text in found(line):
                key = path, kind, digest(text)
                if key in allowances:
                    used.add(key)
                else:
                    problems.append(f"{safe_path(path)}:{number}: {kind}")
    for path, kind, _ in allowances.keys() - used:
        problems.append(f"{safe_path(path)}:0: {kind}（例外の文字列がファイルに無く、例外が不要になっています）")
    return sorted(set(problems))


def index_files():
    files = {}
    for record in git("ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        metadata, path_bytes = record.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if stage != b"0" or mode not in (b"100644", b"100755", b"120000"):
            raise CheckError("競合中のファイルか submodule があり、全内容を検査できません。")
        try:
            path = path_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise CheckError("UTF-8 でないファイル名があり、全ファイルを区別して検査できません。") from None
        files[path] = git("cat-file", "blob", oid.decode("ascii"))
    return files


def main():
    try:
        if len(sys.argv) != 1:
            raise CheckError("引数は受け付けません。検査の除外・停止オプションはありません。")
        root = git("rev-parse", "--show-toplevel").decode().strip()
        os.chdir(root)
        files = index_files()
        if ALLOWANCES not in files:
            raise CheckError("例外の指定が index にありません。設定もステージしてください。")
        problems = check(files, load_allowances(files[ALLOWANCES]))
        if problems:
            print("公開文字列の検査: 失敗（値は表示しません）", file=sys.stderr)
            print("\n".join(problems), file=sys.stderr)
            return 1
        print(f"公開文字列の検査: 成功（index の {len(files)} ファイル）")
        return 0
    except (CheckError, OSError) as error:
        message = str(error) if isinstance(error, CheckError) else "ファイルまたはコマンドを読めません。"
        print(f"公開文字列の検査: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
