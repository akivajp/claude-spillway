# claude-spillway

[![PyPI](https://img.shields.io/pypi/v/claude-spillway)](https://pypi.org/project/claude-spillway/)
[![Python](https://img.shields.io/pypi/pyversions/claude-spillway)](https://pypi.org/project/claude-spillway/)

[English README is here](README.md)

[Claude Code](https://claude.com/claude-code) の利用枠(quota)が残り少なくなったら、自動で[Ollama Cloud](https://ollama.com)に切り替えるプロキシです。

`claude-spillway` は、Claude CodeとAnthropic APIの間で動きます。普段はリクエストをそのままAnthropicへ送り、レスポンスに付いてくるレート制限ヘッダーから残量を読み取ります。残量が少なくなると、`POST /v1/messages` の送り先をOllama Cloudに切り替え、回復したらAnthropicに戻します。見る残量は、Claude Pro/Max/Teamのサブスクリプションなら5時間窓と週次窓の使用率、APIキー課金ならリクエスト数とトークン数です。

ClaudeのサブスクリプションとOllama Cloudの両方を契約している人向けです。作業の途中でAnthropicのレート制限に達しても、Ollamaの枠で作業を続けられるようにするために作りました。

![claude-spillwayのダッシュボード。Claudeアカウントごとの5時間窓・週次窓・Fable週次枠の残量と、Ollama Cloudの残量を並べて表示](docs/images/dashboard-ja.png)

AnthropicとOllama Cloudの状況を、ブラウザで一覧できます。窓ごとの残量、リセットまでの時間、送り先を切り替える閾値の目盛りを表示します。複数のClaudeアカウントで使っている場合は、アカウントごとにカードが並び、どのアカウントがOllamaに切り替わっているかも分かります。ページはプロキシが `http://127.0.0.1:8787/_spillway/` で配信するので、別のプロセスは不要です。表示言語(日本語・英語)はページ上で切り替えられます。

ターミナルでは、`claude-spillway monitor` で同じ内容を見られます。

![claude-spillway monitorのTUI。アカウントごとの残量の表と、Ollama Cloudの表を表示](docs/images/monitor-ja.png)

上の2枚は、架空のデータを使ったデモ(`claude-spillway demo`)の画面です。このコマンドを使えば、アカウントが無くても画面を試せます。

## 仕組み

```
Claude Code --ANTHROPIC_BASE_URL--> claude-spillway --> Anthropic API
                                          |
                                          '--(残量が少ない)-> Ollama Cloud
                                                             (Anthropic互換の
                                                              /v1/messages)
```

- Anthropicのレスポンスには、レート制限ヘッダー(サブスクリプションなら`anthropic-ratelimit-unified-5h-utilization`/`anthropic-ratelimit-unified-7d-utilization`、APIキー課金なら`anthropic-ratelimit-{requests,tokens}-{limit,remaining}`)が付いています。claude-spillwayはこれを読み取るので、残量を知るために追加のAPI呼び出しをする必要がありません。
- 5時間窓と週次窓(APIキー課金ならリクエスト数とトークン数)のうち、少ないほうの残量が`fallback_threshold_pct`(デフォルト10%)を下回ると、それ以降の`POST /v1/messages`をOllama Cloudへ送ります。モデル名は`model_mapping`の設定に従って書き換えます。
- Anthropicの認証情報を設定する必要はありません。Claude Codeが送ってくる`Authorization`/`x-api-key`ヘッダーを、そのままAnthropicへ渡します。Ollama Cloudについては、設定ファイルにAPIキーが必要です(Ollamaの互換エンドポイントは`x-api-key`を受け付けないため、プロキシが`Authorization: Bearer`で付けます。[ollama/ollama#16922](https://github.com/ollama/ollama/issues/16922))。
- このAPIキーはプロキシが付けるため、ブラウザが別のWebページのために送ったリクエスト(`Origin`ヘッダーが異なるもの)は403で断ります。知らないドメイン名で届いた、ダッシュボードへのアクセスやブラウザからのリクエストも同じく断ります。Webサイトが自分のドメイン名の向き先をあなたの機械に変えられるためです(DNSリバインディング)。独自のドメイン名を持つリバースプロキシ経由でダッシュボードを開く場合や、その名前を`monitor --host`に指定する場合は、その名前を`listen.allowed_hosts`に書いてください。IPアドレス、ドットの無い名前、ローカルな名前(`*.local`・`*.lan`・`*.internal`など)、`*.ts.net`は書かなくても使えます。Claude Codeはどの名前でも接続できます。
- 残量は、定期的にOAuthの使用量エンドポイント(Claude Codeの`/usage`が使っているもの)からも読み取ります。**quotaは消費しません**。各窓のリセット時刻も分かります。残量が`recovery_threshold_pct`(デフォルト20%)を上回ると、送り先をAnthropicに戻します。切り替えと復帰を短い間隔で繰り返さないように、復帰の閾値は切り替えの閾値より高くしてあります。
- 使用量エンドポイントは公開APIではなく、OAuthでしか使えません。使えないときは、中継したレスポンスのヘッダーから残量を読みます。Ollamaに切り替わっていてAnthropicのレスポンスが無い間だけは、小さな`/v1/messages`リクエストを送って確認します(quotaをわずかに消費します)。

### 複数のClaudeアカウントで使う場合

1つのclaude-spillwayを、複数のClaudeアカウントで共用できます(例: あるウィンドウは個人のサブスクリプション、別のウィンドウはTeamのアカウント)。残量の確認と切り替えの判定は、アカウントごとに行います。片方のquotaが尽きても、もう片方は引き続きAnthropicを使います。Ollama Cloudの状態は全アカウントで共通です。

- アカウントは、Claude Codeがリクエスト本文に載せるアカウント識別子(`metadata.user_id` 内の `account_uuid`)と、レスポンスの `anthropic-organization-id`(組織)で見分けます。数時間ごとに更新されるOAuthトークンが変わっても、同じアカウントとして扱います。環境変数で共有したトークンのように識別子が付かない場合は、組織が同じなら同じアカウントとみなします(その組織で識別子の違うアカウントを2つ以上使っているときは、どれのものか分からないので別に数えます)。どちらも無い場合は、認証情報ごとに別のアカウントとして扱います。
- ダッシュボードとTUIは、アカウントが2つ以上あるときだけ、Anthropicのカード(表)をアカウントごとに並べます。`/_spillway/status` の `accounts` に全アカウントの内訳が入り、最上位の `mode` / `anthropic` は、最後に使ったアカウントの値です。
- Fableだけの週次枠(Claude Codeが「Fable limit」と表示するもの)も、アカウントごとに表示します。Anthropicはこの枠を、Fableへのリクエストの応答にだけ `anthropic-ratelimit-unified-7d_oi-*` ヘッダーで返すため、値はFableを使ったときにしか更新されません(値を取得した時刻も表示します)。この枠が尽きても他のモデルは使えるので、フェイルオーバーの判定には使いません。
- 各アカウントで最後に読み取った値(使用率・リセット時刻)は `~/.local/share/claude-spillway/accounts-state.json` に保存し、起動時に復元します。そのため、再起動の直後から全アカウントの残量が表示されます。リセット時刻を過ぎた窓は、回復済み(残量100%)として扱います。保存するのは、アカウントの識別子とこれらの値だけです。`quota.persist_readings: false` で無効にできます。
- 認証情報はメモリ上に置くだけで、ファイルには保存しません。しばらく使っていないアカウントは、トークンが失効すると残量の更新が止まり、次に使ったときに再開します。

#### 新しいセッションを始めるアカウントを選ぶ

新しいセッションをどのアカウントで始めるかは、起動用のコマンド `claude-spillway-launch`(以下、ラッパー)が選びます。ラッパーは `CLAUDE_CONFIG_DIR` を設定してClaude Codeを起動するだけで、認証情報には触れません。プロキシも認証情報を差し替えないので、セッションの途中でアカウントが変わることはありません。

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

3. ラッパーを通してClaude Codeを起動します。
   - ターミナル: `alias claude='claude-spillway-launch claude'`
   - VS Code拡張機能: ユーザー設定の `claudeCode.claudeProcessWrapper` に `claude-spillway-launch` のフルパスを指定(ワークスペース設定には書けない項目です)

アカウントは次の順で決まります。

| 順 | 決め方 | 用途 |
|---|---|---|
| 1 | 環境変数 `CLAUDE_SPILLWAY_ACCOUNT=<名前>` | そのセッションだけ指定する |
| 2 | `claude-spillway account pin <名前> [--path DIR] [--once]` | ディレクトリ(配下を含む)を固定する。`--once` は次の1セッションだけ |
| 3 | 設定の `projects` | プロジェクトをアカウントに紐づける |
| 4 | 残量に最も余裕のあるアカウント | 上のどれにも該当しない場合 |

- `CLAUDE_CONFIG_DIR` が既に設定されていれば、ラッパーは上書きしません。
- 選んだプロファイルがサインイン済みの場合、ラッパーは環境変数 `CLAUDE_CODE_OAUTH_TOKEN`・`ANTHROPIC_AUTH_TOKEN`・`ANTHROPIC_API_KEY` を外して起動します。これらはプロファイルのサインインより優先されるため、残したままだと、どのプロファイルを選んでも同じアカウントで動いてしまいます。
- 4の「余裕」は、アカウントごとに5時間窓・週次窓・Fableだけの週次枠の残量を比べ、最も少ないものを取った値です(どれか1つの窓が尽きると使えなくなるため)。値がまだ分からない窓は計算から外します。Fableを使わない場合は `consider_fable: false` でFableの枠を外せます。
- 4では、最も余裕のあるアカウントとの差が `prefer_margin_pct`(既定10ポイント)以内なら、設定ファイルで先に書いたプロファイルを選びます。まだ一度も使っていないアカウントは、残量100%として扱います。
- 残量で選んだアカウントは、そのディレクトリでは `sticky_minutes`(既定300分)のあいだ使い続けます。エディタの拡張機能は1つのウィンドウで複数のプロセスを起動するので、それらを同じアカウントにそろえるためです。そのアカウントの残量が少なくなれば、期限前でも選び直します。
- `claude-spillway account list` で、各アカウントの残量と、現在のディレクトリで選ばれるアカウントを確認できます。判断の履歴は `~/.local/share/claude-spillway/launch.log` に残ります。

#### しばらく使わないアカウントを凍結する

```sh
claude-spillway account freeze team     # 凍結する
claude-spillway account unfreeze team   # 元に戻す
```

- 凍結すると、設定のそのプロファイルに `frozen: true` が1行足されます(解除で消えます)。プロファイル・サインイン・固定はそのまま残ります。
- 凍結中のアカウントは、起動ラッパーが選びません。そのアカウントへの固定や `projects` は無視して、次の規則で選びます。`CLAUDE_SPILLWAY_ACCOUNT` で指定した場合はエラーになります。
- プロキシは凍結中のアカウントのquotaを確認せず、ステータスやダッシュボードにも載せません。稼働中のプロキシは設定ファイルの変更を検知して反映するので、再起動は不要です。
- 既に開いているセッションはそのまま動きます。凍結しても、そのアカウントの通信は止めません。
- 凍結していないアカウントが1つだけのとき、そのアカウントは凍結できません。

### Ollamaに切り替えるのは`/v1/messages`だけ

切り替えの対象は、推論のリクエスト(`POST /v1/messages`)だけです。`/v1/messages/count_tokens`やモデル一覧などは常にAnthropicへ送り、Ollamaには送りません。Ollamaの互換エンドポイントには、対応していないエンドポイントへのリクエストを受けると応答しなくなり、サーバーが再起動する問題があるためです([ollama/ollama#13949](https://github.com/ollama/ollama/issues/13949))。

### Ollama Cloudの残量を表示する

Ollama Cloudには、残量を調べる公式のAPIがありません([ollama/ollama#15663](https://github.com/ollama/ollama/issues/15663), [#16448](https://github.com/ollama/ollama/issues/16448))。推論のレスポンスにもレート制限ヘッダーは付きません。非公開の `GET /api/usage` は、2026年10月まではセッション窓と週次窓の使用率を返していましたが、今はリクエスト数しか返しません。残量(%)と正確なリセット時刻が分かるのは、ログインが必要な設定ページ(<https://ollama.com/settings> のUsageタブ)だけです。

このページを読むために、`ollama-login` で一度ログインします。インストール済みのChromeをPlaywrightで操作するので、`login` のオプションを付けてインストールしてください:

```bash
uv tool install 'claude-spillway[login]'   # または: pip install 'claude-spillway[login]'
claude-spillway ollama-login
```

ブラウザが開くので、そこでログインします(ログイン操作そのものは自動化しません)。ログインが済むと、セッションCookieが**有効期限付きで** `~/.config/claude-spillway/ollama-session.json`(権限0600)に保存されます。ブラウザのプロファイルも保存するので、ログインが有効な間は、次に `ollama-login` を実行してもブラウザの画面を出さずにCookieを更新します。プロキシはこのファイルを自動で読み直すので、再起動は不要です。

- セッションの有効期限(ログインから約90日)はダッシュボードとTUIに表示されます。残り14日未満で黄色、失効すると赤になるので、その時点で `ollama-login` を再実行してください。
- ログインには画面が必要です。SSH経由の場合は `DISPLAY`(と `XAUTHORITY`)をデスクトップのセッションに向けるか、画面のあるマシンで実行してファイルをコピーしてください。
- `--headed` で常にブラウザを表示します。Chromeが無い環境では `--channel chromium` でPlaywright同梱のブラウザを使えます(`playwright install chromium` が必要)。
- ファイルの代わりに、`ollama.session_cookie` にCookieの値を直接書くこともできます。ファイルより優先されますが、有効期限は不明になります。

設定ページは `ollama.usage_page_interval_seconds`(デフォルト120秒)ごとに読みます。APIではないので、ページの構成が変わって読めなくなったときは、エラーにせず「データなし」と表示します。

Cookieを設定していない場合、Ollamaの残量は不明になり、余裕があるものとして送り先を決めます(`ollama_min_remaining_pct` による制限は働きません)。

### Ollamaへ送らないモデル

Ollamaに代わりになるモデルが無いものは、`routing.anthropic_only_models` に名前のパターンを書くと、切り替えの対象から外せます。該当するリクエストは、ほかのリクエストがOllamaに切り替わっている間もAnthropicへ送ります。quotaが尽きていれば、Anthropicのレート制限エラーがそのまま返ります。

```yaml
routing:
  anthropic_only_models:
    - "claude-fable-*"
```

### Ollama Cloudが使えない場合

次のどれかに該当する間は、Ollama Cloudに切り替えず、Anthropicのquotaを最後まで使います。ダッシュボードとTUIでは、Ollamaのカードと閾値・ポリシーの代わりに、「フォールバック停止中」とその理由を表示します。

| 理由 | 判定 | 解除 |
|---|---|---|
| `not_configured` | `ollama.api_key` が空 | 設定して再起動 |
| `no_allocation` | 設定ページに使用率メーターが無く、従量課金の残高も$0(サブスクリプション停止後の状態) | メーターが再び読めた時点で自動 |
| `payment_required` | フェイルオーバーしたリクエストにOllamaがHTTP 402を返した | 1時間後に再試行 |

Ollamaが402を返したリクエストは、Claude Codeにエラーを返さず、Anthropicへ送り直します。状態は `/_spillway/status` の `ollama.available` / `ollama.unavailable_reason` でも確認できます。モデル名を指定してOllamaを使う場合(`direct_models`)は、この判定の対象外です。

### Ollamaのリセット時刻の予測

設定ページからは、正確なリセット時刻が分かります。リセット時刻の無い形式(以前の `/api/usage`)で読み取ったときだけ、使用率の動きから予測して表示します。使用率が上がったのを検出した時刻を窓の始まりとみなし、そこに窓の長さ(セッション窓は5時間、週次窓は7日)を足した時刻です。実際のリセットはこれより早いことがあるので、`~` を付けて区別します。

予測は表示だけに使い、送り先の判断には使いません。

ステータスのエンドポイントとTUIには、このプロキシを通った分のリクエスト数、失敗数、最後のステータスコードも表示します。

### 送り先の選び方

どちらの残量にも余裕があるときに、どちらへ送るかを `routing.policy` で選べます。

- `anthropic_first`(デフォルト) — 残量が閾値を下回るまでAnthropicを使う
- `weekly_balance` — 短い窓の残量がどちらも `balance_session_floor_pct` 以上ある間は、**週次窓**の残量が多いほうを使う。頻繁に切り替わらないように、差が `balance_margin_pct` 以上のときだけ切り替える
- `burn_rate_balance` — リセットまでに使い切ってしまいそうなほうを避ける。窓ごとに「残量 ÷ (リセットまでの時間 ÷ 窓の長さ)」を計算し、それぞれの最も小さい値を比べて、大きいほうを使う。リセット時刻が分からない窓は、始まったばかりとして計算する。`anthropic_priority_weight`(デフォルト1.1)の分だけAnthropicを優先するので、Anthropicの値が約9%以上低くなるまではAnthropicを使う。Anthropicに戻すのは、差が `balance_margin_pct` 以上になったとき。`weekly_balance` と同じく、短い窓に余裕がある間だけ働く
- `most_headroom` — 最も残りの少ない窓どうしを比べて、残量の多いほうを使う(Anthropicは5時間窓と週次窓、Ollamaはセッション窓と週次窓。読み取れた窓だけで比べる)。`anthropic_priority_weight` と `balance_margin_pct` は、ほかのポリシーと同じように働く。Fableだけの週次枠は含めない

どのポリシーでも、次の規則が先に働きます(上にあるものほど優先)。

1. Ollamaで `ollama_failure_threshold` 回続けて失敗したら(モデルが混雑しているときなど)、Anthropicに戻し、`reverse_failover_cooldown_seconds` の間はOllamaを使わない。Anthropicの5時間窓に `reverse_failover_min_5h_pct` 以上の残量があるときに限る
2. Ollamaの残量が `ollama_min_remaining_pct` を下回っているときは、Ollamaに切り替えない(Anthropicの残量のほうがさらに少ないときを除く)
3. Anthropicの残量が `quota.fallback_threshold_pct` を下回ったら、Ollamaに切り替える

## Ollamaのモデルを指定して使う

Claude CodeでOllama Cloudのモデルを指定すると(例: `/model glm-5.3-flash:cloud`)、Anthropicの残量に関係なく、プロキシがOllamaへ送ります。

Claude Codeは、指定されたモデル名が使えるかを、1トークンの `POST /v1/messages` を実際に送って確かめます。このリクエストもプロキシを通るので、Ollamaの応答を返せば、Claude Codeでそのモデルを使えます(Anthropicへ送ると404になり、`Model '...' not found` と表示されます)。

Ollamaのモデルの一覧は、`GET /api/tags` から1時間ごとに取得します(quotaは消費しません)。`claude` で始まる名前と、Claude Codeのエイリアス(`opus`、`sonnet` など)は、一覧や設定にかかわらず、この機能ではOllamaへ送りません。

### `/model` の一覧に載せる

次のコマンドで、`/model` の一覧から選べるようになります。

```bash
claude-spillway models                         # Ollama Cloudが現在提供しているモデル
claude-spillway models --sync-picker           # 設定のフィルタに従って /model へ登録
claude-spillway models --sync-picker --pick    # 登録するものを対話的に選ぶ
```

`--pick` を付けると、載せるモデルを行番号で選べます(`a` = 全選択、`n` = 全解除、Enter = 確定、`q` = 中止)。今 `/model` に載せているものが、最初から選ばれた状態で表示されます。スクリプトなど端末の無い環境では、`--include` / `--exclude` でパターン(`*` などのワイルドカード)を指定してください。複数回の指定とカンマ区切りに対応し、設定ファイルのフィルタより優先されます。

`--sync-picker` は `~/.claude/settings.json` の `modelPicker` キーを書き換えます(パス・フィルタ・ラベルは、設定ファイルの `direct_models.picker` で変えられます)。ほかのキーは変更せず、書き換える前の内容を同じ場所に残します。Claude Codeを再起動すると一覧に出ます。

選んだモデルは、Claude Codeが同じファイルの `model` キーに保存し、次に起動したときにも使います。

各行には `behavesAs`(既定 `claude-sonnet-5`)を付けます。これが無いと、Claude Codeは自分の知らないモデルを一覧に表示しません。コンテキスト長は200kとして扱われるので、それより長いモデルは `picker.extended_context` に書いてください。モデル名が `…:cloud[1m]` として登録されます(`[1m]` は、プロキシがOllamaへ送る前に取り除きます)。

### 注意点

- **トークン数は概算です。** Ollamaのモデル名でAnthropicにトークン数を問い合わせると404になるため、`count_tokens_stand_in` のモデル名に置き換えて問い合わせます。トークナイザが違うので、コンテキストの残量の表示は目安です
- **残量による切り替えとは別に扱います。** モデルを指定したリクエストは、Ollamaの残量が `ollama_min_remaining_pct` を下回っていても送ります。失敗しても、ほかのリクエストの送り先には影響しません。件数は `direct_models` として別に表示します

`direct_models.enabled: false` にすると、この機能を無効にして、残量だけで送り先を決めます。

## インストール

Python 3.11以降と[uv](https://docs.astral.sh/uv/)が必要です。

```bash
uv tool install claude-spillway
```

インストールせずに試すこともできます:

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

4. (任意) 別のターミナルで残量を確認できます:

   ```bash
   claude-spillway monitor
   ```

   Claude Codeから最初のリクエストが届くまでは「待機中」と表示します
   (残量の確認に、Claude Codeが送ってきた認証情報を使うためです)。
   その後は、操作していない間も自動で更新します。

5. (任意) <http://127.0.0.1:8787/_spillway/> を開くと、同じ内容をブラウザで
   見られます。URLは`serve`の起動時と`monitor`の画面にも表示します。

   プロキシが止まると、ページの表示が赤くなります。`ANTHROPIC_BASE_URL`を
   設定している間は、プロキシが止まるとClaude Codeも使えなくなるので、
   赤くなっていないかを確認してください。

実際のアカウントを使わずに動作を試すには、同梱のダミーサーバーを使ってください([`scripts/manual_smoketest/`](scripts/manual_smoketest/))。

systemdのユーザーサービスとして常駐させるには、リポジトリをクローンして、次のスクリプトを実行します。

```bash
git clone https://github.com/akivajp/claude-spillway.git
cd claude-spillway
./scripts/install-service.sh
```

何が設定されるか、更新・削除の手順は [docs/service.ja.md](docs/service.ja.md) を参照してください。

Windows + WSL2環境で使う場合は、[docs/wsl-windows.ja.md](docs/wsl-windows.ja.md) に、Windows側とWSL側それぞれのClaude Code拡張機能の設定方法をまとめています。

## 設定

全項目は[`config.example.yaml`](config.example.yaml)を参照してください。

`-c` を省略すると、次の順に設定ファイルを探します:

1. 環境変数 `CLAUDE_SPILLWAY_CONFIG` が指すパス
2. `~/.config/claude-spillway/config.yaml`(`$XDG_CONFIG_HOME` があればその下。Windowsでは `%APPDATA%\claude-spillway\config.yaml`)

どちらにも無ければ、デフォルト値で起動します。主な項目:

| 項目 | デフォルト | 説明 |
|---|---|---|
| `listen.host` / `listen.port` | `127.0.0.1` / `8787` | 待ち受けるアドレスとポート |
| `listen.allowed_hosts` | `[]` | ダッシュボードと`monitor --host`で使えるドメイン名(リバースプロキシの名前など) |
| `listen.allowed_networks` | `[]` | 接続を受け入れる相手。`loopback`・`tailscale`・CIDRで指定する。空ならすべて受け入れる([ほかの機器から使う](#ほかの機器から使う)) |
| `anthropic.base_url` | `https://api.anthropic.com` | Anthropic APIのエンドポイント |
| `ollama.base_url` | `https://ollama.com` | Ollama Cloudのエンドポイント |
| `ollama.api_key` | — | Ollama CloudのAPIキー(`${ENV_VAR}` の形で環境変数を参照できる) |
| `ollama.session_file` | `<設定ディレクトリ>/ollama-session.json` | `ollama-login` がollama.comのセッションを保存する場所(取得のたびに読み直す) |
| `ollama.session_cookie` | — | `__Secure-session` Cookieの値を直接指定する場合に使う。`session_file` より優先 |
| `ollama.usage_page_interval_seconds` | `120.0` | ollama.comの設定ページを読む間隔(秒) |
| `quota.fallback_threshold_pct` | `10.0` | 残量がこの%を下回るとOllamaに切り替える |
| `quota.recovery_threshold_pct` | `20.0` | 残量がこの%まで回復するとAnthropicに戻す |
| `quota.probe_interval_seconds` | `60.0` | 残量を読み直す間隔(秒) |
| `quota.use_usage_endpoint` | `true` | OAuthの使用量エンドポイントから残量を読む(quotaは消費しない) |
| `quota.persist_readings` | `true` | 各アカウントで最後に読み取った値を保存し、起動時に復元する |
| `routing.policy` | `anthropic_first` | `anthropic_first` / `weekly_balance` / `burn_rate_balance` / `most_headroom` |
| `routing.anthropic_only_models` | `[]` | Ollamaに切り替えないモデル名のパターン(例: `claude-fable-*`) |
| `routing.anthropic_priority_weight` | `1.1` | `burn_rate_balance` と `most_headroom` で、Anthropicを優先する度合い |
| `routing.ollama_min_remaining_pct` | `5.0` | Ollamaの残量がこの%を下回ったら、Ollamaに切り替えない |
| `routing.ollama_failure_threshold` | `5` | Ollamaでこの回数続けて失敗したら、Anthropicに戻す |
| `model_mapping.rules` / `model_mapping.default` | — | Anthropicのモデル名 -> Ollama側のモデル名 |
| `direct_models.enabled` | `true` | Ollamaのモデル名を指定したリクエストを、Ollamaへ送る |
| `direct_models.discover` | `true` | 対象のモデル名をOllamaの一覧から取得する |
| `direct_models.extra` | `[]` | 一覧のほかに対象にするモデル名 |
| `direct_models.count_tokens_stand_in` | `claude-sonnet-5` | トークン数を見積もるときに、代わりに使うモデル名 |
| `direct_models.picker.settings_path` | `~/.claude/settings.json` | `models --sync-picker` が更新する設定ファイル |
| `direct_models.picker.behaves_as` | `claude-sonnet-5` | Claude Codeに、どのモデルと同じ扱いをさせるか |
| `direct_models.picker.extended_context` | `[]` | コンテキスト長を1Mトークンとして登録するモデル名のパターン |
| `accounts.profiles` | `[]` | 起動ラッパーが選択肢とするClaudeアカウント(`name` / `config_dir` / `projects` / `frozen`)。`claude-spillway account add` で追加、`account freeze` / `unfreeze` で凍結・解除できる |
| `accounts.selection` | `most_remaining` | `most_remaining`(余裕が最も大きいアカウント) / `first`(常に先頭) |
| `accounts.prefer_margin_pct` | `10.0` | 最も余裕のあるアカウントとの差がこのポイント以内なら、先に書いたアカウントを選ぶ |
| `accounts.sticky_minutes` | `300.0` | 選んだアカウントを、同じディレクトリで使い続ける時間(分) |
| `accounts.consider_fable` | `true` | アカウントの余裕にFableだけの週次枠を含める |

`claude-spillway serve`のCLIオプション(`--host`, `--port`, `--fallback-threshold-pct`, `--recovery-threshold-pct`, `--log-level`)は設定ファイルより優先されます。詳細は`claude-spillway --help` / `claude-spillway serve --help` / `claude-spillway models --help` / `claude-spillway monitor --help` / `claude-spillway account --help`を実行してください。

### ほかの機器から使う

既定では、同じ機械からしか接続できません。ほかの機器からも使うには、`listen.host`を`0.0.0.0`にします。**このプロキシには認証が無いため、そのままでは同じLANの誰でも使えます。** Ollama CloudのAPIキーはプロキシが付けるので、他人にOllamaの枠を使われるおそれもあります。`listen.allowed_networks`で相手を絞ってください:

```yaml
listen:
  host: 0.0.0.0
  port: 8787
  allowed_networks:
    - loopback          # この機械自身 (127.0.0.1 など)
    - tailscale         # Tailscale経由
    # - 192.168.1.0/24  # LANからも使う場合
```

範囲の外からの接続は、中継・ダッシュボード・状態のAPIのどれも403で断ります。`loopback`を外すと、この機械のClaude Codeが`127.0.0.1`に接続しても断られるので、起動時に警告を表示します。

[Tailscale](https://tailscale.com/)でつないだ機器からは、`http://100.x.y.z:8787`、`http://ホスト名:8787`、`http://ホスト名.tailnet名.ts.net:8787`のどれでも使えます。`allowed_hosts`への追加は不要です。自分のドメイン名など、ほかの名前でダッシュボードを開く場合だけ、その名前を`allowed_hosts`に足してください。

`tailscale`を指定するときは、次の点に注意してください:

- tailnetにつながる機器は、共有された機器も含めてすべて、認証なしで使えます。範囲はTailscaleのACLで絞ってください。
- この機械から自分の`100.x.y.z`への接続は、`tailscale`ではなく`loopback`として扱います。`tailscale serve`・Funnel・この機械のリバースプロキシを経由した接続も同じで、`loopback`を許可していると、その先にいる相手も通ります。**Funnelはインターネット全体に公開する機能なので、このプロキシには使わないでください。**
- Tailscaleのアドレスかどうかは、Linuxではネットワークインターフェースで、それ以外では`tailscale ip`コマンドで確認します。相手への応答がTailscaleを通ることも確認し、`100.x.y.z`を名乗るLANの機器は断ります。確認できないときも断り、理由をプロキシのログに書きます。Linux以外では、プロキシから`tailscale`コマンドを実行できるようにしておいてください。

### 表示言語

CLIのヘルプと`monitor`の画面は、ロケール(`LC_ALL`, `LC_MESSAGES`, `LANG`, `LANGUAGE`)が日本語なら日本語で、それ以外は英語で表示します。`CLAUDE_SPILLWAY_LANG`で指定することもできます:

```bash
CLAUDE_SPILLWAY_LANG=en claude-spillway monitor  # 英語に固定
CLAUDE_SPILLWAY_LANG=ja claude-spillway monitor  # 日本語に固定
```

ログは、検索しやすいように常に英語で出力します。

## 開発

```bash
uv run pytest       # ユニットテスト・結合テスト(ネットワーク接続不要)
uv run ruff check .  # lint
```

```bash
claude-spillway demo                                         # 架空のデータでダッシュボードを配信(http://127.0.0.1:8788/_spillway/)
claude-spillway monitor --port 8788                          # 同じデータをTUIで見る
uv run --extra login python scripts/dashboard_screenshot.py  # READMEの画像を撮り直す(デモのデータから)
```

テストは通信を`httpx.MockTransport`で置き換えているので、オフラインで実行でき、AnthropicとOllamaのquotaも消費しません。

## ステータス

まだ初期段階のプロジェクトです。自分で使うために作り、ほかの人にも役立つかもしれないと考えて公開しています。AnthropicともOllamaとも関係の無い、非公式のプロジェクトです。

## 支援

claude-spillwayが役に立ったら、[コーヒーをおごって](https://buymeacoffee.com/akivajp)いただけると嬉しいです。

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=flat-square&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/akivajp)

## ライセンス

[MIT](LICENSE)
