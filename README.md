# claude-spillway

[![PyPI](https://img.shields.io/pypi/v/claude-spillway)](https://pypi.org/project/claude-spillway/)
[![Python](https://img.shields.io/pypi/pyversions/claude-spillway)](https://pypi.org/project/claude-spillway/)
[![License: MIT](https://img.shields.io/pypi/l/claude-spillway)](https://github.com/akivajp/claude-spillway/blob/main/LICENSE)

[日本語版 README はこちら](https://github.com/akivajp/claude-spillway/blob/main/README.ja.md)

A quota-aware failover proxy for [Claude Code](https://claude.com/claude-code).

`claude-spillway` sits between Claude Code and Anthropic's API. It forwards
requests to Anthropic as normal, but watches the rate-limit headers on every
response. When your quota (the rolling 5-hour / 7-day usage window on a
Claude Pro/Max/Team subscription, or the classic request/token limits on an
API key) runs low, it automatically "spills over" `POST /v1/messages` traffic
to [Ollama Cloud](https://ollama.com) instead — and switches back to
Anthropic once quota recovers.

It was built to solve a very specific problem: you're paying for both a
Claude subscription and Ollama Cloud, and you'd rather burn through your
(often cheaper, more relaxed) Ollama quota automatically instead of getting
hard-blocked by Anthropic rate limits mid-session.

![The claude-spillway dashboard, showing each Claude account's 5-hour window, weekly window and Fable weekly limit next to Ollama Cloud's quota](https://raw.githubusercontent.com/akivajp/claude-spillway/main/docs/images/dashboard-en.png)

Every backend at a glance, in the browser: how much of each window is left,
how long until it resets, and markers for the thresholds the proxy switches
on. With several Claude accounts there is a card per account, each showing
whether that account is currently failed over. The proxy serves the page
itself at `http://127.0.0.1:8787/_spillway/`, so there is nothing extra to
run, and `monitor` prints the address. It is available in English and
Japanese, switchable from the page.

`claude-spillway monitor` shows the same thing in a terminal.

![The claude-spillway monitor TUI, with a quota table per account and one for Ollama Cloud](https://raw.githubusercontent.com/akivajp/claude-spillway/main/docs/images/monitor-en.png)

Both pictures are of the demo (`claude-spillway demo`), which runs on made-up
data - use it to see the views for yourself without any real account.

## How it works

```
Claude Code --ANTHROPIC_BASE_URL--> claude-spillway --> Anthropic API
                                          |
                                          '--(quota low)--> Ollama Cloud
                                                             (Anthropic-
                                                              compatible
                                                              /v1/messages)
```

- Every response from Anthropic carries rate-limit headers
  (`anthropic-ratelimit-unified-5h-utilization`,
  `anthropic-ratelimit-unified-7d-utilization` for subscription plans, or
  `anthropic-ratelimit-{requests,tokens}-{limit,remaining}` for API-key
  billing). claude-spillway parses these on every call — no extra API calls
  needed to know your usage.
- When the tighter of the 5-hour and weekly windows (for API-key billing, of
  the request and token limits) has less than `fallback_threshold_pct`
  (default 10%) left, subsequent `POST /v1/messages`
  calls are routed to Ollama Cloud instead, with the model name rewritten
  per your `model_mapping` config.
- Requests to Anthropic don't need credentials configured in
  claude-spillway: whatever `Authorization`/`x-api-key` header Claude Code
  sends is forwarded as-is. Only Ollama Cloud needs an API key in the config
  (Ollama's Anthropic-compatible endpoint only accepts `Authorization:
  Bearer`, not `x-api-key` — see
  [ollama/ollama#16922](https://github.com/ollama/ollama/issues/16922)).
- Because the proxy adds that key itself, it refuses requests a browser sends
  on behalf of another web page (a foreign `Origin` header) with a 403. The
  same goes for the dashboard and any browser request under a domain name it
  does not know, because a website can point its own name at your machine
  (DNS rebinding). If you open the dashboard through a reverse proxy with a
  domain of its own, or use that name with `monitor --host`, add it to
  `listen.allowed_hosts`. IP addresses, names without a dot, local names
  (`*.local`, `*.lan`, `*.internal`, …) and `*.ts.net` need no entry, and
  Claude Code can connect under any name.
- A background probe reads your quota from the OAuth usage endpoint — the one
  Claude Code itself reads for `/usage` — which **consumes no quota** and also
  reports when each window resets. Once the remaining ratio climbs back above
  `recovery_threshold_pct` (default 20%, intentionally higher than the
  fallback threshold to avoid flapping), traffic switches back to Anthropic.
  That endpoint is OAuth-only and is not part of the published API, so when it
  is unavailable the proxy falls back to the rate-limit headers of relayed
  traffic — and, only while in fallback where no traffic is flowing, to a
  minimal `/v1/messages` request that does cost a little quota.

### Using it with several Claude accounts

Claude Code sessions signed in to different Claude accounts can share one claude-spillway - a personal subscription in one window and a Team seat in another, say. Quota belongs to an account, so both the tracking and the failover decision are per account: one account running dry leaves the other on Anthropic. The state of Ollama Cloud is common to all of them.

- Accounts are told apart by the identifier Claude Code puts in the request body (`account_uuid` inside `metadata.user_id`) together with the response's `anthropic-organization-id`, so an account stays the same account when its OAuth token is refreshed every few hours. A request without the identifier, such as one using a token shared through an environment variable, counts as the account of its organization (or separately, if you use several accounts of that organization, since nothing says which one it is). With neither, each credential counts as an account of its own.
- The dashboard and the TUI show one Anthropic card (table) per account, only when there are two or more. `/_spillway/status` lists every account under `accounts`; the top-level `mode` / `anthropic` are those of the account used most recently.
- The Fable-only weekly allowance (what Claude Code calls the "Fable limit") is shown per account too. Anthropic reports it only on responses to Fable requests, in the `anthropic-ratelimit-unified-7d_oi-*` headers, so the value is refreshed only when Fable is used (its observation time is shown with it). Running out of it leaves every other model usable, so it plays no part in the failover decision.
- Each account's last reading (utilization and reset times) is kept in `~/.local/share/claude-spillway/accounts-state.json` and restored at startup, so every account's headroom is shown right after a restart without waiting for traffic. A window whose reset time has passed counts as replenished (100% left). Only identifiers and readings are written; `quota.persist_readings: false` turns it off.
- Credentials are still only held in memory, never stored. An account that has been idle stops being refreshed once its stashed token expires, and resumes with its next request.

#### Choosing the account a new session starts under

The proxy never swaps the credential on a request. What can be chosen is which account a *new* session starts under, and that is the job of the launcher, `claude-spillway-launch`. It sets `CLAUDE_CONFIG_DIR` and runs Claude Code - it does not touch a credential, and a session never changes account midway.

1. Add the account.

   ```sh
   claude-spillway account add team            # config directory: ~/.claude-profiles/team
   claude-spillway account add team ~/somewhere/team   # or name the place
   ```

   The command:
   - creates the config directory and shares `projects`, `plugins`, `CLAUDE.md`, `settings.json` and `settings.local.json` with the main config directory (`~/.claude`) by symlink (`--no-share` skips this; the sign-in is never shared)
   - adds the account to `accounts.profiles` in the config file, keeping its comments and leaving the previous content in `config.yaml.spillway-bak-<timestamp>`. The first time, the account already in use is registered too, first, under the name `default`
   - then starts `claude auth login` for that config directory (`--no-login` skips this). Claude Code stores the sign-in inside the profile itself; claude-spillway never receives it

2. Tie projects to an account in the config if you want to (see [config.example.yaml](config.example.yaml)). The first profile is the one preferred while quota is close.

   ```yaml
   accounts:
     profiles:
       - name: default
         config_dir: ~/.claude
       - name: team
         config_dir: ~/.claude-profiles/team
         projects:            # sessions under here always use team
           - ~/work/acme/*
   ```

3. Start Claude Code through the launcher.
   - Terminal: `alias claude='claude-spillway-launch claude'`
   - VS Code extension: set `claudeCode.claudeProcessWrapper` in the user settings to the full path of `claude-spillway-launch` (it cannot be set per workspace)

The account is decided in this order:

| # | Decided by | Use |
|---|---|---|
| 1 | The `CLAUDE_SPILLWAY_ACCOUNT=<name>` environment variable | Name the account for one session |
| 2 | `claude-spillway account pin <name> [--path DIR] [--once]` | Pin a directory and everything below it; `--once` covers the next session only |
| 3 | `projects` in the config | Tie a project to an account |
| 4 | The account with the most headroom | When none of the above applies |

- An existing `CLAUDE_CONFIG_DIR` is left as it is.
- When the chosen profile is signed in, the launcher leaves `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` out of the launch. They outrank a profile's sign-in, so left in place every profile would run as the same account.
- "Headroom" in step 4 is an account's tightest window: the least of what is left in its 5-hour window, its weekly window and its Fable-only weekly allowance, since an account can only be used until the first of them runs out. Windows the proxy has no reading for are left out. Set `consider_fable: false` to leave the Fable allowance out if you do not use Fable.
- In step 4 an earlier profile is still chosen while it is within `prefer_margin_pct` (10 points by default) of the best one, and an account the proxy has not seen yet counts as full.
- An account chosen by quota is kept for that directory for `sticky_minutes` (300 by default), so the several processes an editor window starts all land on one account. It is re-chosen early if that account runs low.
- `claude-spillway account list` shows each account's headroom and the account the current directory would get. Decisions are logged to `~/.local/share/claude-spillway/launch.log`.

#### Freezing an account you will not use for a while

```sh
claude-spillway account freeze team     # set it aside
claude-spillway account unfreeze team   # bring it back
```

- Freezing adds one line, `frozen: true`, to that profile in the config (unfreezing removes it). The profile, its sign-in and its pins are all kept.
- The launcher never chooses a frozen account. A pin or `projects` entry naming it is passed over, and the next rule decides; naming it in `CLAUDE_SPILLWAY_ACCOUNT` is an error.
- The proxy stops checking a frozen account's quota and leaves it off the status and the dashboard. A running proxy notices the config change by itself, so no restart is needed.
- Sessions already open carry on: freezing does not block that account's traffic.
- The last account that is not frozen cannot be frozen.

### Why only `/v1/messages` fails over

Only the actual inference call (`POST /v1/messages`) is subject to
failover. Auxiliary endpoints such as `/v1/messages/count_tokens` or model
listing always go to Anthropic, never to Ollama. This is deliberate: Ollama
Cloud's Anthropic-compatibility shim is known to hang and even restart the
server when it receives requests to endpoints it doesn't support
([ollama/ollama#13949](https://github.com/ollama/ollama/issues/13949)),
which would be far worse than just missing a token count.

### A note on Ollama Cloud quota visibility

Ollama Cloud still publishes **no documented quota API**
([ollama/ollama#15663](https://github.com/ollama/ollama/issues/15663),
[#16448](https://github.com/ollama/ollama/issues/16448)), and its inference
responses carry no rate-limit headers at all. Until 2026-10 the undocumented
`GET /api/usage` returned the session and weekly utilization for an API key, but
it now returns request counts only. The quota (%) and **exact reset times** are
only shown on the account's settings page (<https://ollama.com/settings>, Usage
tab), which needs a signed-in browser session.

To read it, sign in once with `ollama-login`. It drives your installed Chrome
through Playwright (an optional extra), so install with the `login` extra:

```bash
uv tool install 'claude-spillway[login]'   # or: pip install 'claude-spillway[login]'
claude-spillway ollama-login
```

A browser window opens for you to sign in (nothing about the sign-in itself is
automated). Once signed in, the session cookie is saved **with its expiry** to
`~/.config/claude-spillway/ollama-session.json` (mode 0600), and the browser
profile is kept, so later runs export the cookie headlessly while that profile
is still signed in. The proxy re-reads the file, so no restart is needed.

- The dashboard and TUI show when the session expires (about 90 days after
  sign-in): amber under 14 days left, red once expired. Run `ollama-login`
  again then.
- Signing in needs a screen. Over SSH, point `DISPLAY` (and `XAUTHORITY`) at
  the desktop session, or run it on a machine with a screen and copy the file.
- `--headed` always opens the window; `--channel chromium` uses Playwright's
  own browser (`playwright install chromium`) when Chrome is not installed.
- Instead of the file, `ollama.session_cookie` can hold the cookie value
  directly. It wins over the file, but its expiry is then unknown.

The page is read every `ollama.usage_page_interval_seconds` (default 120s), not
on every probe. The page is not an API, so a redesign degrades to "no data"
rather than an error.

Without a cookie, Ollama's quota stays unknown and routing behaves as if Ollama
had headroom (the `ollama_min_remaining_pct` guard cannot engage).

### Models that never go to Ollama

A model nothing on Ollama can stand in for can be kept out of failover by listing a name pattern under `routing.anthropic_only_models`. Requests for it keep going to Anthropic even while the account is in fallback; once the quota is gone, Anthropic's rate-limit error comes back as is.

```yaml
routing:
  anthropic_only_models:
    - "claude-fable-*"
```

### When Ollama Cloud cannot be used

While any of the following holds, Ollama Cloud is treated as unusable as a
failover target. The proxy does not fail over (Anthropic's quota is used to the
end), and the dashboard and the TUI hide the Ollama card together with the
thresholds and policy, showing "failover off" and the reason instead.

| Reason | Detected when | Cleared |
|---|---|---|
| `not_configured` | `ollama.api_key` is empty | Set it and restart |
| `no_allocation` | The settings page has no usage meters and a $0 pay-as-you-go balance (a lapsed subscription) | Automatically, once the meters can be read again |
| `payment_required` | Ollama answered a failed-over request with HTTP 402 | Retried after one hour |

A request that got the 402 is not passed back to the client; it is re-sent to
Anthropic. The state is also reported as `ollama.available` /
`ollama.unavailable_reason` by `/_spillway/status`. Direct routing by model
name (`direct_models`) is not subject to this.

### About Ollama's reset times (estimated)

The settings page reports exact reset times. Only when a reading comes without
them (the old `/api/usage` shape) does the monitor fall back to an estimate:
utilization cannot fall until a window resets, so the first observed rise marks
the start of a fresh window, and "that rise + the window's maximum length" (5h
for session, 7d for weekly) is the latest the reset could have been. The
estimate is an **upper bound**, not the truth, so it is prefixed with a `~`.

Estimates are display-only. Routing decisions never read them -
`burn_rate_balance` uses the measured resets when it has them, and otherwise
treats a window with an unknown reset as freshly started.

The status endpoint and TUI still also report self-tracked counters (requests
relayed, failures, last status code) covering only the traffic that passed
through this proxy.

### Choosing a backend

With both sides' quota visible, `routing.policy` decides between them while
neither is critical:

- `anthropic_first` (default) — stay on Anthropic until it runs low, then fail
  over. The original behaviour.
- `weekly_balance` — while both short windows are comfortable
  (`balance_session_floor_pct`), prefer whichever side has more of its **weekly**
  window left, switching only once the other side is ahead by
  `balance_margin_pct` so two near-equal backends don't oscillate.
- `burn_rate_balance` — compare, per window, how much is left relative to how
  long the window still has to run (`remaining / (time to reset / window
  length)`), take the tightest window per backend, and prefer the side whose
  tightest reading is better. A reset time we don't know (Ollama without a
  session cookie) is assumed to be a window that just started — the most generous
  reading — so the unknown never manufactures urgency. `anthropic_priority_weight`
  (default 1.1) leans the comparison toward the Claude subscription you are
  already paying for; at parity it wins, and it needs to be ~9% worse before
  traffic moves to Ollama. It moves back once Anthropic is ahead by
  `balance_margin_pct`. Like `weekly_balance`, it only acts while both short
  windows are comfortable. Use it as a safety valve when one side is burning
  quota faster than its reset will allow.
- `most_headroom` — compare each side by its tightest window and prefer the
  roomier one. A backend can only be used until the first of its windows runs
  out, so the least left among the windows there is a reading for counts as
  that side's headroom (Anthropic: the 5-hour and weekly windows; Ollama: the
  session and weekly windows, or the weekly alone when that is all there is).
  `anthropic_priority_weight` and `balance_margin_pct` apply as they do to the
  other policies. The Fable-only weekly allowance is not part of the comparison

Three rules come before every policy, in this order:

1. **Reverse failover.** Ollama Cloud can get slow or fail outright when a model
   is busy. After `ollama_failure_threshold` consecutive failures, traffic goes
   back to Anthropic provided its 5-hour window still has
   `reverse_failover_min_5h_pct` left to serve with, and Ollama is left alone for
   `reverse_failover_cooldown_seconds`.
2. **Ollama exhaustion.** Never fail over into an Ollama account that is itself
   nearly out (`ollama_min_remaining_pct`), unless Anthropic has even less left.
3. **Failover.** If Anthropic drops below `quota.fallback_threshold_pct`,
   traffic goes to Ollama.

## Using an Ollama model on purpose

Failover routes by quota. You can also route by **name**: ask Claude Code for a
model that only exists on Ollama Cloud, and the proxy sends it straight there,
whatever your Anthropic quota looks like.

This works because of how Claude Code validates a model name: it does not
consult a list, it sends an actual one-token `POST /v1/messages` and sees what
comes back. That request goes through `ANTHROPIC_BASE_URL`, which is this proxy.
Relaying `glm-5.3-flash:cloud` to Anthropic can only produce a 404, which is
exactly the `Model '...' not found` Claude Code reports. Answering it from
Ollama instead makes the name work.

The proxy learns which names those are from Ollama's own listing
(`GET /api/tags`, a read that is not counted as a request), refreshed hourly.
Names beginning with `claude`, and Claude Code's aliases (`opus`, `sonnet`, …),
are never diverted whatever the listing or your config says.

### Putting them in `/model`

To get them into the `/model` list rather than having to type the name:

```bash
claude-spillway models                         # what Ollama Cloud serves right now
claude-spillway models --sync-picker           # add them to /model, subject to the config filters
claude-spillway models --sync-picker --pick    # choose which ones, interactively
```

Twenty rows at once is a lot to look at, and most models are ones you will
never open. `--pick` shows a checkbox list you toggle by row number (`a` =
all, `n` = none, `Enter` = confirm, `q` = cancel). The list starts from what
the settings file already holds, so re-running it keeps your earlier choice —
this tool keeps no state of its own, the settings file is the memory. For the
scripted (non-TTY) case, `--include` / `--exclude` take fnmatch patterns,
repeatable or comma-separated, and override the config file's filters.

`--sync-picker` writes the `modelPicker` key of `~/.claude/settings.json` (the
path, filters and labels all come from `direct_models.picker` in your config).
Nothing else in that file is touched, and the previous contents are kept beside
it. Restart Claude Code and the rows are there.

What happens after you pick one is Claude Code's own doing, not this proxy's:
Claude Code saves the choice into the `model` key of the same file and restores
it on the next launch.

Each row carries `behavesAs` (default `claude-sonnet-5`), which is not optional
in practice — Claude Code does not offer a row at all for a model its release
has no catalog entry for, and without it you get a warning on every launch. The
context window is assumed to be 200k; if a model serves more, list it under
`picker.extended_context` and the row is written as `…:cloud[1m]`; the proxy
strips the marker again before the request leaves for Ollama.

### Two things worth knowing

- **Token counting.** Claude Code asks Anthropic to count tokens for whichever
  model is selected, and Anthropic 404s on a name it does not know — which would
  leave the context meter blind. For a direct-routed model the request is
  relayed with the model swapped for `count_tokens_stand_in`, giving an
  approximate count from a different tokenizer rather than none. Ollama is never
  asked; its shim is unstable for that endpoint.
- **Quota routing is untouched.** A direct request never moves the backend mode,
  never counts toward the reverse failover, and is not blocked by
  `ollama_min_remaining_pct`. You named that model, so the proxy does not
  second-guess you — and a busy model you pinned must not reroute everything
  else. Its counters are reported separately, under `direct_models`.

Set `direct_models.enabled: false` to turn all of this off and route purely by
quota.

## Installation

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install claude-spillway
```

Or run it without installing:

```bash
uvx --from claude-spillway claude-spillway serve
```

To work on it instead, clone the repository:

```bash
git clone https://github.com/akivajp/claude-spillway.git
cd claude-spillway
uv sync
```

## Quick start

1. Put the example config in the location `serve` reads by default, and set
   your Ollama Cloud API key (get one at <https://ollama.com/settings/keys>):

   ```bash
   mkdir -p ~/.config/claude-spillway
   curl -o ~/.config/claude-spillway/config.yaml \
     https://raw.githubusercontent.com/akivajp/claude-spillway/main/config.example.yaml
   export OLLAMA_API_KEY=your-ollama-cloud-api-key
   ```

2. Start the proxy:

   ```bash
   claude-spillway serve
   ```

3. Point Claude Code at it and launch as usual:

   ```bash
   export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
   claude
   ```

4. (Optional) In another terminal, watch quota status live:

   ```bash
   claude-spillway monitor
   ```

   claude-spillway never holds Anthropic credentials of its own — it borrows
   the one Claude Code sends. So `monitor` shows a "waiting" message until at
   least one real request has passed through. After that it keeps polling on
   its own and stays live even while you are idle, because reading the usage
   endpoint costs no quota.

5. (Optional) Or watch the same thing in a browser, at
   <http://127.0.0.1:8787/_spillway/>. Both `serve` and `monitor` print the
   address, so there is nothing to memorise.

   The page is served by the proxy itself, so it needs no separate process and
   loads nothing from the network. It shows both backends side by side with
   their remaining quota, reset countdowns and the thresholds it switches on,
   and refreshes on its own. It turns red the moment the proxy stops
   answering, which is worth knowing quickly: while `ANTHROPIC_BASE_URL`
   points here, Claude Code cannot reach Anthropic either.

You can try the whole flow without any real credentials using the bundled
fake upstream servers — see
[`scripts/manual_smoketest/`](https://github.com/akivajp/claude-spillway/tree/main/scripts/manual_smoketest).

To keep it running in the background instead of starting it by hand, install it
as a systemd user service — one script in the repository does the whole thing:

```bash
git clone https://github.com/akivajp/claude-spillway.git
cd claude-spillway
./scripts/install-service.sh
```

See [docs/service.md](https://github.com/akivajp/claude-spillway/blob/main/docs/service.md)
for what it sets up, and how to upgrade or remove it.

Running on Windows with WSL2? See
[docs/wsl-windows.md](https://github.com/akivajp/claude-spillway/blob/main/docs/wsl-windows.md)
for wiring up both the Windows-side and the WSL-side Claude Code extension.

## Configuration

See [`config.example.yaml`](https://github.com/akivajp/claude-spillway/blob/main/config.example.yaml) for the full reference.

When `-c` is omitted, the config file is looked up in this order:

1. the path in the `CLAUDE_SPILLWAY_CONFIG` environment variable
2. `~/.config/claude-spillway/config.yaml` (honours `$XDG_CONFIG_HOME`; on
   Windows, `%APPDATA%\claude-spillway\config.yaml`)

If neither exists, claude-spillway starts on its built-in defaults. Key fields:

| Field | Default | Description |
|---|---|---|
| `listen.host` / `listen.port` | `127.0.0.1` / `8787` | Where claude-spillway listens |
| `listen.allowed_hosts` | `[]` | Domain names under which the dashboard and `monitor --host` may be used, e.g. that of a reverse proxy |
| `listen.allowed_networks` | `[]` | Who may connect: `loopback`, `tailscale` or CIDR ranges. Empty means everyone; see [Using it from other machines](#using-it-from-other-machines) |
| `anthropic.base_url` | `https://api.anthropic.com` | Anthropic API endpoint |
| `ollama.base_url` | `https://ollama.com` | Ollama Cloud endpoint |
| `ollama.api_key` | — | Ollama Cloud API key (supports `${ENV_VAR}`) |
| `ollama.session_file` | `<config dir>/ollama-session.json` | Where `ollama-login` saves the ollama.com session (re-read on every fetch) |
| `ollama.session_cookie` | — | `__Secure-session` cookie value, given directly; wins over `session_file` |
| `ollama.usage_page_interval_seconds` | `120.0` | How often the ollama.com settings page is read |
| `quota.fallback_threshold_pct` | `10.0` | Remaining % below which we fail over |
| `quota.recovery_threshold_pct` | `20.0` | Remaining % above which we switch back |
| `quota.probe_interval_seconds` | `60.0` | How often the background probe refreshes the quota reading |
| `quota.use_usage_endpoint` | `true` | Read quota from the OAuth usage endpoint (consumes no quota) |
| `quota.persist_readings` | `true` | Keep each account's last reading on disk and restore it at startup |
| `routing.policy` | `anthropic_first` | `anthropic_first`, `weekly_balance`, `burn_rate_balance` or `most_headroom` |
| `routing.anthropic_only_models` | `[]` | Model name patterns failover never sends to Ollama (e.g. `claude-fable-*`) |
| `routing.anthropic_priority_weight` | `1.1` | `burn_rate_balance` and `most_headroom`: how much to favour Anthropic |
| `routing.ollama_min_remaining_pct` | `5.0` | Never fail over once Ollama is this low |
| `routing.ollama_failure_threshold` | `5` | Consecutive Ollama failures that send traffic back |
| `model_mapping.rules` / `model_mapping.default` | — | Anthropic model name -> Ollama model name |
| `direct_models.enabled` | `true` | Route a request by model name when only Ollama serves it |
| `direct_models.discover` | `true` | Learn those names from Ollama's own listing |
| `direct_models.extra` | `[]` | Names to treat as direct on top of the discovered ones |
| `direct_models.count_tokens_stand_in` | `claude-sonnet-5` | Model substituted when counting tokens for a direct-routed one |
| `direct_models.picker.settings_path` | `~/.claude/settings.json` | Settings file `models --sync-picker` updates |
| `direct_models.picker.behaves_as` | `claude-sonnet-5` | Known model whose client-side handling Claude Code applies to these rows |
| `direct_models.picker.extended_context` | `[]` | Patterns whose rows claim a 1M-token context |
| `accounts.profiles` | `[]` | The Claude accounts the launcher chooses between (`name` / `config_dir` / `projects` / `frozen`); `claude-spillway account add` adds one, `account freeze` / `unfreeze` set one aside and bring it back |
| `accounts.selection` | `most_remaining` | `most_remaining` (the account with the most headroom) or `first` (always the first) |
| `accounts.prefer_margin_pct` | `10.0` | An earlier account is chosen while within this many points of the best |
| `accounts.sticky_minutes` | `300.0` | How long a directory keeps the account chosen for it, in minutes |
| `accounts.consider_fable` | `true` | Count the Fable-only weekly allowance in an account's headroom |

CLI flags on `claude-spillway serve` (`--host`, `--port`,
`--fallback-threshold-pct`, `--recovery-threshold-pct`, `--log-level`)
override the config file. Run `claude-spillway --help` /
`claude-spillway serve --help` / `claude-spillway models --help` /
`claude-spillway monitor --help` for details.

### Using it from other machines

By default only the same machine can connect. To use the proxy from other
machines, set `listen.host` to `0.0.0.0`. **The proxy has no authentication, so
on its own that opens it to everyone on your LAN** — and since the proxy adds
your Ollama Cloud API key itself, they could spend your Ollama quota. Use
`listen.allowed_networks` to limit who gets in:

```yaml
listen:
  host: 0.0.0.0
  port: 8787
  allowed_networks:
    - loopback          # this machine itself (127.0.0.1 etc.)
    - tailscale         # over Tailscale
    # - 192.168.1.0/24  # the LAN, if you want it
```

Connections from anywhere else get a 403 on every path: the relay, the
dashboard and the status API. Without `loopback`, Claude Code on this machine
is refused at `127.0.0.1` too, so `serve` warns about that at startup.

From machines on your [Tailscale](https://tailscale.com/) network,
`http://100.x.y.z:8787`, `http://hostname:8787` and
`http://hostname.your-tailnet.ts.net:8787` all work without an entry in
`allowed_hosts`. Only other names, such as a domain of your own, need to be
added there before the dashboard opens under them.

If you allow `tailscale`, keep in mind:

- Every device that can reach this machine over the tailnet, including shared
  ones, can use the proxy without authentication. Use Tailscale's ACLs to
  narrow that down.
- Connections from this machine to its own `100.x.y.z` count as `loopback`, not
  `tailscale`. So do those through `tailscale serve`, Funnel or a reverse proxy
  on this machine: allowing `loopback` lets in whoever is behind them. **Funnel
  publishes to the whole internet: do not use it with this proxy.**
- Whether an address is Tailscale's is checked against the network interfaces
  on Linux, and with the `tailscale ip` command elsewhere. Replies must also go
  out through Tailscale, which keeps out LAN machines that merely claim a
  `100.x.y.z` address. If this cannot be confirmed, the connection is refused
  and the proxy's log says why. Outside Linux, make sure the proxy can run
  `tailscale`.

### Interface language

CLI help text and the `monitor` TUI are shown in English by default, and in
Japanese when the environment locale asks for it (`LC_ALL`, `LC_MESSAGES`,
`LANG` or `LANGUAGE` starting with `ja`). Set `CLAUDE_SPILLWAY_LANG` to
override the detection explicitly:

```bash
CLAUDE_SPILLWAY_LANG=en claude-spillway monitor  # force English
CLAUDE_SPILLWAY_LANG=ja claude-spillway monitor  # force Japanese
```

Log records emitted through `logging` are always in English, so they stay
easy to grep and to search for online.

## Development

```bash
uv run pytest      # unit + integration tests (no network access needed)
uv run ruff check . # lint
```

```bash
claude-spillway demo                                         # serve the dashboard over made-up data (http://127.0.0.1:8788/_spillway/)
claude-spillway monitor --port 8788                          # the same data in the TUI
uv run --extra login python scripts/dashboard_screenshot.py  # retake the README images (from the demo data)
```

Tests exercise the full request/response path (including the mode switch
and hysteresis logic) against `httpx.MockTransport`, so they run offline and
don't touch real Anthropic/Ollama quota.

## Status

Early-stage, built for personal use and shared in case it's useful to
others. Not affiliated with Anthropic or Ollama.

## Support

If claude-spillway saves you from hitting a rate limit mid-session, you can
[buy me a coffee](https://buymeacoffee.com/akivajp).

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=flat-square&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/akivajp)

## License

[MIT](https://github.com/akivajp/claude-spillway/blob/main/LICENSE)
