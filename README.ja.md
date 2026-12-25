# claude-spillway

[![PyPI](https://img.shields.io/pypi/v/claude-spillway)](https://pypi.org/project/claude-spillway/)
[![Python](https://img.shields.io/pypi/pyversions/claude-spillway)](https://pypi.org/project/claude-spillway/)

[English README is here](README.md)

[Claude Code](https://claude.com/claude-code) 用の、quota連動フェイルオーバープロキシです。

`claude-spillway` はClaude CodeとAnthropic APIの間に立つプロキシです。通常はAnthropicへそのまま転送しますが、すべてのレスポンスに付与されるレート制限ヘッダーを監視し、あなたのquota(Claude Pro/Max/Teamサブスクリプションなら5時間窓・週次窓の利用率、APIキー課金なら従来のリクエスト数/トークン数の残量)が逼迫すると、自動的に`POST /v1/messages`のトラフィックを[Ollama Cloud](https://ollama.com)へ「溢れさせ(spill over)」ます。quotaが回復すれば自動的にAnthropicへ戻ります。

これは非常に具体的な悩みを解決するために作りました: Claudeサブスクリプションと Ollama Cloud の両方に課金しているなら、セッション途中でAnthropicのレート制限に完全にブロックされてしまうより、(多くの場合より安価で余裕のある) Ollamaのquotaを自動的に消費してほしい、というものです。

![claude-spillwayのダッシュボード。Claudeアカウントごとの5時間窓・週次窓・Fable週次枠の残量と、Ollama Cloudの残量を並べて表示](docs/images/dashboard-ja.png)

各バックエンドの状況をブラウザで一覧できます。各ウィンドウの残量、リセットまでのカウントダウン、プロキシが切り替える閾値の目盛りが並びます。複数のClaudeアカウントで使っている場合は、アカウントごとにカードが並び、フェイルオーバーの状態もアカウントごとに分かります。ページはプロキシ自身が `http://127.0.0.1:8787/_spillway/` で配信するため別のプロセスは不要で、`monitor` の画面にもURLが表示されます。日本語・英語はページ上で切り替えられます。

同じ内容をターミナルで見るのが `claude-spillway monitor` です。

![claude-spillway monitorのTUI。アカウントごとの残量の表と、Ollama Cloudの表を表示](docs/images/monitor-ja.png)

上の2枚は、作りもののデータによるデモ(`claude-spillway demo`)の画面です。手元で見た目を確かめたい場合も、このコマンドで実際のアカウント無しに表示できます。

## 仕組み

```
Claude Code --ANTHROPIC_BASE_URL--> claude-spillway --> Anthropic API
                                          |
                                          '--(quota逼迫)--> Ollama Cloud
                                                             (Anthropic互換の
                                                              /v1/messages)
```

- Anthropicからのすべてのレスポンスには、レート制限ヘッダー(サブスクリプションプランなら`anthropic-ratelimit-unified-5h-utilization`/`anthropic-ratelimit-unified-7d-utilization`、APIキー課金なら`anthropic-ratelimit-{requests,tokens}-{limit,remaining}`)が付与されています。claude-spillwayはこれを毎リクエストで読み取るだけなので、利用状況を知るための追加のAPI呼び出しは不要です。
- 5時間枠と週次枠(APIキー課金ならリクエスト数とトークン数の枠)のうち、より逼迫している方の残量比率が`fallback_threshold_pct`(デフォルト10%)を下回ると、以降の`POST /v1/messages`は`model_mapping`設定に従ってモデル名を書き換えた上でOllama Cloudへルーティングされます。
- claude-spillway自体はAnthropicの認証情報を保持する必要がありません。Claude Codeが送ってくる`Authorization`/`x-api-key`ヘッダーをそのまま横流しするだけです。Ollama Cloud側だけ、設定ファイルにAPIキーが必要です(Ollama側のAnthropic互換エンドポイントは`x-api-key`を受け付けず`Authorization: Bearer`のみ有効なため。[ollama/ollama#16922](https://github.com/ollama/ollama/issues/16922)参照)。
- このAPIキーはプロキシが付けるため、ブラウザが別のWebページのために送ったリクエスト(`Origin`ヘッダーが異なるもの)は403で断ります。
- バックグラウンドのプローブが、OAuthの使用量エンドポイント(Claude Code自身が`/usage`で参照しているもの)からquotaを読み取ります。**quotaを一切消費せず**、各ウィンドウのリセット時刻も取得できます。残量比率が`recovery_threshold_pct`(デフォルト20%。fallback閾値より意図的に高く設定し、フラッピングを防止)を上回ったら、Anthropicへ切り戻します。このエンドポイントはOAuth専用かつ公開APIではないため、利用できない場合は中継したレスポンスのヘッダーへ、さらにトラフィックが流れないフォールバック中に限り、わずかにquotaを消費する軽量な`/v1/messages`リクエストへとフォールバックします。

### 複数のClaudeアカウントで使う場合

1つのclaude-spillwayに、複数のClaudeアカウントのClaude Codeを向けられます(例: あるウィンドウは個人のサブスクリプション、別のウィンドウはTeamの席)。quotaはアカウントごとのものなので、残量の追跡とフェイルオーバーの判定もアカウントごとに行います。片方のquotaが尽きても、もう片方はAnthropicへ流れ続けます。Ollama Cloudの状態は全アカウントで共通です。

- アカウントは、Claude Codeがリクエスト本文に載せるアカウント識別子(`metadata.user_id` 内の `account_uuid`)と、レスポンスの `anthropic-organization-id`(組織)で見分けます。数時間ごとに更新されるOAuthトークンが変わっても、同じアカウントとして追い続けます。どちらも無い場合は、認証情報ごとに別のアカウントとして扱います。
- ダッシュボードとTUIは、アカウントが2つ以上あるときだけ、Anthropicのカード(表)をアカウントごとに並べます。`/_spillway/status` の `accounts` に全アカウントの内訳が入り、最上位の `mode` / `anthropic` は直近に使われたアカウントの値です。
- Fableだけの週次枠(Claude Codeが「Fable limit」と表示するもの)も、アカウントごとに表示します。Anthropicはこの枠を、Fableへのリクエストの応答にだけ `anthropic-ratelimit-unified-7d_oi-*` ヘッダーで返すため、値はFableを使ったときにしか更新されません(観測時刻を併せて表示します)。この枠が尽きても他のモデルは使えるので、フェイルオーバーの判定には使いません。
- 各アカウントの直近の観測値(使用率・リセット時刻)は `~/.local/share/claude-spillway/accounts-state.json` に保存し、起動時に復元します。再起動の直後から、通信を待たずに全アカウントの残量が表示されます。リセット時刻を過ぎた窓は、回復済み(残量100%)として扱います。保存するのは識別子と観測値だけです。`quota.persist_readings: false` で無効にできます。
- 認証情報は、これまでどおりメモリ上に控えるだけで保存しません。しばらく使われていないアカウントは、控えたトークンが失効した時点で残量の更新が止まり、次のリクエストで再開します。

#### 新しいセッションを始めるアカウントを選ぶ

プロキシはリクエストの認証情報を差し替えません。選べるのは「新しいセッションをどのアカウントで始めるか」で、これは起動ラッパー `claude-spillway-launch` が行います。ラッパーは `CLAUDE_CONFIG_DIR` を設定してClaude Codeを起動するだけで、認証情報には触れません。セッションの途中でアカウントが変わることはありません。

1. アカウントを追加します。

   ```sh
   claude-spillway account add team            # 設定ディレクトリは ~/.claude-profiles/team
   claude-spillway account add team ~/somewhere/team   # 場所を指定する場合
   ```

   このコマンドは次を行います。
   - 設定ディレクトリを作り、メインの設定ディレクトリ(`~/.claude`)から `projects`・`plugins`・`CLAUDE.md`・`settings.json`・`settings.local.json` をシンボリックリンクで共有する(`--no-share` で省略。サインイン情報は共有しません)
   - 設定ファイルの `accounts.profiles` に追記する(コメントは保たれ、書き換え前の内容は `config.yaml.spillway-bak-<日時>` に残ります)。初回は、いま使っているアカウントも `default` という名前で先頭に登録します
   - 続けて `claude auth login` をその設定ディレクトリ向けに起動する(`--no-login` で省略)。サインイン情報はClaude Code自身がプロファイル内に保存し、claude-spillwayは受け取りません

2. 必要なら、設定ファイルでプロジェクトを紐づけます([config.example.yaml](config.example.yaml)参照)。先頭のプロファイルが、残量に大差が無いときに優先されるアカウントです。

   ```yaml
   accounts:
     profiles:
       - name: default
         config_dir: ~/.claude
       - name: team
         config_dir: ~/.claude-profiles/team
         projects:            # この配下のセッションは常に team
           - ~/work/acme/*
   ```

3. Claude Codeをラッパー経由で起動します。
   - ターミナル: `alias claude='claude-spillway-launch claude'`
   - VS Code拡張機能: ユーザー設定の `claudeCode.claudeProcessWrapper` に `claude-spillway-launch` のフルパスを指定(ワークスペース設定には書けない項目です)

アカウントは次の順で決まります。

| 順 | 決め方 | 用途 |
|---|---|---|
| 1 | 環境変数 `CLAUDE_SPILLWAY_ACCOUNT=<名前>` | そのセッションだけ指定する |
| 2 | `claude-spillway account pin <名前> [--path DIR] [--once]` | ディレクトリ(配下を含む)を固定する。`--once` は次の1セッションだけ |
| 3 | 設定の `projects` | プロジェクトをアカウントに紐づける |
| 4 | 余裕が最も大きいアカウント | 上のどれにも該当しない場合 |

- `CLAUDE_CONFIG_DIR` が既に設定されていれば、ラッパーは上書きしません。
- 選んだプロファイルがサインイン済みの場合、ラッパーは環境変数 `CLAUDE_CODE_OAUTH_TOKEN`・`ANTHROPIC_AUTH_TOKEN`・`ANTHROPIC_API_KEY` を外して起動します。これらはプロファイルのサインインより優先されるため、残したままだと、どのプロファイルを選んでも同じアカウントで動いてしまいます。
- 4の「余裕」は、アカウントごとに5時間窓・週次窓・Fableだけの週次枠の残量を比べ、最も少ないものを取った値です(アカウントは最初に尽きる窓までしか使えないため)。観測できていない窓は計算から外します。Fableを使わない場合は `consider_fable: false` でFableの枠を外せます。
- 4では、最良のアカウントとの差が `prefer_margin_pct`(既定10ポイント)以内なら、先に書いたプロファイルを選びます。プロキシがまだ見ていないアカウントは満タンとして扱います。
- 残量で選んだアカウントは、そのディレクトリでは `sticky_minutes`(既定300分)のあいだ使い続けます。エディタの拡張機能は1ウィンドウで複数のプロセスを起動するため、それらを同じアカウントに揃えるためです。そのアカウントの残量が少なくなれば、期限前でも選び直します。
- `claude-spillway account list` で、各アカウントの残量と、現在のディレクトリで選ばれるアカウントを確認できます。判断の履歴は `~/.local/share/claude-spillway/launch.log` に残ります。

#### しばらく使わないアカウントを凍結する

```sh
claude-spillway account freeze team     # 凍結する
claude-spillway account unfreeze team   # 元に戻す
```

- 凍結すると、設定のそのプロファイルに `frozen: true` が1行足されます(解除で消えます)。プロファイル・サインイン・固定はそのまま残ります。
- 凍結中のアカウントは、起動ラッパーが選びません。そのアカウントへの固定や `projects` は無視して、次の規則で選びます。`CLAUDE_SPILLWAY_ACCOUNT` で名指しした場合はエラーになります。
- プロキシは凍結中のアカウントのquotaを確認せず、ステータスやダッシュボードにも載せません。稼働中のプロキシは設定ファイルの変更を検知して反映するので、再起動は要りません。
- 既に開いているセッションはそのまま動きます。凍結しても、そのアカウントの通信は止めません。
- 最後の1つのアカウントは凍結できません。

### なぜ`/v1/messages`だけをフェイルオーバー対象にしているか

フェイルオーバーの対象は実際の推論呼び出し(`POST /v1/messages`)のみです。`/v1/messages/count_tokens`やモデル一覧取得等の補助エンドポイントは、常にAnthropicへ転送され、Ollamaには一切送られません。これは意図的な設計です。Ollama Cloudの Anthropic互換シムは、未対応のエンドポイントへのリクエストを受けるとハングし、サーバーが再起動してしまうという既知の問題があり([ollama/ollama#13949](https://github.com/ollama/ollama/issues/13949))、トークン数が取れない程度では済まない影響が出るためです。

### Ollama Cloud側のquota可視性について

Ollama Cloudには、ドキュメント化された公式のquota APIが**依然として存在せず**([ollama/ollama#15663](https://github.com/ollama/ollama/issues/15663), [#16448](https://github.com/ollama/ollama/issues/16448))、推論レスポンスにもレート制限ヘッダーが一切付きません。非公開の `GET /api/usage` は2026-10まではAPIキーでセッション窓・週次窓の使用率を返していましたが、現在はリクエスト数しか返しません。quota(%)と**正確なリセット時刻**は、ログインが必要なアカウントの設定ページ(<https://ollama.com/settings> のUsageタブ)にしか表示されません。

これを読むには、`ollama-login` で一度ログインします。インストール済みのChromeをPlaywright(任意依存)経由で操作するため、`login` extra 付きでインストールしてください:

```bash
uv tool install 'claude-spillway[login]'   # または: pip install 'claude-spillway[login]'
claude-spillway ollama-login
```

ブラウザが開くので、そこでログインします(ログイン操作そのものは自動化しません)。ログインが済むと、セッションCookieが**有効期限付きで** `~/.config/claude-spillway/ollama-session.json`(権限0600)に保存されます。ブラウザのプロファイルも保存されるため、プロファイルがログイン済みの間は、次回以降の実行はheadlessのままCookieを書き出します。プロキシはこのファイルを読み直すので、再起動は不要です。

- セッションの有効期限(ログインから約90日)はダッシュボードとTUIに表示されます。残り14日未満で黄色、失効すると赤になるので、その時点で `ollama-login` を再実行してください。
- ログインには画面が必要です。SSH経由の場合は `DISPLAY`(と `XAUTHORITY`)をデスクトップのセッションに向けるか、画面のあるマシンで実行してファイルをコピーしてください。
- `--headed` で常にブラウザを表示します。Chromeが無い環境では `--channel chromium` でPlaywright同梱のブラウザを使えます(`playwright install chromium` が必要)。
- ファイルの代わりに、`ollama.session_cookie` にCookieの値を直接書くこともできます。ファイルより優先されますが、有効期限は不明になります。

設定ページはプローブごとではなく `ollama.usage_page_interval_seconds`(デフォルト120秒)ごとに読みます。設定ページはAPIではないため、ページ構成が変わった場合はエラーではなく「データなし」に縮退します。

Cookie未設定の場合、Ollama側のquotaは不明のままとなり、ルーティングはOllamaに余裕がある前提で動きます(`ollama_min_remaining_pct` のガードは働きません)。

### Ollamaへ送らないモデル

Ollama側に代わりになるものが無いモデルは、`routing.anthropic_only_models` に名前のパターンを書くと、フェイルオーバーの対象から外せます。該当するリクエストは、アカウントがフォールバック中でもAnthropicへ送り続けます。quotaが尽きていれば、Anthropicのレート制限エラーがそのまま返ります。

```yaml
routing:
  anthropic_only_models:
    - "claude-fable-*"
```

### Ollama Cloudが使えない場合

次のいずれかに該当する間、Ollama Cloudは「フェイルオーバー先として使えない」ものとして扱います。フェイルオーバーは行わず(Anthropicのquotaを最後まで使います)、ダッシュボードとTUIはOllamaのカードと閾値・ポリシーの表示を隠し、代わりに「フォールバック停止中」とその理由を表示します。

| 理由 | 判定 | 解除 |
|---|---|---|
| `not_configured` | `ollama.api_key` が空 | 設定して再起動 |
| `no_allocation` | 設定ページに使用率メーターが無く、従量課金の残高も$0(サブスクリプション停止後の状態) | メーターが再び読めた時点で自動 |
| `payment_required` | フェイルオーバーしたリクエストにOllamaがHTTP 402を返した | 1時間後に再試行 |

402を受けたリクエストはクライアントへ返さず、そのままAnthropicへ送り直します。状態は `/_spillway/status` の `ollama.available` / `ollama.unavailable_reason` でも確認できます。モデル名を名指しした直結ルーティング(`direct_models`)はこの判定の対象外です。

### Ollamaのリセット時刻について(予測表示)

設定ページからは正確なリセット時刻が得られます。リセット時刻を含まない読み取り(旧来の `/api/usage` の形式)の場合に限り、利用率の動きからの**予測表示**を行います。利用率は窓がリセットされない限り下がらないため、上昇を検出した時刻を「新しい窓の始点」とみなし、「始点＋窓の最大長(セッション窓は5時間、週次窓は7日)」を**リセットが確実に済んでいる上限時刻**として表示します。真の値はこれより早い可能性があるため、`~`を付けて実測値と区別します。

この予測は表示専用であり、ルーティング判断には使われません。`burn_rate_balance`ポリシーは、実測のリセット時刻があればそれを使い、無ければ「始まったばかり」として扱うため、予測値に依存しません。

ステータスエンドポイントとTUIでは、これに加えてこのプロキシを経由したトラフィックのみの自己計測値(中継リクエスト数、失敗数、直近のステータスコード)も報告します。

### バックエンドの選択

両者のquotaが見えるようになったため、どちらも逼迫していない状況での選択を `routing.policy` で指定できます。

- `anthropic_first`(デフォルト) — Anthropicが逼迫するまで使い続け、逼迫したらフェイルオーバーする。従来の挙動
- `weekly_balance` — 短い窓が両方とも余裕のある間(`balance_session_floor_pct`)は、**週次窓**の残量が多い方を優先する。相手側が `balance_margin_pct` 以上優っている場合のみ切り替えるため、拮抗した2者間で振動しない
- `burn_rate_balance` — 窓ごとに「残量 ÷ (リセットまでの時間 ÷ 窓の全長)」を求め、バックエンドごとに最も逼迫した窓を採用し、その値が良い方を優先する。リセット時刻が不明な場合(セッションCookie未設定時のOllama)は「窓が始まったばかり」と仮定して最も甘く見積もるため、不明であることを根拠に焦りは生まない。`anthropic_priority_weight`(デフォルト1.1)により比較はClaudeサブスクリプション側に傾く。拮抗していればAnthropicが勝ち、約9%劣るまでトラフィックはOllamaへ移らない。ある側がリセットまでに使い切りそうなペースでquotaを消費している場合の安全弁として使う

- `most_headroom` — 双方を「最も逼迫した窓」で比べ、余裕のある側を優先する。バックエンドは最初に尽きる窓までしか使えないので、観測できている窓の残量のうち最小のものを、その側の余裕とみなす(Anthropic: 5時間窓と週次窓。Ollama: セッション窓と週次窓。週次窓しか読めなければそれだけ)。`anthropic_priority_weight` と `balance_margin_pct` は他のポリシーと同じように働く。Fableだけの週次枠は比較に含めない

ポリシーに関係なく、常時2つのガードが働きます。

- **Ollama枯渇ガード** — Ollama側の残量が `ollama_min_remaining_pct` を下回っている場合はフェイルオーバー先にしない(袋小路を別の袋小路に取り替えるだけのため)
- **逆フェイルオーバー** — Ollama Cloudは特定モデルへのアクセス集中時に遅延・失敗することがある。`ollama_failure_threshold` 回連続で失敗したらAnthropicへ戻す。ただしAnthropicの5時間窓に `reverse_failover_min_5h_pct` 以上の残量がある場合に限り、戻した後は `reverse_failover_cooldown_seconds` の間Ollamaを使わない

さらに上位のハードガードとして、Anthropicの残量が `quota.fallback_threshold_pct` を下回った場合は、ポリシーに関係なくフェイルオーバーします。

## Ollamaのモデルを意図的に使う

フェイルオーバーはquotaで行き先を決めますが、**名前**で決めることもできます。Ollama Cloudにしか存在しないモデルをClaude Codeに指定すると、Anthropicのquotaの状態に関わらず、プロキシがそのままOllamaへ送ります。

これが成立するのは、Claude Codeのモデル名検証の仕組みによります。Claude Codeは一覧を参照するのではなく、実際に1トークンの `POST /v1/messages` を送って結果を見ています。このリクエストは `ANTHROPIC_BASE_URL`、つまりこのプロキシを通ります。`glm-5.3-flash:cloud` をAnthropicへ中継しても404にしかならず、それがまさにClaude Codeの言う `Model '...' not found` です。代わりにOllamaから応答すれば、その名前は使えるようになります。

どの名前が該当するかは、Ollama自身の一覧(`GET /api/tags`。リクエスト数に計上されない読み取り)から1時間ごとに取得します。`claude` で始まる名前とClaude Codeのエイリアス(`opus`、`sonnet` など)は、一覧や設定が何と言おうと決して逸らされません。

### `/model` の一覧に載せる

毎回名前を打つ代わりに、`/model` の一覧へ載せるには次のようにします。

```bash
claude-spillway models                         # Ollama Cloudが現在提供しているモデル
claude-spillway models --sync-picker           # 設定のフィルタに従って /model へ登録
claude-spillway models --sync-picker --pick    # 登録するものを対話的に選ぶ
```

20件が一括で並ぶと見づらく、ほとんどは開くことの無いモデルでしょう。`--pick` を
付けると行番号で切り替えるチェックリストが出ます(`a` = 全選択、`n` = 全解除、
Enter = 確定、`q` = 中止)。一覧の初期状態は設定ファイルに現在登録されている
ものに合わされるため、繰り返し実行しても前回の選択が維持されます。このツールは
状態ファイルを持たない設計であり、settings.json 自身が記憶領域です。対話端末が
無い環境(スクリプト内など)には `--include` / `--exclude` を使います。fnmatch
パターンを受け取り、繰り返しまたはカンマ区切りで指定でき、設定ファイルの
フィルタを上書きします。

`--sync-picker` は `~/.claude/settings.json` の `modelPicker` キーを書き換えます(パス・フィルタ・ラベルはいずれも設定ファイルの `direct_models.picker` から取ります)。同ファイルの他のキーには触れず、書き換え前の内容は同じ場所に退避します。Claude Codeを再起動すれば一覧に出ます。

選択したあとの挙動はこのプロキシではなくClaude Code自身の機能です。Claude Codeは選択内容を同じファイルの `model` キーへ保存し、次回起動時に復元します。

各行には `behavesAs`(既定 `claude-sonnet-5`)が付きます。これは実質必須です。Claude Codeは、動作中のリリースがカタログを持たないモデルの行をそもそも表示しません。また無しで使うと起動のたびに警告が出て、コンテキスト窓は200kと仮定されます。それより長い窓を持つモデルは `picker.extended_context` に列挙すると、行が `…:cloud[1m]` として書き出されます。この印はOllamaへ送出する直前にプロキシが取り除きます。

### 2つの注意点

- **トークン数の見積もり** — Claude Codeは選択中のモデル名でAnthropicにトークン数を問い合わせますが、Anthropicは知らない名前に404を返すため、コンテキスト残量の表示が盲目になります。直結対象のモデルでは、モデル名を `count_tokens_stand_in` に差し替えて中継し、別トークナイザによる概算を返します(何も得られないよりはまし)。Ollamaへは投げません。互換シムがこのエンドポイントで不安定なためです
- **quotaによるルーティングには影響しない** — 直結リクエストはバックエンドのモードを動かさず、逆フェイルオーバーの判定にも数えられず、`ollama_min_remaining_pct` にも阻まれません。そのモデルを名指ししたのはユーザーであり、プロキシが判断を上書きすべきではないからです。また、名指ししたモデルが混雑していても、他のすべてのトラフィックの行き先を変えてはなりません。件数は `direct_models` として別枠で報告されます

`direct_models.enabled: false` にすると、これらをすべて無効化して純粋にquotaのみでルーティングします。

## インストール

Python 3.11以降と[uv](https://docs.astral.sh/uv/)が必要です。

```bash
uv tool install claude-spillway
```

インストールせずに実行することもできます:

```bash
uvx --from claude-spillway claude-spillway serve
```

開発する場合はリポジトリをクローンしてください:

```bash
git clone https://github.com/akivajp/claude-spillway.git
cd claude-spillway
uv sync
```

## クイックスタート

1. `serve` が既定で読む場所に設定ファイルの例を配置し、Ollama CloudのAPIキーを設定します
   (<https://ollama.com/settings/keys> から発行できます):

   ```bash
   mkdir -p ~/.config/claude-spillway
   curl -o ~/.config/claude-spillway/config.yaml \
     https://raw.githubusercontent.com/akivajp/claude-spillway/main/config.example.yaml
   export OLLAMA_API_KEY=your-ollama-cloud-api-key
   ```

2. プロキシを起動します:

   ```bash
   claude-spillway serve
   ```

3. Claude Codeをこのプロキシに向けて、いつも通り起動します:

   ```bash
   export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
   claude
   ```

4. (任意) 別のターミナルでquota状況をリアルタイム監視できます:

   ```bash
   claude-spillway monitor
   ```

   claude-spillwayはAnthropicの認証情報を自前で保持せず、Claude Codeが送って
   きたものを借りる設計です。そのため、少なくとも1回リクエストが通るまで
   `monitor`は「待機中」と表示し続けます。それ以降は自発的にポーリングを行い、
   使用量エンドポイントの読み取りはquotaを消費しないため、操作していない間も
   表示は最新に保たれます。

5. (任意) 同じ内容は <http://127.0.0.1:8787/_spillway/> でブラウザからも
   見られます。`serve`の起動時と`monitor`の画面にURLが表示されるため、
   覚えておく必要はありません。

   ページはプロキシ自身が配信するため、別のプロセスを動かす必要はなく、
   ネットワークから何も読み込みません。両バックエンドの残量・リセットまでの
   カウントダウン・切替閾値を並べて表示し、自動で更新されます。プロキシが
   応答しなくなると即座に赤くなりますが、これは早く気づく価値のある状態です。
   `ANTHROPIC_BASE_URL`をここに向けている間は、Claude CodeからAnthropicへも
   到達できなくなるためです。

実際の資格情報を使わずに一連の流れを試したい場合は、同梱のダミーサーバーが使えます。[`scripts/manual_smoketest/`](scripts/manual_smoketest/)を参照してください。

毎回手で起動する代わりに、systemdユーザーサービスとして常駐させることもできます。スクリプト1つで完結します。

```bash
./scripts/install-service.sh
```

何が設定されるか、更新・削除の手順は [docs/service.ja.md](docs/service.ja.md) を参照してください。

Windows + WSL2環境で使う場合は、[docs/wsl-windows.ja.md](docs/wsl-windows.ja.md) にWindows側・WSL側両方のClaude Code拡張への設定方法をまとめています。

## 設定

全項目は[`config.example.yaml`](config.example.yaml)を参照してください。

`-c` を省略した場合、次の順で設定ファイルを探索します:

1. 環境変数 `CLAUDE_SPILLWAY_CONFIG` が指すパス
2. `~/.config/claude-spillway/config.yaml`(`$XDG_CONFIG_HOME` を尊重。Windowsでは `%APPDATA%\claude-spillway\config.yaml`)

どちらにも無い場合は組み込みのデフォルト値で起動します。主な項目:

| 項目 | デフォルト | 説明 |
|---|---|---|
| `listen.host` / `listen.port` | `127.0.0.1` / `8787` | claude-spillwayの待受アドレス |
| `anthropic.base_url` | `https://api.anthropic.com` | Anthropic APIのエンドポイント |
| `ollama.base_url` | `https://ollama.com` | Ollama Cloudのエンドポイント |
| `ollama.api_key` | — | Ollama CloudのAPIキー(`${ENV_VAR}`形式で環境変数展開可) |
| `ollama.session_file` | `<設定ディレクトリ>/ollama-session.json` | `ollama-login` がollama.comのセッションを保存する場所(取得のたびに読み直す) |
| `ollama.session_cookie` | — | `__Secure-session` Cookieの値を直接指定する場合に使う。`session_file` より優先 |
| `ollama.usage_page_interval_seconds` | `120.0` | ollama.comの設定ページを読む間隔(秒) |
| `quota.fallback_threshold_pct` | `10.0` | この残量%を下回るとフェイルオーバーする |
| `quota.recovery_threshold_pct` | `20.0` | この残量%まで回復すると切り戻す |
| `quota.probe_interval_seconds` | `60.0` | バックグラウンドプローブがquotaを再取得する間隔 |
| `quota.use_usage_endpoint` | `true` | OAuth使用量エンドポイントからquotaを読む(quota消費なし) |
| `quota.persist_readings` | `true` | 各アカウントの直近の観測値をディスクに残し、起動時に復元する |
| `routing.policy` | `anthropic_first` | `anthropic_first` / `weekly_balance` / `burn_rate_balance` / `most_headroom` |
| `routing.anthropic_only_models` | `[]` | フェイルオーバーでOllamaへ送らないモデル名のパターン(例: `claude-fable-*`) |
| `routing.anthropic_priority_weight` | `1.1` | burn_rate_balance: Anthropic側の優先度 |
| `routing.ollama_min_remaining_pct` | `5.0` | Ollama側がこの残量%を下回ったらフェイルオーバーしない |
| `routing.ollama_failure_threshold` | `5` | この回数連続で失敗したらAnthropicへ戻す |
| `model_mapping.rules` / `model_mapping.default` | — | Anthropicのモデル名 -> Ollama側のモデル名 |
| `direct_models.enabled` | `true` | Ollamaにしか無いモデル名なら、名前を根拠にそちらへ直結する |
| `direct_models.discover` | `true` | その名前をOllama自身の一覧から取得する |
| `direct_models.extra` | `[]` | 取得した一覧に加えて直結対象として扱う名前 |
| `direct_models.count_tokens_stand_in` | `claude-sonnet-5` | 直結対象のトークン数見積もり時に代役として送るモデル |
| `direct_models.picker.settings_path` | `~/.claude/settings.json` | `models --sync-picker` が更新する設定ファイル |
| `direct_models.picker.behaves_as` | `claude-sonnet-5` | これらの行に対してClaude Codeが流用する、既知モデルのクライアント側の扱い |
| `direct_models.picker.extended_context` | `[]` | 1Mトークンのコンテキストを主張させるパターン |
| `accounts.profiles` | `[]` | 起動ラッパーが選択肢とするClaudeアカウント(`name` / `config_dir` / `projects` / `frozen`)。`claude-spillway account add` で追加、`account freeze` / `unfreeze` で凍結・解除できる |
| `accounts.selection` | `most_remaining` | `most_remaining`(余裕が最も大きいアカウント) / `first`(常に先頭) |
| `accounts.prefer_margin_pct` | `10.0` | 最良との差がこのポイント以内なら、先に書いたアカウントを選ぶ |
| `accounts.sticky_minutes` | `300.0` | 選んだアカウントを、同じディレクトリで使い続ける時間(分) |
| `accounts.consider_fable` | `true` | アカウントの余裕にFableだけの週次枠を含める |

`claude-spillway serve`のCLIオプション(`--host`, `--port`, `--fallback-threshold-pct`, `--recovery-threshold-pct`, `--log-level`)は設定ファイルより優先されます。詳細は`claude-spillway --help` / `claude-spillway serve --help` / `claude-spillway models --help` / `claude-spillway monitor --help` / `claude-spillway account --help`を実行してください。

### 表示言語

CLIのヘルプや`monitor`のTUIは、デフォルトでは英語で表示され、環境のロケール(`LC_ALL`, `LC_MESSAGES`, `LANG`, `LANGUAGE`のいずれかが`ja`始まり)が日本語の場合のみ日本語で表示されます。`CLAUDE_SPILLWAY_LANG`で明示的に上書きできます:

```bash
CLAUDE_SPILLWAY_LANG=en claude-spillway monitor  # 英語に固定
CLAUDE_SPILLWAY_LANG=ja claude-spillway monitor  # 日本語に固定
```

なお、`logging`経由のログメッセージは、grepや検索のしやすさを優先して常に英語で出力されます。

## 開発

```bash
uv run pytest       # ユニットテスト・結合テスト(ネットワーク接続不要)
uv run ruff check .  # lint
```

```bash
claude-spillway demo                                         # 作りもののデータでダッシュボードを配信(http://127.0.0.1:8788/_spillway/)
claude-spillway monitor --port 8788                          # 同じデータをTUIで見る
uv run --extra login python scripts/dashboard_screenshot.py  # READMEの画像を撮り直す(デモのデータから)
```

テストはモード切替・ヒステリシスのロジックも含めてリクエスト/レスポンスの全経路を`httpx.MockTransport`で検証しているため、オフラインで実行でき、実際のAnthropic/Ollamaのquotaも一切消費しません。

## ステータス

まだ初期段階のプロジェクトです。個人利用のために作り、他の人にも役立つかもしれないと考えて公開しています。AnthropicおよびOllamaとは無関係の非公式プロジェクトです。

## 支援

claude-spillwayがレート制限による中断を防ぐのに役立ったら、
[コーヒーをおごって](https://buymeacoffee.com/akivajp)いただけると嬉しいです。

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=flat-square&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/akivajp)

## ライセンス

[MIT](LICENSE)
