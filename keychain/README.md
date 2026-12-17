# keychain

ボットのトークンなどの秘密情報を、1Password から macOS のキーチェーンに写すための部品。

| 部品 | 役割 |
| --- | --- |
| `sync` | 対応表にある秘密情報を 1Password から読み、キーチェーンに写す |
| `sync --check` | 何も書かず、キーチェーンの値が 1Password の値と一致するかだけを表示する |

決まりは [会社のルール](../company/rules.md) にある。

## 仕組み

- 正本は 1Password の専用の保管庫 `mujin-geinou`。秘密情報を作る、入れ替えるときは、まずここを直す。
- 動かす用の写しは macOS のキーチェーン。`discord/say` などの部品は、キーチェーンだけを読む。1Password は読まない。
- `sync` は、正本から写しへの一方向だけ。キーチェーンから 1Password へは書かない。常駐も、定期的な自動実行もしない。
- 1Password を読むのは、この保管庫だけを読める専用のサービスアカウント。そのトークンもキーチェーンに置く（サービス名 `ai-talent-agency-op`、アカウント名 `service-account`）。
- どの秘密情報をどこへ写すかは、対応表 [`map.json`](map.json) に書く。保管庫名とアイテム名は秘密ではないので、Git に入れてよい。値は入れない。

## 準備

オーナーが 1 回だけ行う。Python 3 の標準ライブラリだけで動く。macOS が前提。

### 1. 1Password CLI を入れる

```sh
brew install 1password-cli
```

### 2. 保管庫とサービスアカウントを作る

1. 1Password に、保管庫 `mujin-geinou` を作る。事務所の秘密情報だけを入れる。
2. 1Password.com の「デベロッパー」から、サービスアカウントを作る。読める保管庫は `mujin-geinou` だけ、権限は読み取り（`read_items`）だけにする。
3. 作成の最後に表示されるトークンを控える。トークンは 1 回しか表示されない。

サービスアカウントが読める保管庫は、作ったあとでは変えられない。変えたいときは作り直す。

### 3. サービスアカウントのトークンをキーチェーンに入れる

`-w` を最後に置くと、トークンを画面に出さずに入力を求められる。コマンドの引数にトークンを書かない。

```sh
security add-generic-password -s ai-talent-agency-op -a service-account -w
```

入れ直すときは `-U` を足す。

### 4. 秘密情報を保管庫に入れる

保管庫 `mujin-geinou` に、対応表のアイテムを作り、`credential` 欄に値を入れる（「API 認証情報」の種類で作ると、この欄がある）。

| アイテム | 中身 | 写し先のキーチェーン（サービス名 / アカウント名） |
| --- | --- | --- |
| `discord-president` | 社長のボットのトークン | `ai-talent-agency-discord` / `president` |
| `discord-producer` | プロデューサーのボットのトークン | `ai-talent-agency-discord` / `producer` |
| `discord-talent-01` | タレントのボットのトークン | `ai-talent-agency-discord` / `talent-01` |
| `discord-general-affairs` | 総務のボットのトークン | `ai-talent-agency-discord` / `general-affairs` |
| `discord-composer` | 作曲のボットのトークン | `ai-talent-agency-discord` / `composer` |
| `discord-identity` | 名乗りの係のボットのトークン | `ai-talent-agency-discord` / `identity` |

### 5. 写して、確かめる

```sh
keychain/sync
keychain/sync --check
```

## 使い方

```sh
keychain/sync
```

対応表の全項目を 1Password から読み、キーチェーンに入れる。すでにあれば上書きする。写した項目の名前と件数を表示する。値は表示しない。

次は全 6 件が成功した場合の出力例で、実際の同期結果ではない。

```text
写しました: discord-president（キーチェーン ai-talent-agency-discord / president）
写しました: discord-producer（キーチェーン ai-talent-agency-discord / producer）
写しました: discord-talent-01（キーチェーン ai-talent-agency-discord / talent-01）
写しました: discord-general-affairs（キーチェーン ai-talent-agency-discord / general-affairs）
写しました: discord-composer（キーチェーン ai-talent-agency-discord / composer）
写しました: discord-identity（キーチェーン ai-talent-agency-discord / identity）
6 件のうち 6 件を写しました。
```

```sh
keychain/sync --check
```

何も書かず、項目ごとに「一致」「不一致」「キーチェーンにない」のどれかを表示する。値もハッシュも表示しない。

どちらも、全項目がうまくいったとき（`--check` では全項目が一致のとき）だけ 0 で終わる。1 つの項目が失敗しても、残りの項目は続ける。次のときは、残りの項目を続けずにやめる。

- `op` が入っていない。
- サービスアカウントのトークンがキーチェーンにない。
- 1Password のリクエスト数が上限に達した。

## 上限

個人向けの 1Password では、サービスアカウントに次の上限がある。

- アカウント全体で、1 日 1,000 リクエスト。
- トークンごとに、1 時間 1,000 回の読み取り。

このため、発言のたびに 1Password を読む形にはしていない。`sync` と `sync --check` は、1 回の実行で、対応表の項目 1 件につき `op read` を 1 回呼ぶ。写しを取るのは、準備のときと、秘密情報を入れ替えたときだけにする。

いまの使用量は、サービスアカウントのトークンを使って `op service-account ratelimit` で見られる。

## 秘密情報を入れ替えるとき

ボットのトークンを入れ替える場合。

1. 発行元（Discord なら開発者ポータル）で、新しいトークンを発行する。
2. 1Password の保管庫 `mujin-geinou` の、そのアイテムの `credential` 欄を新しい値にする。
3. `keychain/sync` で写す。
4. `keychain/sync --check` で、全項目が一致することを確かめる。
5. `discord/read` などで、新しいトークンで動くことを確かめる。
6. 受信係（`discord/listen`）は、トークンを起動したときにだけ読む。launchd で動かしているなら、[`discord/README.md`](../discord/README.md) の「launchd で動かす」の手順で、入れたときのラベルのジョブを起動し直す。

サービスアカウントのトークンを入れ替える場合。

1. 1Password.com で、サービスアカウントのトークンを作り直す。
2. `security add-generic-password -U -s ai-talent-agency-op -a service-account -w` で、キーチェーンに入れ直す。
3. `keychain/sync --check` で、読めることを確かめる。

秘密情報が漏れたかもしれないときは、まず発行元で無効にしてから、上の手順で入れ替える。

## 秘密情報を足すとき

X の API キーなどを足すときは、保管庫にアイテムを作り、`map.json` の `items` に 1 件足す。

| キー | 意味 |
| --- | --- |
| `name` | 表示に使う名前 |
| `op_reference` | 1Password の参照。`op://保管庫/アイテム/欄` の形 |
| `keychain_service` | 写し先のキーチェーンのサービス名 |
| `keychain_account` | 写し先のキーチェーンのアカウント名 |
| `pending` | 無くてよい。`true` にすると「まだ」の項目になる。1Password にアイテムをまだ作っていない項目に付ける |

「まだ」の項目は、`sync` も `sync --check` も 1Password を読まず、「まだ: 名前」と表示するだけで、件数にも終了コードにも数えない。ほかの項目の失敗は、そのまま終了コード 1 になる。アイテムを作ったら、`pending` を消してから `sync` を実行する。型番を全部の場所でそろえるために（`ledger/check` が確かめる）、アイテムより先に対応表へ足すときに使う。

使える文字は、英数字と `.` `_` `-`。先頭は英数字。空白や日本語を含む名前のアイテムは、参照に書けない。サービスアカウントのトークンの置き場所（`ai-talent-agency-op`）は、写し先にできない。

## 秘密情報の守り

- 秘密の値を、表示、エラー文、例外、traceback のどこにも出さない。想定外の失敗では、例外の型の名前だけを表示する。
- `op` と `security` が失敗したときの出力は、値が混ざりうるので表示しない。終了コードと、次に確かめることだけを表示する。
- サービスアカウントのトークンは、`op` の子プロセスにだけ、環境変数 `OP_SERVICE_ACCOUNT_TOKEN` として渡す。自分のプロセスの環境や、`security` の子プロセスには渡さない。
- 子プロセスには、親の環境のうち `PATH` `HOME` `USER` `LOGNAME` `TMPDIR` `LANG` だけを引き継ぐ。親の環境に `OP_CONNECT_HOST` や `OP_CONNECT_TOKEN` があると、`op` はサービスアカウントのトークンより先にそちらを使うので、渡さない。ほかの認証情報も `op` と `security` に渡らない。プロキシの環境変数も引き継がない。
- `security -i` に渡すコマンドの 1 行は、エスケープ後の全体で 3,000 バイトまで。越えるときは、`security` を起動する前に、写さずにエラーにする。
- 読んだ値が空のとき、改行や空白を含むとき、ASCII の印字できる文字以外を含むときは、写さずにエラーにする。
- キーチェーンに書いたあと読み直し、渡した値と一致しなければエラーにする。

### 値をコマンドの引数に載せない

コマンドの引数は、`ps` などでほかのプロセスから見える。そこで、キーチェーンに書くときは `security -i` を使い、`add-generic-password` の 1 行を標準入力で渡す。値は引数にも環境変数にも載らない。読むときの値は、`op` と `security` の標準出力からパイプで受け取る。

`security -i` は、語の中の `\` を次の 1 文字のエスケープとして読み、語の先頭の `"` と `'` を引用符として読む。そのため、値の中の `\` `"` `'` の前に `\` を足して渡す。

確かめたこと（一時的なキーチェーンと作り物の値で、macOS 26 の `security` を使った）。

- `security -i` に標準入力で渡した `add-generic-password -U` で、新しく入る、上書きできる。
- 失敗したときは、`security -i` の終了コードが 0 以外になる。
- `\` `"` `'` の読まれ方は上のとおりで、ほかの記号はそのまま通る。
- 3,000 文字の値でも、1 行として読まれる。

Apple の公開ソース（`SecurityTool/macOS/security.c` の `MAX_LINE_LEN`）では、`security -i` の行のバッファは 4,096 バイト。越えた分は拒否されず、次のコマンドとして読まれる。そのため、上限をバッファより小さく、上で確かめた長さの内側の 3,000 バイトにしている。

## 実物で確かめたこと

- `keychain/sync` と `keychain/sync --check` は、オーナーが実際の 1Password とキーチェーンで実行し、対応表の 4 件とも写せて一致した（3 件は 2026-12-03 の朝、4 件目は総務の加入後）。5 件目（`discord-composer`、2026-12-05 に対応表に足した）と 6 件目（`discord-identity`）は、下の項目にある。
- `discord-composer` は、オーナーが 2026-12-14 に 1Password の保管庫 `mujin-geinou` にアイテムを作り、`credential` 欄にトークンを保存したと回答したため、対応表の `pending` を外した。その後、2026-12-16 の一次請けの同期（下の `discord-identity` の項目）で、6 件の 1 つとして写し、一致した。「まだ」の項目を飛ばす動きは、テストで確かめただけで、実際の 1Password とキーチェーンでは確かめていない。
- `discord-identity`（2026-12-15 に対応表に足した）は、オーナーが 2026-12-16 に 1Password の同名アイテムの `credential` 欄にトークンを保存済みと回答したため、対応表の `pending` を外した。その後、一次請けが 2026-12-16 に `keychain/sync` で対応表の 6 件を写し、`keychain/sync --check` で 6 件とも一致した（どちらも終了コード 0）。受信係の稼働と会話の成功は [`discord/`](../discord/README.md) にある。

## 未確認の点

- 「参照が見つからない」と「上限に達した」は、`op` のエラーの文言から見分けている。実際の文言では確かめていない。見分けられなかったときは、確かめることを並べた一般のエラーになる。
- `op read` 1 回が、上限のリクエスト何回分に数えられるかは確かめていない。

## テスト

```sh
python3 -m unittest discover -s keychain -v
```

`op` と `security` を差し替えるので、実際の 1Password とキーチェーンには触らない。

## ファイル

| ファイル | 役割 |
| --- | --- |
| `sync` | 写す、確かめる |
| `map.json` | 対応表 |
| `test_sync.py` | テスト |
