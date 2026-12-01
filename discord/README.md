# discord

メンバー（社長、プロデューサー、タレント）が、Discord の非公開サーバーで自分のボット用アカウントとして会話するための部品。

| 部品 | 役割 | 状態 |
| --- | --- | --- |
| `say` | 指定したメンバーのボットとして、チャンネルに 1 通投稿する | ある |
| `read` | チャンネルの直近の会話を表示する | ある |
| 起こす | Discord の新しい発言で、宛先のメンバーを Orca で起こす常駐の受信係 | 第 2 段階で足す |

第 1 段階では、会話の中身は Discord に書き、「次はあなたの番」という合図だけ Orca のメッセージで渡す。

設計は [Discord での会話 設計書](../docs/superpowers/specs/2026-12-02-discord-conversation-design.md)、決まりは [会社のルール](../company/rules.md) にある。

## 準備

Python 3 の標準ライブラリだけで動く。macOS が前提（トークンをキーチェーンから読むため）。

### 1. ボット用アカウントを作る

Discord の開発者ポータルで、メンバー 1 人につき 1 つボット用アカウントを作り、サーバーに招待する。普通のユーザーアカウントは使わない。

ボットには、チャンネルを見る、メッセージを送る、メッセージ履歴を読む権限が要る。`read` で他のメンバーの本文が「（本文なし）」になるときは、開発者ポータルでそのボットの Message Content Intent が有効かを確かめる（この権限の扱いは未確認。設計書の「未確認の点」を参照）。

### 2. トークンをキーチェーンに入れる

メンバーごとに 1 回、次を実行する。`-w` を最後に置くと、トークンを画面に出さずに入力を求められる。

```sh
security add-generic-password -s ai-talent-agency-discord -a president -w
```

`-a` にはメンバーの識別子（`members/` のファイル名: `president`、`producer`、`talent-01`）を入れる。入れ直すときは `-U` を足す。

トークンは環境変数やファイルからは読まない。リポジトリ、チャット、コマンドの引数に書かない。

### 3. 設定ファイルを作る

```sh
cp discord/config.example.json discord/config.local.json
```

`discord/config.local.json` の `channels` に、チャンネル名とチャンネル ID の対応を書く。このファイルは `.gitignore` に入っていて、Git には入らない。実在のサーバー ID とチャンネル ID をリポジトリに入れない。

| キー | 意味 |
| --- | --- |
| `channels` | チャンネル名とチャンネル ID の対応 |
| `say_limit` | 1 人が 1 つのチャンネルで直近 30 分に発言できる数。省くと 10 |

## 使い方

発言の前に、直近の会話を読む。

```sh
discord/read --as producer --channel 会議室 --limit 30
```

古い順に「時刻 発言者: 本文」で表示する。`--limit` は 1〜100 で、省くと 30。

```sh
discord/say --as president --channel 会議室 --text-file <本文のファイル>
discord/say --as president --channel 会議室 --text "短い本文"
```

`say` は次のとき投稿せず、理由を表示して 0 以外で終了する。

- 本文が 2000 文字を超える（黙って切らない）。
- 同じメンバーの、そのチャンネルでの直近 30 分の発言が上限に達している。数は投稿のたびにチャンネルの履歴から数え、状態ファイルは持たない。
- メンバーが `members/` にない、チャンネルが設定ファイルにない、トークンがキーチェーンにない。

`say` の投稿では、@everyone、@here、ロールへのメンションは働かない。メンバー個人へのメンションは働く。

## rate limit

上限値をコードに固定していない。429 のときは応答の `retry_after`（なければ `Retry-After` ヘッダー）のとおり待って再試行し、5 回の再試行でやめる。応答の `X-RateLimit-Remaining` が 0 のときは、`X-RateLimit-Reset-After` だけ待ってから終わる。

## テスト

```sh
python3 -m unittest discover -s discord -v
```

HTTP とキーチェーンを差し替えるので、実際の Discord には接続しない。

## ファイル

| ファイル | 役割 |
| --- | --- |
| `say` | 発言する |
| `read` | 読む |
| `discord_common.py` | `say` と `read` が共有する部品（HTTP、設定、トークンの取得） |
| `config.example.json` | 設定ファイルの見本 |
| `test_discord.py` | テスト |
