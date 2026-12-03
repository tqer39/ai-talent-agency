"""say、read、listen が共有する部品: 設定、トークンの取得、HTTP、スレッド。"""

import contextlib
import http.client
import json
import math
import os
import pwd
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# トークンを送ってよいのは、この接続先だけ。
ALLOWED_ORIGIN = "https://discord.com"
API_BASE = ALLOWED_ORIGIN + "/api/v10"
# Discord は「DiscordBot ($url, $versionNumber)」の形式を求める。形式が違うと遮断されうる。
USER_AGENT = "DiscordBot (https://github.com/tqer39/ai-talent-agency, 0.1.0)"
KEYCHAIN_SERVICE = "ai-talent-agency-discord"
MAX_RETRIES = 5
DEFAULT_RETRY_WAIT_SECONDS = 1.0
MAX_WAIT_SECONDS = 600.0
HTTP_TIMEOUT_SECONDS = 30
MAX_PAGE_SIZE = 100
# 回数だけの上限だと 1 通に詰め込み、会話ではなく報告の交換になった。1 通を短くして、やり取りにする。
DEFAULT_SAY_MAX_CHARS = 300
# 会話をスレッドの中でするチャンネル（2026-12-03、オーナーの決定）。設定の thread_channels で変えられる。
DEFAULT_THREAD_CHANNELS = ("会議室",)
# チャンネルの種類と発言の種類（Discord の番号）。
PUBLIC_THREAD = 11
THREAD_STARTER_MESSAGE = 21
THREAD_NAME_MAX_LENGTH = 100
# 「この発言にはすでにスレッドがある」を表す Discord のエラーコード。
THREAD_ALREADY_EXISTS = 160004
# Discord の ID（snowflake）の上位ビットは、この時刻からのミリ秒。
DISCORD_EPOCH_MS = 1420070400000

DISCORD_DIR = Path(__file__).resolve().parent
CONFIG_PATH = DISCORD_DIR / "config.local.json"
MEMBERS_DIR = DISCORD_DIR.parent / "members"
# 排他用のファイルと、受信係が読んだ位置を置く場所。同じ OS ユーザーのどの起動からも
# 同じ場所になるよう、TMPDIR や HOME などの環境変数を使わない。
CACHE_DIR = Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library" / "Caches" / "ai-talent-agency-discord"
# 表示する時刻は日本時間。日本に夏時間はないので、固定の +9 時間で足りる（tzdata に頼らない）。
JST = timezone(timedelta(hours=9), "JST")


class DiscordError(Exception):
    """利用者にそのまま見せるエラー。トークンを含めない。

    status は HTTP のステータス、code は Discord のエラーコード（Discord の応答から来たときだけ）。
    """

    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


@contextlib.contextmanager
def needs(action, *permissions):
    """Discord が権限の不足（HTTP 403）で断ったとき、その操作に要る権限の名前を添える。

    Discord の応答は、足りない権限の名前を教えない。操作ごとに要る権限を、こちらで添える。
    """
    try:
        yield
    except DiscordError as error:
        if error.status != 403:
            raise
        names = "、".join(f"「{permission}」" for permission in permissions)
        raise DiscordError(
            f"{action}権限が足りません（{error}）。"
            f"サーバーの設定で、ボットに{names}の権限があるかを確かめてください。"
            "要る権限の一覧は discord/README.md にあります。",
            error.status,
            error.code,
        ) from None


def check_member(member):
    known = sorted(path.stem for path in MEMBERS_DIR.glob("*.md"))
    if member not in known:
        raise DiscordError(
            f"メンバー「{member}」は members/ にありません。使える識別子: {', '.join(known)}"
        )


def load_config():
    try:
        text = CONFIG_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise DiscordError(
            f"設定ファイル {CONFIG_PATH} がありません。"
            "discord/config.example.json を写して作ってください。"
        ) from None
    try:
        config = json.loads(text)
    except json.JSONDecodeError as error:
        raise DiscordError(f"設定ファイル {CONFIG_PATH} を JSON として読めません: {error}") from None
    if not isinstance(config, dict) or not isinstance(config.get("channels"), dict):
        raise DiscordError(f"設定ファイル {CONFIG_PATH} に channels がありません。")
    return config


def say_max_chars(config):
    """say の 1 通の文字数の上限。受信係も、起こすときの案内に同じ値を使う。"""
    limit = config.get("say_max_chars", DEFAULT_SAY_MAX_CHARS)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise DiscordError("設定ファイルの say_max_chars は 1 以上の整数にしてください。")
    return limit


def thread_channels(config):
    """会話をスレッドの中でするチャンネルの名前。say と listen が同じ値を使う。"""
    names = config.get("thread_channels", list(DEFAULT_THREAD_CHANNELS))
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise DiscordError("設定ファイルの thread_channels は、チャンネル名の一覧にしてください。")
    return names


def channel_id(config, name):
    channels = config["channels"]
    if name not in channels:
        raise DiscordError(
            f"チャンネル「{name}」は設定ファイルにありません。"
            f"使える名前: {', '.join(channels)}"
        )
    return str(channels[name])


def get_token(member):
    command = [
        "security",
        "find-generic-password",
        "-s",
        KEYCHAIN_SERVICE,
        "-a",
        member,
        "-w",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise DiscordError(
            "security コマンドがありません。トークンは macOS のキーチェーンからだけ読みます。"
        ) from None
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        raise DiscordError(
            f"キーチェーンに「{member}」のトークンがありません"
            f"（サービス名 {KEYCHAIN_SERVICE}）。入れ方は discord/README.md にあります。"
        )
    # Discord のトークンで使われる文字だけを受け付ける。ほかの文字（改行、バックスラッシュなど）は
    # 例外の文面で形が変わり、エラー文からの置き換えをすり抜ける。値は表示しない。
    if not re.fullmatch(r"[A-Za-z0-9._-]+", token):
        raise DiscordError(
            f"キーチェーンの「{member}」のトークンに、英数字と . _ - 以外の文字があります。"
            "入れ直してください。"
        )
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """リダイレクトを追わない。urllib は Authorization を転送先にも送ってしまう。"""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_send(method, url, headers, body):
    """1 回だけ送り、(ステータス, ヘッダー, 本文) を返す。テストではこの関数を差し替える。"""
    parts = urllib.parse.urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != ALLOWED_ORIGIN:
        raise DiscordError("Discord の API 以外の接続先には送りません。")
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()
    except (OSError, ValueError, http.client.HTTPException) as error:
        # from None: 例外の連鎖から、トークンを持つリクエストをたどれないようにする。
        reason = getattr(error, "reason", error)
        raise DiscordError(f"Discord に接続できません: {reason}") from None


def _parse_json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _seconds(value):
    """有限で 0 以上の秒数だけを返す。それ以外（NaN、inf、負、数でない値）は None。"""
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _retry_wait(data, headers):
    from_body = _seconds(data.get("retry_after")) if isinstance(data, dict) else None
    if from_body is not None:
        return from_body
    from_header = _seconds(headers.get("retry-after"))
    # どちらも読めないときに間を置かず再試行すると、無効リクエストを重ねてしまう。
    return from_header if from_header is not None else DEFAULT_RETRY_WAIT_SECONDS


class Client:
    def __init__(self, token):
        self._token = token
        # 待ちが長すぎて待たなかったときの、次に送ってよい時刻。それまでは送らせない。
        # 残りの秒数ではなく時刻で持つ。常駐の受信係が、期限を過ぎたらまた送れるようにするため。
        # 壁時計の変更に左右されないよう、time.monotonic の値で持つ。
        self._blocked_until = None

    def wait_seconds(self):
        """次に送ってよくなるまでの秒数を返す。いま送ってよければ 0。"""
        if self._blocked_until is None:
            return 0.0
        remaining = self._blocked_until - time.monotonic()
        if remaining <= 0:
            self._blocked_until = None
            return 0.0
        return remaining

    def request(self, method, path, params=None, payload=None):
        try:
            return self._request(method, path, params, payload)
        except DiscordError as error:
            # Discord の応答や接続エラーの文面にトークンが混ざっていても、表示しない。
            raise DiscordError(
                str(error).replace(self._token, "（トークン）"), error.status, error.code
            ) from None

    def _request(self, method, path, params, payload):
        remaining = self.wait_seconds()
        if remaining:
            raise DiscordError(
                f"rate limit で、次に送れるまで {remaining:.0f} 秒あります。"
                "待たず、次のリクエストも送らずにやめました。"
            )
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bot {self._token}", "User-Agent": USER_AGENT}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(MAX_RETRIES + 1):
            status, raw_headers, raw = http_send(method, url, headers, body)
            response_headers = {key.lower(): value for key, value in raw_headers.items()}
            data = _parse_json(raw)

            if status == 429:
                wait = _retry_wait(data, response_headers)
                if attempt == MAX_RETRIES:
                    # 再試行はここでやめるが、最後の 429 の待ちも守る。期限の前に次のリクエストを送らせない。
                    self._blocked_until = time.monotonic() + wait
                    break
                if wait > MAX_WAIT_SECONDS:
                    # 待たずにやめるが、同じ Client を使い続ける常駐の受信係が、期限の前に送り直さないようにする。
                    self._blocked_until = time.monotonic() + wait
                    raise DiscordError(
                        f"rate limit（HTTP 429）の待ち時間が {MAX_WAIT_SECONDS:.0f} 秒を"
                        "超えるので、待たずにやめました。"
                    )
                time.sleep(wait)
                continue

            # コマンドは 1 回ごとに別のプロセスなので、次の呼び出しのためにここで待つ。
            if response_headers.get("x-ratelimit-remaining") == "0":
                wait = _seconds(response_headers.get("x-ratelimit-reset-after"))
                if wait and wait > MAX_WAIT_SECONDS:
                    self._blocked_until = time.monotonic() + wait
                elif wait:
                    time.sleep(wait)

            if 300 <= status < 400:
                raise DiscordError(
                    f"Discord がリダイレクトを返しました（HTTP {status}）。"
                    "トークンを守るため、リダイレクトには従いません。"
                )
            if status >= 400:
                message = data.get("message", "") if isinstance(data, dict) else ""
                code = data.get("code") if isinstance(data, dict) else None
                raise DiscordError(
                    f"Discord がエラーを返しました: HTTP {status} {message}".rstrip(), status, code
                )
            return data

        raise DiscordError(
            f"rate limit（HTTP 429）が続いたので、{MAX_RETRIES} 回の再試行でやめました。"
        )

    def channel_messages(self, channel, limit, before=None, after=None):
        """チャンネルの発言を新しい順に返す（Discord の返す順のまま）。

        before はその ID より前、after はその ID より後の発言に絞る。
        """
        params = {"limit": limit}
        if before:
            params["before"] = before
        if after:
            params["after"] = after
        with needs("発言を読む", "チャンネルを見る", "メッセージ履歴を読む"):
            return self.request("GET", f"/channels/{channel}/messages", params=params)

    def guild_of(self, channel):
        """チャンネルのあるサーバーの ID を返す。進行中のスレッドの一覧は、サーバーごとにしか取れない。"""
        with needs("チャンネルを見る", "チャンネルを見る"):
            info = self.request("GET", f"/channels/{channel}")
        guild = info.get("guild_id") if isinstance(info, dict) else None
        if not is_id(guild):
            raise DiscordError("チャンネルのあるサーバーが分かりませんでした。")
        return guild

    def active_threads(self, guild):
        """サーバーの進行中（アーカイブされていない）の公開スレッドを、1 回のリクエストで返す。"""
        with needs("スレッドの一覧を読む", "チャンネルを見る"):
            data = self.request("GET", f"/guilds/{guild}/threads/active")
        return _threads_in(data)

    def archived_threads(self, channel, since=None):
        """チャンネルのアーカイブ済みの公開スレッドを返す。since より前にアーカイブされたものは取らない。

        Discord は、アーカイブされた時刻の新しい順に返す。
        """
        threads = []
        before = None
        while True:
            params = {"limit": MAX_PAGE_SIZE}
            if before:
                params["before"] = before
            with needs("アーカイブ済みのスレッドの一覧を読む", "チャンネルを見る", "メッセージ履歴を読む"):
                data = self.request("GET", f"/channels/{channel}/threads/archived/public", params=params)
            page = _threads_in(data)
            for thread in page:
                archived = _archived_at(thread)
                if since and archived and archived < since:
                    return threads
                threads.append(thread)
            before = page[-1]["thread_metadata"].get("archive_timestamp") if page else None
            if not data.get("has_more") or not isinstance(before, str):
                return threads

    def threads(self, channel, archived_since=None):
        """チャンネルの公開スレッドを、進行中、アーカイブ済みの順に返す。"""
        active = [
            thread
            for thread in self.active_threads(self.guild_of(channel))
            if thread.get("parent_id") == channel
        ]
        return active + self.archived_threads(channel, archived_since)

    def find_thread(self, channel, spec):
        """名前か ID で、チャンネルのスレッドを 1 つ選ぶ。数字だけの指定は ID として扱う。"""
        if is_id(spec):
            try:
                with needs("スレッドを見る", "チャンネルを見る"):
                    thread = self.request("GET", f"/channels/{spec}")
            except DiscordError as error:
                if error.status != 404:
                    raise
                raise DiscordError(f"ID {spec} のスレッドはありません。") from None
            if not _is_thread(thread) or thread.get("parent_id") != channel:
                raise DiscordError(f"ID {spec} は、このチャンネルのスレッドではありません。")
            return thread
        matches = [thread for thread in self.threads(channel) if thread["name"] == spec]
        if not matches:
            raise DiscordError(
                f"「{spec}」という名前のスレッドはありません。"
                "スレッドの一覧は discord/read の --threads で見られます。"
            )
        if len(matches) > 1:
            candidates = "、".join(
                f"ID {thread['id']}（{thread_status(thread)}、最後の発言 {format_time(last_activity(thread))}）"
                for thread in matches
            )
            raise DiscordError(
                f"「{spec}」という名前のスレッドが {len(matches)} つあります。"
                f"どれか分からないので、何もしませんでした。ID で指定してください。候補: {candidates}"
            )
        return matches[0]


def is_id(value):
    # isdecimal だけだと全角の数字も通り、URL に入れられない。
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def _is_thread(thread):
    """公開スレッドとして扱える形か。非公開スレッドやフォーラムの投稿は扱わない。"""
    return (
        isinstance(thread, dict)
        and thread.get("type") == PUBLIC_THREAD
        and is_id(thread.get("id"))
        and isinstance(thread.get("name"), str)
        and isinstance(thread.get("thread_metadata"), dict)
    )


def _threads_in(data):
    threads = data.get("threads") if isinstance(data, dict) else None
    if not isinstance(threads, list):
        raise DiscordError("スレッドの一覧を読めませんでした。")
    return [thread for thread in threads if _is_thread(thread)]


def _archived_at(thread):
    try:
        return datetime.fromisoformat(thread["thread_metadata"]["archive_timestamp"])
    except (KeyError, TypeError, ValueError):
        return None


def snowflake_time(value):
    """Discord の ID から、それが作られた時刻を得る。"""
    return datetime.fromtimestamp(((int(value) >> 22) + DISCORD_EPOCH_MS) / 1000, timezone.utc)


def last_activity(thread):
    """スレッドの最後の発言の時刻。発言がまだ無ければ、スレッドの元になった発言の時刻。"""
    last = thread.get("last_message_id")
    return snowflake_time(last if is_id(last) else thread["id"])


def thread_status(thread):
    return "アーカイブ済み" if thread["thread_metadata"].get("archived") else "進行中"


def format_time(moment):
    # オーナーが読む時刻なので、実行環境のタイムゾーンによらず日本時間で表示する。
    return moment.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def sent_at(message):
    return datetime.fromisoformat(message["timestamp"])


# 表示の向きを変える文字。発言者や本文の見た目を偽装できる。
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def visible(text, keep=""):
    """端末を操作しうる制御文字を、\\x1b のような見える表記に変える。keep の文字は残す。"""

    def convert(character):
        if character in keep:
            return character
        if unicodedata.category(character) in ("Cc", "Zl", "Zp") or character in _BIDI_CONTROLS:
            code = ord(character)
            return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"
        return character

    return "".join(convert(character) for character in text)


def run_cli(run, args):
    """コマンドの本体を実行し、終了コードを返す。どの失敗でも traceback を出さない。"""
    try:
        run(args)
    except DiscordError as error:
        print(f"エラー: {visible(str(error))}", file=sys.stderr)
        return 1
    except Exception as error:
        # 例外の文面にはトークンが入りうるので、型の名前だけを表示する。
        print(f"エラー: 想定外の失敗です（{type(error).__name__}）。", file=sys.stderr)
        return 1
    return 0
