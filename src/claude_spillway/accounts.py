"""Tell Claude accounts apart, and keep one quota tracker per account.

Several Claude accounts can send their traffic through the same proxy - a
personal subscription in one window and a team seat in another, say. Quota is a
property of the account, so mixing their readings into one tracker would make
every number on screen, and every failover decision, wrong for both.

The proxy still holds no credentials of its own. An account is recognised from
what its requests already carry, and nothing here is written to disk.

Claudeアカウントを見分け、アカウントごとにquotaトラッカーを1つずつ持つモジュール。
同じプロキシを複数のClaudeアカウントが通ることがある(あるウィンドウは個人の
サブスクリプション、別のウィンドウはチームの席、など)。quotaはアカウントに属する
ものなので、観測値を1つのトラッカーに混ぜると、表示される数値もフェイルオーバーの
判断も、どちらのアカウントにとっても誤りになる。

プロキシが自前の認証情報を持たない点は変わらない。アカウントはリクエストが元々
運んでいる情報から見分け、ここからディスクへは何も書き出さない。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .quota import BackendMode, OllamaSnapshot, QuotaTracker

#: Headers that carry the Anthropic credential, in the order they are looked at.
#: Anthropicの認証情報を運ぶヘッダー(参照する順)。
_CREDENTIAL_HEADER_NAMES = ("authorization", "x-api-key")

#: Response header naming the organization a request was billed to.
#: リクエストが計上された組織を示すレスポンスヘッダー。
ORGANIZATION_HEADER = "anthropic-organization-id"

#: Upper bound on tracked accounts. Far above any real use; it only keeps a
#: stream of throwaway credentials from growing the registry without limit.
#: 追跡するアカウント数の上限。実用上は十分すぎる値で、使い捨ての認証情報が
#: 流れ続けても台帳が際限なく膨らまないようにするためだけのもの。
MAX_ACCOUNTS = 8

#: Upper bound on remembered credential fingerprints (tokens rotate, so one
#: account accumulates several over time).
#: 記憶しておく認証情報の指紋の上限(トークンは更新されるため、1アカウントでも
#: 時間とともに複数たまる)。
_MAX_CREDENTIALS = 64

#: The older ``metadata.user_id`` format: ``user_<hash>_account_<uuid>_session_<uuid>``.
#: 旧形式の ``metadata.user_id``: ``user_<hash>_account_<uuid>_session_<uuid>``。
_LEGACY_USER_ID_RE = re.compile(r"_account_([0-9a-fA-F-]{8,})_session_")


def credential_fingerprint(headers: Mapping[str, str]) -> str | None:
    """Return a one-way fingerprint of the request's credential, or ``None``.

    The fingerprint - never the credential itself - is what the registry keys
    on, so a token is not kept anywhere it was not already being kept.

    リクエストの認証情報の一方向の指紋を返す。認証情報が無ければ ``None``。
    台帳のキーには認証情報そのものではなく指紋を使う。これにより、トークンの
    置き場所がこれまでより増えることはない。
    """
    for name in _CREDENTIAL_HEADER_NAMES:
        value = headers.get(name)
        if value:
            return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return None


def parse_account_uuid(body: bytes) -> str | None:
    """Read the account UUID Claude Code puts in a ``/v1/messages`` body.

    Claude Code sends ``metadata.user_id`` as a JSON string holding
    ``account_uuid`` (older versions: an underscore-joined string). Unlike the
    OAuth token, which is replaced every few hours, this stays the same for as
    long as the account is signed in, which is what makes it usable as an
    identity. Anything unreadable, or an empty value (API-key auth), is
    ``None``.

    Claude Codeが ``/v1/messages`` の本文に載せるアカウントUUIDを読む。
    Claude Codeは ``metadata.user_id`` に、``account_uuid`` を含むJSON文字列を
    入れて送る(古いバージョンはアンダースコア区切りの文字列)。数時間ごとに
    入れ替わるOAuthトークンと違い、サインインしている間は変わらないため、
    アカウントの識別に使える。読めない場合や空の場合(APIキー認証)は ``None``。
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    metadata = data.get("metadata")
    user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
    if not isinstance(user_id, str) or not user_id:
        return None
    try:
        # 現行形式: JSON文字列 / the current format: a JSON string
        fields = json.loads(user_id)
    except json.JSONDecodeError:
        # 旧形式: 区切り文字で連結された文字列 / the legacy joined string
        match = _LEGACY_USER_ID_RE.search(user_id)
        return match.group(1) if match else None
    if not isinstance(fields, dict):
        return None
    account_uuid = fields.get("account_uuid")
    return account_uuid if isinstance(account_uuid, str) and account_uuid else None


@dataclass
class Account:
    """One Claude account as seen by the proxy: its tracker and probe state.

    プロキシから見た1つのClaudeアカウント。トラッカーとプローブ用の状態を持つ。
    """

    tracker: QuotaTracker
    #: Stable identity from the request body, when the client sends one.
    #: リクエスト本文から得た安定した識別子(クライアントが送ってくる場合)。
    account_uuid: str | None = None
    #: Organization the account's requests are billed to, once a response has
    #: named it. One account UUID can belong to several organizations, each
    #: with a quota of its own.
    #: リクエストが計上される組織。レスポンスで判明してから入る。1つのアカウント
    #: UUIDが複数の組織に属することがあり、quotaは組織ごとに別である。
    organization_id: str | None = None
    #: Fingerprint of the credential most recently seen for this account.
    #: このアカウントで最後に見た認証情報の指紋。
    credential: str | None = None
    #: Auth headers stashed for the quota probe. In memory only.
    #: quota確認プローブ用に控えた認証ヘッダー。メモリ上にのみ保持する。
    captured_headers: dict[str, str] = field(default_factory=dict)
    #: Set once the usage endpoint answers this account in a way a retry will
    #: not change. Cleared when a different credential shows up.
    #: 使用量エンドポイントが、再試行しても変わらない形で失敗した場合に立てる。
    #: 別の認証情報が現れたら解除する。
    usage_unavailable: bool = False
    #: When a request from this account last passed through.
    #: このアカウントのリクエストが最後に通った時刻。
    last_request_at: float | None = None

    @property
    def identified(self) -> bool:
        """Whether any request has been attributed to this account yet.

        このアカウントに帰属するリクエストを、既に1件でも見たかどうか。
        """
        return self.credential is not None or self.account_uuid is not None

    @property
    def id(self) -> str:
        """An identifier unique among the tracked accounts.

        追跡中のアカウントの中で一意な識別子。
        """
        if self.account_uuid:
            return (
                f"{self.account_uuid}:{self.organization_id}"
                if self.organization_id
                else self.account_uuid
            )
        if self.organization_id:
            # UUIDを運ばないクライアントでは、組織が最も安定した手がかりになる
            # (トークンが更新されても変わらない)。
            # For a client that sends no UUID the organization is the most
            # stable handle there is: it survives a refreshed token.
            return f"org:{self.organization_id}"
        if self.credential:
            # どちらも無い間(最初の応答が届くまで)は指紋の先頭で代用する。
            # With neither (until the first response) the fingerprint's head stands in.
            return f"key-{self.credential[:12]}"
        return "default"


class AccountRegistry:
    """The accounts seen so far, with a tracker each and a shared view of Ollama.

    ``tracker_factory`` must build trackers that share one
    :class:`~claude_spillway.quota.OllamaState`; the Ollama-facing methods here
    rely on that to reach every account through any one tracker.

    The registry always holds at least one account. It starts with an
    unattributed one, which the first identified request claims, so a single
    account behaves exactly as it did before accounts were told apart.

    これまでに見たアカウントの台帳。アカウントごとのトラッカーと、共有のOllama状態を持つ。
    ``tracker_factory`` は、1つの :class:`~claude_spillway.quota.OllamaState` を
    共有するトラッカーを作ること。ここのOllama関連メソッドは、どれか1つの
    トラッカーを通じて全アカウントに届くことを前提にしている。

    台帳は常に1つ以上のアカウントを持つ。最初は帰属先の無いアカウントが1つあり、
    最初に識別できたリクエストがそれを引き取る。そのため、アカウントが1つだけの
    場合は、アカウントを区別する前とまったく同じ挙動になる。
    """

    def __init__(
        self, tracker_factory: Callable[[], QuotaTracker], max_accounts: int = MAX_ACCOUNTS
    ) -> None:
        self._tracker_factory = tracker_factory
        self._max_accounts = max(1, max_accounts)
        self._accounts: list[Account] = [Account(tracker=tracker_factory())]
        # 認証情報の指紋 → アカウント。挿入順を保つので、古いものから捨てられる。
        # Credential fingerprint -> account. Insertion-ordered, so the oldest go first.
        self._by_credential: dict[str, Account] = {}

    # ------------------------------------------------------------------
    # 参照 / lookups
    # ------------------------------------------------------------------

    @property
    def accounts(self) -> list[Account]:
        """Every tracked account, oldest first.

        追跡中の全アカウント(古い順)。
        """
        return list(self._accounts)

    @property
    def primary(self) -> Account:
        """The longest-standing account; where credential-less requests land.

        最も古くからあるアカウント。認証情報の無いリクエストの帰属先でもある。
        """
        return self._accounts[0]

    @property
    def current(self) -> Account:
        """The account that most recently sent a request.

        最後にリクエストを送ってきたアカウント。
        """
        return max(self._accounts, key=lambda account: account.last_request_at or 0.0)

    def label(self, account: Account) -> str:
        """A short name for display: enough to tell the accounts apart.

        表示用の短い名前。アカウント同士を見分けられる程度の長さにする。
        """
        if account.account_uuid:
            head = account.account_uuid[:8]
            shared = sum(1 for other in self._accounts if other.account_uuid == account.account_uuid)
            if shared > 1:
                # 同じUUIDが複数の組織にある場合は、組織の先頭も添えて区別する。
                # The same UUID in several organizations: add the organization's head.
                return f"{head}/{(account.organization_id or '?')[:8]}"
            return head
        if account.organization_id:
            return f"org-{account.organization_id[:8]}"
        if account.credential:
            return f"key-{account.credential[:8]}"
        return "-"

    # ------------------------------------------------------------------
    # アカウントの特定 / attributing requests
    # ------------------------------------------------------------------

    def resolve(
        self,
        headers: Mapping[str, str],
        account_uuid: Callable[[], str | None] | None = None,
        *,
        create: bool = True,
    ) -> Account | None:
        """Return the account a request belongs to.

        A credential seen before is answered from memory. A new one is matched
        by ``account_uuid`` (called only then, since it parses the body), which
        is how a refreshed token stays with its account; failing that, a new
        account is started - unless ``create`` is false, in which case ``None``
        says "not known yet". Requests with no credential at all go to
        :attr:`primary`.

        Matching a new credential by UUID is a guess when that UUID exists in
        more than one organization; :meth:`confirm` corrects it from the
        response. Until then the guess only affects which account's mode the
        request is routed by.

        リクエストが属するアカウントを返す。
        既に見た認証情報は記憶から答える。新しい認証情報は ``account_uuid``
        (本文の解析を伴うため、このときだけ呼ぶ)で照合する。更新されたトークンが
        同じアカウントに紐づき続けるのはこの照合による。照合できなければ新しい
        アカウントを作る。ただし ``create`` が偽なら作らず、``None``
        (まだ分からない)を返す。認証情報がまったく無いリクエストは
        :attr:`primary` に帰属させる。

        同じUUIDが複数の組織にある場合、UUIDによる照合は推測になる。
        :meth:`confirm` がレスポンスを見て訂正する。それまでの間、推測が影響
        するのは「どのアカウントのモードで経路を決めるか」だけである。
        """
        fingerprint = credential_fingerprint(headers)
        if fingerprint is None:
            account = self.primary
        else:
            account = self._by_credential.get(fingerprint)
            if account is None:
                uuid = account_uuid() if account_uuid is not None else None
                account = self._match_by_uuid(uuid)
                if account is None:
                    if not create:
                        return None
                    account = self._claim_or_create(uuid)
                self._bind(fingerprint, account)
        account.last_request_at = time.time()
        return account

    def confirm(
        self, account: Account, headers: Mapping[str, str], organization_id: str | None
    ) -> Account:
        """Settle which account a request belonged to, now that Anthropic answered.

        The response names the organization. Usually that only fills in a
        blank; but if it differs from the account :meth:`resolve` guessed, the
        credential belongs to the same person in another organization, and it
        is re-bound to an account of its own. It also rescues clients that send
        no account UUID: their refreshed token first looks like a new account,
        and the organization shows it to be a known one. Callers should use the
        returned account for everything they record about the response.

        Anthropicの応答を受けて、リクエストがどのアカウントのものだったかを確定する。
        レスポンスは組織を名指しする。通常は空欄を埋めるだけだが、:meth:`resolve`
        が推測したアカウントの組織と異なる場合、その認証情報は同じ人の別組織の
        ものなので、専用のアカウントへ紐づけ直す。アカウントUUIDを送らない
        クライアントもここで救う。更新されたトークンは最初は新しいアカウントに
        見えるが、組織が一致すれば既知のアカウントだと分かる。呼び出し側は、
        レスポンスに関する記録にはここで返されたアカウントを使うこと。
        """
        if not organization_id or account.organization_id == organization_id:
            return account
        # 同じUUID(UUIDが無ければ無いもの同士)で、この組織に既にあるアカウントを探す。
        # Look for an account already known in this organization with the same
        # UUID (or, without one, likewise without).
        other = next(
            (
                candidate
                for candidate in self._accounts
                if candidate is not account
                and candidate.account_uuid == account.account_uuid
                and candidate.organization_id == organization_id
            ),
            None,
        )
        if other is None:
            if account.organization_id is None:
                # 初めて組織が分かった。空欄を埋めるだけでよい。
                # The organization is known for the first time: fill in the blank.
                account.organization_id = organization_id
                return account
            # 推測が外れていた: 同じUUIDだが組織が違う。専用のアカウントを作る。
            # The guess was wrong: same UUID, another organization. Start its own.
            other = self._create(account.account_uuid)
            other.organization_id = organization_id
        elif account.organization_id is None and len(self._accounts) > 1:
            # この認証情報のために仮に作ったアカウントは、既存のアカウントの
            # ものだった(UUIDを運ばないクライアントのトークンが更新された場合)。
            # 二重に数えないよう、仮のアカウントを捨てる。
            # The account started for this credential turns out to be one that
            # was already known - a refreshed token from a client that sends no
            # UUID. Drop the provisional one so it is not counted twice.
            self._accounts.remove(account)
            self._by_credential = {
                key: value for key, value in self._by_credential.items() if value is not account
            }
        fingerprint = credential_fingerprint(headers)
        if fingerprint is not None:
            self._bind(fingerprint, other)
        other.last_request_at = time.time()
        return other

    def _match_by_uuid(self, uuid: str | None) -> Account | None:
        if not uuid:
            return None
        matches = [account for account in self._accounts if account.account_uuid == uuid]
        if not matches:
            return None
        # 複数ある(同じUUIDが複数組織にある)場合は、直近に使われた方を仮に選ぶ。
        # Several (one UUID across organizations): take the most recent as a guess.
        return max(matches, key=lambda account: account.last_request_at or 0.0)

    def _claim_or_create(self, uuid: str | None) -> Account:
        first = self._accounts[0]
        if not first.identified:
            # 起動時からある帰属先の無いアカウントを引き取る。
            # Claim the unattributed account that has been there since startup.
            first.account_uuid = uuid
            return first
        return self._create(uuid)

    def _create(self, uuid: str | None) -> Account:
        account = Account(tracker=self._tracker_factory(), account_uuid=uuid)
        self._accounts.append(account)
        if len(self._accounts) > self._max_accounts:
            # 上限を超えたら、最も長く使われていないものを捨てる(今作ったものは除く)。
            # Over the cap: drop the least recently used, never the one just made.
            stale = min(self._accounts[:-1], key=lambda item: item.last_request_at or 0.0)
            self._accounts.remove(stale)
            self._by_credential = {
                key: value for key, value in self._by_credential.items() if value is not stale
            }
        return account

    def _bind(self, fingerprint: str, account: Account) -> None:
        # 入れ直して挿入順の末尾へ移す(最近使ったものを残すため)。
        # Re-insert so it moves to the end of the insertion order.
        self._by_credential.pop(fingerprint, None)
        self._by_credential[fingerprint] = account
        account.credential = fingerprint
        while len(self._by_credential) > _MAX_CREDENTIALS:
            del self._by_credential[next(iter(self._by_credential))]

    # ------------------------------------------------------------------
    # Ollama側(全アカウント共通) / the Ollama side, common to all accounts
    # ------------------------------------------------------------------

    @property
    def ollama_snapshot(self) -> OllamaSnapshot | None:
        """The latest Ollama reading.

        直近のOllamaの観測値。
        """
        return self.primary.tracker.ollama_snapshot

    @property
    def ollama_unavailable_reason(self) -> str | None:
        """Why Ollama cannot be used at all, or ``None`` while it can.

        Ollamaがそもそも使えない理由。使える間は ``None``。
        """
        return self.primary.tracker.ollama_unavailable_reason

    def observe_ollama(self, snapshot: OllamaSnapshot) -> None:
        """Take in a new Ollama reading and let every account re-decide.

        新しいOllamaの観測値を取り込み、全アカウントに再判定させる。
        """
        self.primary.tracker.observe_ollama(snapshot)
        self._reevaluate_others(self.primary)

    def mark_ollama_unavailable(
        self, reason: str, retry_after_seconds: float | None = None
    ) -> None:
        """Record that Ollama cannot serve at all; every account goes back to Anthropic.

        Ollamaがそもそも使えないことを記録する。全アカウントがAnthropicへ戻る。
        """
        self.primary.tracker.mark_ollama_unavailable(reason, retry_after_seconds)
        self._reevaluate_others(self.primary)

    def note_ollama_failures(self, consecutive_failures: int, account: Account) -> BackendMode:
        """Tell every account Ollama keeps failing; return ``account``'s mode.

        Whether to leave Ollama depends on each account's own Anthropic
        headroom, so each tracker is asked rather than one deciding for all.

        Ollamaが失敗し続けていることを全アカウントに伝え、``account`` のモードを返す。
        Ollamaから離れるかどうかは各アカウントのAnthropic残量によるため、1つの
        トラッカーに決めさせず、それぞれに判断させる。
        """
        for other in self._accounts:
            other.tracker.note_ollama_failures(consecutive_failures)
        return account.tracker.mode

    def _reevaluate_others(self, done: Account) -> None:
        for account in self._accounts:
            if account is not done:
                account.tracker.reevaluate()
