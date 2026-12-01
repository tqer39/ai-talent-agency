"""say と read が共有する部品: 設定、トークンの取得、HTTP。"""

import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

API_BASE = "https://discord.com/api/v10"
# Discord は「DiscordBot ($url, $versionNumber)」の形式を求める。形式が違うと遮断されうる。
USER_AGENT = "DiscordBot (https://github.com/tqer39/ai-talent-agency, 0.1.0)"
KEYCHAIN_SERVICE = "ai-talent-agency-discord"
MAX_RETRIES = 5
HTTP_TIMEOUT_SECONDS = 30
MAX_PAGE_SIZE = 100

DISCORD_DIR = Path(__file__).resolve().parent
CONFIG_PATH = DISCORD_DIR / "config.local.json"
MEMBERS_DIR = DISCORD_DIR.parent / "members"


class DiscordError(Exception):
    """利用者にそのまま見せるエラー。トークンを含めない。"""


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
    return token


def http_send(method, url, headers, body):
    """1 回だけ送り、(ステータス, ヘッダー, 本文) を返す。テストではこの関数を差し替える。"""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()
    except OSError as error:
        # from None: 例外の連鎖から、トークンを持つリクエストをたどれないようにする。
        reason = getattr(error, "reason", error)
        raise DiscordError(f"Discord に接続できません: {reason}") from None


def _parse_json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _seconds(value):
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return None


def _retry_wait(data, headers):
    from_body = _seconds(data.get("retry_after")) if isinstance(data, dict) else None
    if from_body is not None:
        return from_body
    from_header = _seconds(headers.get("retry-after"))
    # どちらも読めないときに間を置かず再試行すると、無効リクエストを重ねてしまう。
    return from_header if from_header is not None else 1.0


class Client:
    def __init__(self, token):
        self._token = token

    def request(self, method, path, params=None, payload=None):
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
                if attempt == MAX_RETRIES:
                    break
                time.sleep(_retry_wait(data, response_headers))
                continue

            # コマンドは 1 回ごとに別のプロセスなので、次の呼び出しのためにここで待つ。
            if response_headers.get("x-ratelimit-remaining") == "0":
                wait = _seconds(response_headers.get("x-ratelimit-reset-after"))
                if wait:
                    time.sleep(wait)

            if status >= 400:
                message = data.get("message", "") if isinstance(data, dict) else ""
                raise DiscordError(f"Discord がエラーを返しました: HTTP {status} {message}".rstrip())
            return data

        raise DiscordError(
            f"rate limit（HTTP 429）が続いたので、{MAX_RETRIES} 回の再試行でやめました。"
        )

    def channel_messages(self, channel, limit, before=None):
        """チャンネルの発言を新しい順に返す（Discord の返す順のまま）。"""
        params = {"limit": limit}
        if before:
            params["before"] = before
        return self.request("GET", f"/channels/{channel}/messages", params=params)


def sent_at(message):
    return datetime.fromisoformat(message["timestamp"])
