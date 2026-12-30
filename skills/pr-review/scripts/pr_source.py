#!/usr/bin/env python3
"""PR 來源解析：PR 參照、git remote URL，以及 Gitea 的 PR metadata。

這個模組不碰 git 也不寫檔，只負責三件事：

- 把使用者給的「PR 編號或網址」解析成 :class:`PrRef`
- 把 git remote URL 解析成 :class:`RemoteInfo`（會剝掉 URL 內嵌的帳密）
- 向 Gitea API 讀取 PR 的標題、目標分支等 metadata（唯讀，可省略）

Token 一定要綁定主機：只有當 API 的來源（scheme、主機、port）與「存這個 token 時指定的 Gitea 網址」
完全相同時才會送出。token 的來源有兩種：用 ``set-token`` 存進 secret store 的（以網址為 key，見 ``pr_config.py``），
以及環境變數 ``GITEA_TOKEN``（必須搭配 ``GITEA_BASE_URL`` 宣告它屬於哪一台）。
remote 與貼上的 PR 網址都是輸入，不能由輸入決定憑證要送去哪裡；轉址到不同來源時也一律拒絕。
"""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import pr_outcome as outcomes

USER_AGENT = "forge-pr-review"

_PR_PATH_RE = re.compile(
    r"^(?P<prefix>(?:/[^/]+)*?)/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pulls?/(?P<num>\d+)(?:/.*)?$"
)
_SCP_LIKE_RE = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")


class PrSourceError(Exception):
    """PR 參照或 remote 無法解析。"""


class PrMetadataError(Exception):
    """讀取 PR metadata 失敗（網路、權限或回應格式）。

    ``cause`` 是機器可讀的原因代碼（見 :func:`explain_http_error`）；``server_message`` 是伺服器在
    錯誤回應裡附的說明（已截短並壓成單行，屬於外部資料）。``outcome`` 只有寫入的請求要看：
    確定沒有做（``not_sent``），還是送到了、不知道有沒有做（``unsure``，見 ``pr_outcome``）。
    """

    def __init__(
        self, message: str, *, status: Optional[int] = None, cause: str = "", server_message: str = "",
        outcome: str = outcomes.NOT_SENT,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.cause = cause
        self.server_message = server_message
        self.outcome = outcome


@dataclass
class PrRef:
    """使用者指定的 PR。只給編號時，主機與 repo 由 git remote 補齊。"""

    number: int
    base_url: Optional[str] = None
    owner: Optional[str] = None
    repo: Optional[str] = None


@dataclass
class RemoteInfo:
    """解析後的 git remote。``web_base`` 是推得的網站根網址，SSH remote 只能用猜的。"""

    name: str
    host: str
    owner: str
    repo: str
    web_base: Optional[str]
    web_base_guessed: bool


def parse_pr_ref(text: str) -> PrRef:
    """解析 ``128``、``#128`` 或 PR 網址（``…/owner/repo/pulls/128``）。"""
    raw = text.strip()
    match = re.fullmatch(r"#?(\d+)", raw)
    if match:
        return PrRef(number=int(match.group(1)))

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        path_match = _PR_PATH_RE.match(parsed.path)
        if path_match:
            netloc = parsed.hostname
            if parsed.port:
                netloc = f"{netloc}:{parsed.port}"
            return PrRef(
                number=int(path_match.group("num")),
                base_url=f"{parsed.scheme}://{netloc}{path_match.group('prefix')}",
                owner=path_match.group("owner"),
                repo=path_match.group("repo"),
            )
    raise PrSourceError(
        f"看不懂這個 PR 參照：{text!r}。請給 PR 編號（128）或 PR 網址（…/owner/repo/pulls/128）。"
    )


def parse_remote_url(name: str, url: str) -> Optional[RemoteInfo]:
    """解析 git remote URL。認不出 owner/repo 時回傳 ``None``。"""
    raw = url.strip()
    host: Optional[str] = None
    path = ""
    web_base: Optional[str] = None
    guessed = True
    http_prefix_base: Optional[str] = None

    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname
        path = parsed.path
        if parsed.scheme in ("http", "https") and host:
            netloc = f"{host}:{parsed.port}" if parsed.port else host
            http_prefix_base = f"{parsed.scheme}://{netloc}"
            guessed = False
    else:
        scp_match = _SCP_LIKE_RE.match(raw)
        if scp_match:
            host = scp_match.group("host")
            path = scp_match.group("path")

    if not host:
        return None

    segments = [seg for seg in path.strip("/").split("/") if seg]
    if segments and segments[-1].endswith(".git"):
        segments[-1] = segments[-1][: -len(".git")]
    if len(segments) < 2 or not segments[-1]:
        return None

    owner, repo = segments[-2], segments[-1]
    if http_prefix_base is not None:
        prefix = "/".join(segments[:-2])
        web_base = f"{http_prefix_base}/{prefix}" if prefix else http_prefix_base
    else:
        web_base = f"https://{host}"

    return RemoteInfo(
        name=name,
        host=host.lower(),
        owner=owner,
        repo=repo,
        web_base=web_base,
        web_base_guessed=guessed,
    )


def select_remote(
    pr: PrRef, remotes: Dict[str, str], preferred: Optional[str] = None
) -> RemoteInfo:
    """挑出這個 PR 所屬的 remote。

    PR 網址帶有 owner/repo 時，以它比對 remote；只有編號時用 ``preferred``
    （預設 ``origin``），repo 只有一個 remote 時直接用那一個。
    """
    parsed: List[RemoteInfo] = []
    for name, url in remotes.items():
        info = parse_remote_url(name, url)
        if info:
            parsed.append(info)
    if not parsed:
        raise PrSourceError("這個 repo 沒有可辨識的 git remote。")

    if preferred:
        for info in parsed:
            if info.name == preferred:
                return info
        raise PrSourceError(f"找不到名為 {preferred!r} 的 remote。")

    if pr.owner and pr.repo:
        wanted = (pr.owner.lower(), pr.repo.lower())
        matches = [r for r in parsed if (r.owner.lower(), r.repo.lower()) == wanted]
        if not matches:
            known = "、".join(f"{r.name}（{r.owner}/{r.repo}）" for r in parsed)
            raise PrSourceError(
                f"PR 網址指向 {pr.owner}/{pr.repo}，但目前的 repo 沒有對應的 remote（現有：{known}）。"
                "請切到那個專案的資料夾再執行。"
            )
        for info in matches:
            if info.name == "origin":
                return info
        return matches[0]

    for info in parsed:
        if info.name == "origin":
            return info
    if len(parsed) == 1:
        return parsed[0]
    names = "、".join(r.name for r in parsed)
    raise PrSourceError(f"有多個 remote（{names}）且沒有 origin，請用 --remote 指定。")


def url_origin(url: Optional[str]) -> Optional[Tuple[str, str, int]]:
    """回傳網址的來源 ``(scheme, 主機, port)``；不是 http(s) 網址時回傳 ``None``。"""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return (parsed.scheme, parsed.hostname.lower(), port or (443 if parsed.scheme == "https" else 80))


@dataclass
class TokenStore:
    """設定檔與 secret store 的查詢介面（實作在 ``pr_config.py``；這個模組本身不讀任何檔案）。"""

    host_for_origin: Callable[[Optional[Tuple[str, str, int]]], Optional[str]]
    host_for_ssh: Callable[[str], Optional[str]]
    read_token: Callable[[str], Optional[str]]


@dataclass
class ApiAccess:
    """讀取 PR metadata 時要用的 API 網址，以及是否可以附上 token。

    ``source`` 是 API 網址的來源，``token_source`` 是 token 的來源（``"store"``、``"env"`` 或空字串）。
    """

    base_url: Optional[str]
    token: Optional[str]
    notes: List[str] = field(default_factory=list)
    source: str = ""
    token_source: str = ""


def resolve_api_access(
    pr: PrRef,
    remote: RemoteInfo,
    declared_base: Optional[str],
    token: Optional[str],
    store: Optional[TokenStore] = None,
) -> ApiAccess:
    """決定 API 網址，並判斷哪一個 token 可以送出。

    API 網址依序取自：貼上的 PR 網址、HTTP(S) remote、設定檔裡這個 SSH 主機對應的網址、
    ``declared_base``（``GITEA_BASE_URL``）、由 SSH 主機猜出的網址。

    token 只在來源與 API 網址完全相同時才附上：環境變數的 ``token`` 以 ``declared_base`` 為準，
    ``store`` 裡的 token 以存入時指定的網址為準。兩者都符合時用環境變數的（明確指定的覆寫）。
    """
    notes: List[str] = []
    declared = declared_base.strip().rstrip("/") if declared_base else None
    if declared and url_origin(declared) is None:
        notes.append("GITEA_BASE_URL 不是合法的 http(s) 網址，已忽略。")
        declared = None

    if pr.base_url:
        base, source = pr.base_url, "pr_url"
    elif remote.web_base and not remote.web_base_guessed:
        base, source = remote.web_base, "remote"
    else:
        mapped = store.host_for_ssh(remote.host) if store else None
        if mapped:
            base, source = mapped, "config"
        elif declared:
            base, source = declared, "GITEA_BASE_URL"
        else:
            base, source = remote.web_base, "guessed_from_ssh_host"

    base_origin = url_origin(base)
    if pr.base_url and not remote.web_base_guessed and base_origin and base_origin[1] != remote.host:
        notes.append(f"PR 網址的主機（{base_origin[1]}）與 git remote 的主機（{remote.host}）不同，請確認網址沒有貼錯。")

    send: Optional[str] = None
    token_source = ""
    declared_origin = url_origin(declared)
    if token and declared_origin is not None and base_origin == declared_origin:
        send, token_source = token, "env"
    elif store is not None:
        stored_host = store.host_for_origin(base_origin)
        if stored_host:
            stored = store.read_token(stored_host)
            if stored:
                send, token_source = stored, "store"
            else:
                notes.append(f"設定檔列了 {stored_host}，但找不到它的 token；請重新執行 set-token。")

    if send is None and token:
        if declared_origin is None:
            notes.append(
                "環境裡有 GITEA_TOKEN，但沒有用 GITEA_BASE_URL 指明它屬於哪一台 Gitea，所以沒有送出 token。"
                "建議改用 set-token 把 token 存給指定的主機，並把這個環境變數從 shell 設定檔移除。"
            )
        else:
            target = base_origin[1] if base_origin else "（未知）"
            notes.append(f"沒有送出 token：這個 PR 在 {target}，而環境變數裡的 token 屬於 {declared_origin[1]}。")
    return ApiAccess(base_url=base, token=send, notes=notes, source=source, token_source=token_source)


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒絕轉址到不同來源（主機、port 或 https 降成 http），避免 Authorization 標頭外流。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if url_origin(req.full_url) != url_origin(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _normalize_metadata(data: Dict[str, Any]) -> Dict[str, Any]:
    base = data.get("base") or {}
    head = data.get("head") or {}
    user = data.get("user") or {}
    mergeable, draft = data.get("mergeable"), data.get("draft")
    return {
        "title": data.get("title") or "",
        "body": data.get("body") or "",
        "url": data.get("html_url") or "",
        "state": data.get("state") or "",
        "merged": bool(data.get("merged")),
        "author": user.get("login") or "",
        "base_ref": base.get("ref") or "",
        "base_sha": base.get("sha") or "",
        "head_ref": head.get("ref") or "",
        "head_sha": head.get("sha") or "",
        # 分支所在的 repo（從 fork 開的 PR 不是目標 repo）；合併後確認分支有沒有刪掉時要用
        "head_repo": (head.get("repo") or {}).get("full_name") or "",
        "merge_base": data.get("merge_base") or "",
        "updated_at": data.get("updated_at") or "",
        # mergeable 兩個版本都有：false 代表有衝突、Gitea 還在檢查，或標著進行中（modules/structs/pull.go、
        # models/issues/pull.go 的 Mergeable）。draft 只有新版有，1.19 的回應沒有這一欄，那時是 None。
        "mergeable": mergeable if isinstance(mergeable, bool) else None,
        "draft": draft if isinstance(draft, bool) else None,
        # 被請求 review 的團隊：1.23 起單一個 PR 的回應才有（清單的回應不會填）；更舊的版本沒有這一欄，是 None
        "requested_teams": _team_list(data) if "requested_reviewers_teams" in data else None,
    }


_MAX_ERROR_BODY = 8192
_MAX_SERVER_MESSAGE = 200


def explain_http_error(
    status: int, message: str, is_json: bool, token_sent: bool, writing: bool = False
) -> Tuple[str, str]:
    """把 API 的錯誤回應翻成 ``(原因代碼, 給使用者的說明)``。

    比對的字串取自 Gitea 的 ``routers/api/v1/api.go``（1.19 到目前的 main）。同樣是 403，原因可能是
    沒有登入、token 的權限範圍不夠、token 只能讀公開的 repo，或帳號沒有這個 repo 的讀取權限，
    要做的事完全不同，所以不能只回報狀態碼。
    """
    lowered = message.lower()
    if status in (401, 403):
        if "required scope" in lowered:
            if writing:
                return "token_scope", (
                    "token 的權限範圍不夠：送出 review 需要 repository 的「讀寫」權限（write:repository），"
                    "請重新產生 token 並勾選它"
                )
            return "token_scope", (
                "token 的權限範圍不夠：讀取 PR 需要 repository 的「讀取」權限（read:repository），"
                "請重新產生 token 並勾選它"
            )
        if "limited to public" in lowered:
            return "token_public_only", "這個 token 被限制成只能讀公開的 repo（public only），讀不到私有 repo 的 PR"
        if "read permission" in lowered or "permission to read" in lowered:
            return "no_repo_access", "token 所屬的帳號沒有讀取這個 repo 的權限"
        if not is_json:
            return "blocked", "回應不是 Gitea API 的格式，請求可能在到達 Gitea 之前就被 proxy、SSO 或防火牆擋下"
        if not token_sent:
            return "login_required", "這台 Gitea 要登入才能使用 API，而這次的請求沒有帶 token（在 review 頁面最上方的「連接 Gitea」貼上 token，或用 set-token 存入）"
        if status == 401 or "signed in" in lowered or "token" in lowered:
            return "token_rejected", "帶了 token 但沒有被接受：token 可能已撤銷、過期或貼錯"
        return "forbidden", "伺服器拒絕了這個請求"
    if status == 404:
        if token_sent:
            return "not_found", "找不到這個 PR，或 token 所屬的帳號看不到這個 repo"
        return "not_found", "找不到這個 PR；私有的 repo 在沒有帶 token 時也會回 404"
    if status == 422:
        # 送出 review 時 Gitea 的幾條規則（preparePullReviewType，1.19 到目前的 main 都一樣）
        if "approve your own pull" in lowered:
            return "own_pull", "不能核准自己開的 PR，請改選「只留言」"
        if "reject your own pull" in lowered:
            return "own_pull", "不能對自己開的 PR 要求修改，請改選「只留言」"
        # 1.22 起（services/pull/review.go 的 ErrSubmitReviewOnClosedPR）
        if "closed or merged pr" in lowered:
            return "closed_pull", "已關閉或已合併的 PR 不能核准或要求修改，請改選「只留言」"
        if "requires a body or a comment" in lowered:
            return "nothing_to_send", "沒有可以送出的內容：至少要有一則留言或一段整體說明"
        if "requires a body" in lowered:
            return "body_required", "「要求修改」一定要寫整體說明"
        return "rejected", "Gitea 不接受這次送出的內容"
    return "server_error", "伺服器回應錯誤"


def _server_message(exc: urllib.error.HTTPError, token: Optional[str]) -> Tuple[str, bool]:
    """取出錯誤回應裡的說明（Gitea 的格式是 ``{"message": …}``）。回傳 ``(說明, 回應是不是 JSON)``。"""
    try:
        text = exc.read(_MAX_ERROR_BODY).decode("utf-8", "replace")
        payload = json.loads(text)
    except Exception:  # noqa: BLE001 - 讀不到或不是 JSON 都只代表「沒有說明」
        return "", False
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, str):
        return "", True
    message = " ".join(message.split())
    if token:
        message = message.replace(token, "***")
    return message[:_MAX_SERVER_MESSAGE], True


def _api_get(url: str, token: Optional[str], timeout: float) -> Any:
    """對 Gitea API 發一個唯讀的 GET，回傳解析後的 JSON；失敗時丟出帶原因的 :class:`PrMetadataError`。"""
    return _api_request(url, token, timeout)


def _api_request(url: str, token: Optional[str], timeout: float, payload: Optional[Dict[str, Any]] = None) -> Any:
    """對 Gitea API 發一個請求：沒有 ``payload`` 時是 GET，有的話以 JSON 內容 POST。"""
    return _api_call(url, token, timeout, payload)[1]


def _api_call(
    url: str, token: Optional[str], timeout: float, payload: Optional[Dict[str, Any]] = None
) -> Tuple[int, Any]:
    """和 :func:`_api_request` 一樣，另外回傳 HTTP 狀態碼（合併要分辨 200 合併了與 201 排進佇列）。

    錯誤回應一律丟出 :class:`PrMetadataError`；``status`` 是 None 代表沒有拿到回應（連不上、逾時）。
    """
    host = urllib.parse.urlsplit(url).hostname
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST" if payload is not None else "GET")
    if token:
        request.add_header("Authorization", f"token {token}")

    opener = urllib.request.build_opener(_SameOriginRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        try:
            if exc.code in (301, 302, 303, 307, 308):
                target = url_origin(exc.headers.get("Location") if exc.headers else None)
                where = f"{target[0]}://{target[1]}" if target else "別的網址"
                raise PrMetadataError(
                    f"HTTP {exc.code}：伺服器把請求轉到 {where}（常見於 SSO 登入頁，或 http 轉 https）；"
                    "為了不讓 token 外流，沒有跟過去",
                    status=exc.code, cause="redirected",
                ) from exc
            message, is_json = _server_message(exc, token)
            cause, text = explain_http_error(exc.code, message, is_json, bool(token), writing=payload is not None)
            detail = f"HTTP {exc.code}：{text}"
            if message:
                detail += f"。伺服器的說明：「{message}」"
            raise PrMetadataError(
                detail, status=exc.code, cause=cause, server_message=message, outcome=outcomes.after_failure(exc)
            ) from exc
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        # http.client 的 IncompleteRead、BadStatusLine 不是 OSError：回應讀到一半斷掉也算「沒有拿到回應」
        raise PrMetadataError(f"連不上 {host}：{exc}", cause="unreachable", outcome=outcomes.after_failure(exc)) from exc

    if payload is not None and not body.strip():
        return status, None  # 寫入成功但沒有內容（例如解決討論回的是 204、合併回的是空的 200）
    try:
        return status, json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise PrMetadataError(
            f"{host} 回應的不是 JSON（可能被 SSO 登入頁或 proxy 攔截，或這個網址不是 Gitea）",
            status=status, cause="blocked", outcome=outcomes.UNSURE,
        ) from exc


def fetch_pr_metadata(
    base_url: str,
    owner: str,
    repo: str,
    number: int,
    token: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """向 Gitea 讀取單一 PR 的 metadata（``GET /api/v1/repos/{owner}/{repo}/pulls/{index}``）。"""
    url = "{base}/api/v1/repos/{owner}/{repo}/pulls/{number}".format(
        base=base_url.rstrip("/"),
        owner=urllib.parse.quote(owner, safe=""),
        repo=urllib.parse.quote(repo, safe=""),
        number=int(number),
    )
    payload = _api_get(url, token, timeout)
    if not isinstance(payload, dict) or "head" not in payload:
        raise PrMetadataError(
            "回應不是預期的 PR 格式（這台主機可能不是 Gitea，或 API 路徑不同）", cause="unexpected"
        )
    return _normalize_metadata(payload)


# Gitea 的合併方式與 repo 設定裡「允許這種方式」的欄位（modules/structs/repo.go）。
# 順序照 Gitea 網頁上的選單；fast-forward-only 只有新版有，1.19 的回應沒有這一欄，就當成不允許。
MERGE_STYLES = (
    ("merge", "allow_merge_commits"),
    ("rebase", "allow_rebase"),
    ("rebase-merge", "allow_rebase_explicit"),
    ("squash", "allow_squash_merge"),
    ("fast-forward-only", "allow_fast_forward_only_merge"),
)


def fetch_repo_info(
    base_url: str, owner: str, repo: str, token: Optional[str] = None, timeout: float = 15.0
) -> Dict[str, Any]:
    """讀取 repo 的設定（``GET /api/v1/repos/{owner}/{repo}``，需要 repository 的讀取權限）。

    回傳目前的身分能不能 push（``can_push``，取自 ``permissions.push``；沒帶 token 時沒有這一欄，就是 False）、
    repo 是不是封存了、允許的合併方式（``merge_styles``，照 :data:`MERGE_STYLES` 的順序）、
    預設的合併方式，以及「合併後刪除分支」的預設值。
    """
    payload = _api_get(_repo_api(base_url, owner, repo), token, timeout)
    if not isinstance(payload, dict) or "full_name" not in payload:
        raise PrMetadataError("回應不是預期的 repo 格式（這台主機可能不是 Gitea）", cause="unexpected")
    permissions = payload.get("permissions") if isinstance(payload.get("permissions"), dict) else {}
    default_style = payload.get("default_merge_style")
    return {
        "full_name": payload["full_name"],
        "archived": payload.get("archived") is True,
        "can_push": permissions.get("push") is True,
        "merge_styles": [style for style, field in MERGE_STYLES if payload.get(field) is True],
        "default_merge_style": default_style if isinstance(default_style, str) else "",
        "default_delete_branch": payload.get("default_delete_branch_after_merge") is True,
    }


def check_repo_access(
    base_url: str, owner: str, repo: str, token: Optional[str] = None, timeout: float = 15.0
) -> None:
    """確認目前的身分讀得到這個 repo（``GET /api/v1/repos/{owner}/{repo}``，需要 repository 的讀取權限）。"""
    fetch_repo_info(base_url, owner, repo, token, timeout)


def fetch_server_version(base_url: str, token: Optional[str] = None, timeout: float = 15.0) -> str:
    """讀取 Gitea 的版本（``GET /api/v1/version``），用來分辨「連不上 API」與「只有這個 PR 讀不到」。"""
    payload = _api_get(f"{base_url.rstrip('/')}/api/v1/version", token, timeout)
    version = payload.get("version") if isinstance(payload, dict) else None
    if not isinstance(version, str) or not version:
        raise PrMetadataError("回應裡沒有版本資訊（這台主機可能不是 Gitea）", cause="unexpected")
    return version[:40]


# 「解決討論」的 API（POST …/pulls/comments/{id}/resolve）從 Gitea 1.26 才有；
# 依 routers/api/v1/api.go：release/v1.25 沒有，release/v1.26 與 main 有。
_RESOLVE_MIN_VERSION = (1, 26)


def gitea_version(version: str) -> Optional[Tuple[int, int]]:
    """把 ``/api/v1/version`` 回報的字串轉成 ``(主版號, 次版號)``；認不出來時回傳 None。

    Forgejo 回報的是自己的版號加上相容的 Gitea 版號（例如 ``11.0.3+gitea-1.22.0``），以後者為準，
    不然會把 Forgejo 11 當成比 Gitea 1.26 新。
    """
    match = re.search(r"gitea-(\d+)\.(\d+)", version) or re.match(r"v?(\d+)\.(\d+)", version.strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def supports_resolve(version: str) -> Optional[bool]:
    """這個版本的 Gitea 能不能用 API 解決／重新開啟一串 review 討論。

    認不出版本（沒讀到，或不是版號的字串）時回傳 None：那是「不知道」，不是「不支援」，
    頁面在這種時候不顯示按鈕，也不說版本不夠。
    """
    parsed = gitea_version(version)
    return None if parsed is None else parsed >= _RESOLVE_MIN_VERSION


# 回覆一則 review 留言的 API（POST …/pulls/{index}/comments/{id}/replies）從 Gitea 1.27 才有：
# 依 routers/api/v1/api.go，release/v1.26 沒有、release/v1.27 有。回覆掛在被回覆那一則的 review 底下，
# 對話頁面也會接在原本那一串裡；1.26 以前只能在同一行另外留一則（變成新的一份 review）。
_REPLY_MIN_VERSION = (1, 27)


def supports_reply_api(version: str) -> bool:
    """這個版本的 Gitea 有沒有回覆留言的 API。認不出版本時當成沒有（照 1.26 的做法在同一行留言，一定送得出去）。"""
    parsed = gitea_version(version)
    return parsed is not None and parsed >= _REPLY_MIN_VERSION


# 對已關閉或已合併的 PR「核准」或「要求修改」：1.22 起被拒絕（services/pull/review.go 的 ErrSubmitReviewOnClosedPR，
# API 回 422）；release/v1.19～v1.21 沒有這個檢查，照樣收下。「只留言」在每個版本都可以。
_CLOSED_VERDICT_BLOCKED_SINCE = (1, 22)


def rejects_verdict_on_closed(version: str) -> Optional[bool]:
    """這個版本的 Gitea 會不會拒絕對已關閉的 PR 核准或要求修改；認不出版本時回傳 None（不知道）。"""
    parsed = gitea_version(version)
    return None if parsed is None else parsed >= _CLOSED_VERDICT_BLOCKED_SINCE


# --------------------------------------------------------------------------- review 的讀取與送出

REVIEW_EVENTS = ("COMMENT", "APPROVED", "REQUEST_CHANGES")
_PAGE_SIZE = 50
_MAX_PAGES = 20


def _repo_api(base_url: str, owner: str, repo: str) -> str:
    return "{base}/api/v1/repos/{owner}/{repo}".format(
        base=base_url.rstrip("/"),
        owner=urllib.parse.quote(owner, safe=""),
        repo=urllib.parse.quote(repo, safe=""),
    )


def _listed(answer: Any) -> List[Any]:
    """清單端點的回應。空的清單有的版本回 ``null``；其他不是清單的看不懂，不能當成「沒有」。"""
    if answer is None or isinstance(answer, list):
        return answer or []
    raise PrMetadataError("回應的格式不是清單", cause="unexpected")


def _paged(url: str, token: Optional[str], timeout: float, *, until_empty: bool = False) -> List[Dict[str, Any]]:
    """讀一個分頁的清單端點；筆數多到超過上限時只有前面的（要知道有沒有讀完，用 :func:`_all_pages`）。"""
    return _all_pages(url, token, timeout, until_empty=until_empty)[0]


def _all_pages(url: str, token: Optional[str], timeout: float, *, until_empty: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
    """讀完一個分頁的清單端點，回傳（每一筆、有沒有讀完）。

    同一個 ``id`` 再出現就略過；一整頁都是讀過的（伺服器不理 ``page`` 參數）就停，不會重複讀到上限。
    ``until_empty``：讀到空頁為止，不因為一頁不到 ``limit`` 筆就停。review 清單要用它：伺服器可能把一頁的筆數
    壓得比 ``limit`` 低，也會在分頁之後才濾掉別人還沒送出的 review，所以一頁不滿不代表沒有下一頁。
    """
    items: List[Dict[str, Any]] = []
    seen: set = set()
    for page in range(1, _MAX_PAGES + 1):
        separator = "&" if "?" in url else "?"
        chunk = _listed(_api_get(f"{url}{separator}limit={_PAGE_SIZE}&page={page}", token, timeout))
        if not chunk:
            return items, True
        fresh = 0
        for item in chunk:
            if not isinstance(item, dict):
                continue
            key = item.get("id")
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            items.append(item)
            fresh += 1
        if not fresh or (not until_empty and len(chunk) < _PAGE_SIZE):
            return items, True
    return items, False


def fetch_current_user(base_url: str, token: str, timeout: float = 15.0) -> str:
    """回傳 token 所屬帳號的登入名稱（``GET /api/v1/user``，需要 user 的讀取權限）。"""
    payload = _api_get(f"{base_url.rstrip('/')}/api/v1/user", token, timeout)
    login = payload.get("login") if isinstance(payload, dict) else None
    if not isinstance(login, str) or not login:
        raise PrMetadataError("回應裡沒有帳號名稱", cause="unexpected")
    return login


def fetch_reviews(
    base_url: str, owner: str, repo: str, number: int, token: Optional[str] = None, timeout: float = 15.0
) -> Dict[str, Any]:
    """讀取這個 PR 上既有的 review 與行內留言。

    回傳 ``{"reviews": [...], "comments": [...], "complete": 有沒有整份讀完}``。留言的 ``line`` 是它留下當時的行號：
    Gitea 的 ``position`` 是新檔行號、``original_position`` 是舊檔行號（留在被刪除的行上）。

    - review 清單讀到空頁為止（見 :func:`_paged` 的 ``until_empty``）。
    - 一份 review 的留言（``…/reviews/{id}/comments``）**不分頁**：``page``、``limit`` 會被忽略、每次都回整份，
      所以每份 review 只讀一次；留言再用 id 去重複。這支 API 也會回傳已經過期的留言、跨行的順序不固定，
      怎麼分串由 review 服務決定（``pr_server`` 的 ``thread_roots``）。
    """
    root = f"{_repo_api(base_url, owner, repo)}/pulls/{int(number)}/reviews"
    reviews: List[Dict[str, Any]] = []
    comments: List[Dict[str, Any]] = []
    seen_comments: set = set()
    listed_reviews, complete = _all_pages(root, token, timeout, until_empty=True)
    for raw in listed_reviews:
        review_id = raw.get("id")
        user = (raw.get("user") or {}).get("login") or ""
        state = raw.get("state") or ""
        if not isinstance(review_id, int) or state == "PENDING":
            continue
        reviews.append(
            {
                "id": review_id,
                "user": user,
                "state": state,
                "body": raw.get("body") or "",
                "commit_id": raw.get("commit_id") or "",
                "stale": bool(raw.get("stale")),
                "dismissed": bool(raw.get("dismissed")),
                "submitted_at": raw.get("submitted_at") or "",
                "url": raw.get("html_url") or "",
            }
        )
        if not raw.get("comments_count", 1):
            continue
        for item in _listed(_api_get(f"{root}/{review_id}/comments", token, timeout)):
            if not isinstance(item, dict) or item.get("id") in seen_comments:
                continue
            seen_comments.add(item.get("id"))
            old_line = item.get("original_position") or 0
            new_line = item.get("position") or 0
            comments.append(
                {
                    "id": item.get("id"),
                    "review_id": review_id,
                    "user": (item.get("user") or {}).get("login") or user,
                    "body": item.get("body") or "",
                    "path": item.get("path") or "",
                    "side": "old" if old_line and not new_line else "new",
                    "line": (old_line if old_line and not new_line else new_line) or None,
                    "commit_id": item.get("commit_id") or "",
                    "diff_hunk": item.get("diff_hunk") or "",
                    "resolved": bool(item.get("resolver")),
                    "created_at": item.get("created_at") or "",
                    "url": item.get("html_url") or "",
                }
            )
    return {"reviews": reviews, "comments": comments, "complete": complete}


def list_open_pulls(
    base_url: str, owner: str, repo: str, token: Optional[str] = None, timeout: float = 15.0
) -> List[Dict[str, Any]]:
    """列出這個 repo 還開著的 PR（``GET …/pulls?state=open``），最近更新的排前面。

    ``requested_reviewers`` 是被請求 review 的帳號清單；Gitea 1.19 的回應沒有這一欄，那時是 None，
    代表「這台 Gitea 不提供這項資訊」，和「沒有人被請求」（空清單）不同。
    """
    pulls: List[Dict[str, Any]] = []
    for raw in _paged(f"{_repo_api(base_url, owner, repo)}/pulls?state=open&sort=recentupdate", token, timeout):
        if not isinstance(raw.get("number"), int):
            continue
        requested = raw.get("requested_reviewers") if "requested_reviewers" in raw else None
        draft = raw.get("draft")
        pulls.append(
            {
                "number": raw["number"],
                "title": raw.get("title") or "",
                "author": (raw.get("user") or {}).get("login") or "",
                "url": raw.get("html_url") or "",
                "head_sha": (raw.get("head") or {}).get("sha") or "",
                "base_ref": (raw.get("base") or {}).get("ref") or "",
                # 1.22 起才有 draft（modules/structs/pull.go）；更舊的回應沒有這一欄，是 None（不知道），不是「不是草稿」
                "draft": draft if isinstance(draft, bool) else None,
                "updated_at": raw.get("updated_at") or "",
                "requested_reviewers": (
                    None if requested is None
                    else [user.get("login") or "" for user in requested or [] if isinstance(user, dict)]
                ),
                # 1.23 起才有這一欄；但清單這條路徑（services/convert/pull.go 的 ToAPIPullRequests）不會把團隊填進去，
                # 實際上一直是空的。有這一欄只代表這台 Gitea 支援請團隊 review，要讀單一個 PR 才知道請了哪些團隊
                "requested_teams": _team_list(raw) if "requested_reviewers_teams" in raw else None,
            }
        )
    return pulls


def _team_list(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
    """PR 回應裡被請求 review 的團隊：``[{"id", "name"}]``。"""
    return [
        {"id": team["id"], "name": team.get("name") or ""}
        for team in raw.get("requested_reviewers_teams") or []
        if isinstance(team, dict) and isinstance(team.get("id"), int)
    ]


def fetch_my_teams(base_url: str, token: str, timeout: float = 15.0) -> List[Dict[str, Any]]:
    """token 所屬帳號所在的團隊（``GET /api/v1/user/teams``）：``[{"id", "name", "org"}]``。

    這支 API 放在 ``/user`` 底下，只要 user 的讀取權限（routers/api/v1/api.go，release/v1.23 到 main 都一樣），
    review 頁面請使用者產生的 token 本來就有。``org`` 是團隊所屬的組織（小寫比對用）。
    """
    teams: List[Dict[str, Any]] = []
    for raw in _paged(f"{base_url.rstrip('/')}/api/v1/user/teams", token, timeout):
        if not isinstance(raw.get("id"), int):
            continue
        org = raw.get("organization") if isinstance(raw.get("organization"), dict) else {}
        teams.append({
            "id": raw["id"], "name": raw.get("name") or "",
            "org": str(org.get("username") or org.get("name") or ""),
        })
    return teams


def set_comment_resolved(
    base_url: str, owner: str, repo: str, comment_id: int, token: str, resolved: bool, timeout: float = 30.0
) -> None:
    """把一則 review 留言所在的討論標成已解決，或重新開啟（``POST …/pulls/comments/{id}/resolve|unresolve``）。

    Gitea 1.26 以上才有這個 API；能不能操作由 Gitea 判斷（PR 的作者，或對這個 repo 有寫入權限的人）。
    """
    action = "resolve" if resolved else "unresolve"
    url = f"{_repo_api(base_url, owner, repo)}/pulls/comments/{int(comment_id)}/{action}"
    try:
        _api_request(url, token, timeout, {})
    except PrMetadataError as exc:
        if exc.status in (404, 405):
            raise PrMetadataError(
                "這台 Gitea 還不能從這裡解決討論（需要 1.26 以上），或這則留言已經不在了；請到 Gitea 上操作",
                status=exc.status, cause="unsupported",
            ) from exc
        if exc.status == 403 and exc.cause != "token_scope":
            raise PrMetadataError(
                "這個帳號不能解決這串討論：要是 PR 的作者，或對這個專案有寫入權限",
                status=403, cause="forbidden",
            ) from exc
        raise


def reply_to_comment(
    base_url: str, owner: str, repo: str, number: int, comment_id: int, token: str, body: str, timeout: float = 30.0
) -> Dict[str, Any]:
    """回覆一則 review 留言（``POST …/pulls/{index}/comments/{id}/replies``，內容 ``{"body"}``，成功回 201）。

    Gitea 1.27 以上才有（見 :func:`supports_reply_api`）。回覆掛在被回覆那一則所屬的 review 底下，
    所以在 Gitea 的檔案變更頁面與對話頁面都接在原本那一串裡。一則一個請求。
    """
    url = f"{_repo_api(base_url, owner, repo)}/pulls/{int(number)}/comments/{int(comment_id)}/replies"
    try:
        result = _api_request(url, token, timeout, {"body": body})
    except PrMetadataError as exc:
        if exc.status in (404, 405):
            raise PrMetadataError(
                "被回覆的那一則留言已經不在了，或這台 Gitea 不能用回覆的方式送出",
                status=exc.status, cause="unsupported",
            ) from exc
        raise
    if not isinstance(result, dict):
        return {"id": None, "url": ""}
    return {"id": result.get("id"), "url": result.get("html_url") or ""}


def create_review(
    base_url: str,
    owner: str,
    repo: str,
    number: int,
    token: str,
    event: str,
    body: str,
    commit_id: str,
    comments: List[Dict[str, Any]],
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """送出一份 review（``POST …/pulls/{index}/reviews``）。

    本模組會寫入 Gitea 的函式只有四個：這一個、:func:`reply_to_comment`、:func:`set_comment_resolved`，以及 :func:`merge_pull`。

    ``comments`` 的每一項是 ``{"path", "body", "side", "line"}``；Gitea 的行內留言只能掛在單一行上。
    """
    if event not in REVIEW_EVENTS:
        raise PrMetadataError(f"不支援的 review 類型：{event!r}", cause="invalid")
    payload = {
        "event": event,
        "body": body,
        "commit_id": commit_id,
        "comments": [
            {
                "path": item["path"],
                "body": item["body"],
                "new_position": int(item["line"]) if item.get("side") != "old" else 0,
                "old_position": int(item["line"]) if item.get("side") == "old" else 0,
            }
            for item in comments
        ],
    }
    result = _api_request(f"{_repo_api(base_url, owner, repo)}/pulls/{int(number)}/reviews", token, timeout, payload)
    if not isinstance(result, dict) or "id" not in result:
        raise PrMetadataError("送出後的回應不是預期的 review 格式", status=200, cause="unexpected", outcome=outcomes.UNSURE)
    return {"id": result["id"], "state": result.get("state") or event, "url": result.get("html_url") or ""}


# --------------------------------------------------------------------------- 合併

# 合併方式的名稱只能是這幾個（services/forms/repo_form.go 的 MergePullRequestForm；manually-merged 不從這裡做）
MERGE_STYLE_NAMES = tuple(style for style, _ in MERGE_STYLES)
# 合併要在 Gitea 那邊建一個暫存的 clone、合併再推回去，大的 repo 要比較久
MERGE_TIMEOUT = 120.0
# 不知道有沒有合併時的說法（沒有收到回應、代理等不及、合併之後讀不到 PR）
MERGE_UNKNOWN = "還確認不到有沒有合併，請稍後到 Gitea 查看"
# 檢查（CI）的合併狀態：只分成頁面要顯示的三種加「有警告」；其他值（含沒有任何檢查）不顯示
_CHECK_STATES = {
    "success": "success", "failure": "failure", "error": "failure",
    "pending": "pending", "running": "pending", "warning": "warning",
}


def fetch_check_state(
    base_url: str, owner: str, repo: str, sha: str, token: Optional[str] = None, timeout: float = 15.0
) -> str:
    """這個 commit 的檢查（CI）結果（``GET …/commits/{sha}/status``）：``success``、``failure``、``pending``、``warning``。

    沒有任何檢查、或狀態是頁面不顯示的值時回傳空字串。讀不到時丟出 :class:`PrMetadataError`，
    由呼叫端當成「不顯示」：新版可能要另一種 token 權限，不要因此請使用者重新產生 token。
    """
    payload = _api_get(f"{_repo_api(base_url, owner, repo)}/commits/{urllib.parse.quote(sha, safe='')}/status", token, timeout)
    if not isinstance(payload, dict):
        return ""
    state = payload.get("state")
    if not isinstance(state, str) or payload.get("total_count") == 0:
        return ""
    return _CHECK_STATES.get(state.lower(), "")


def branch_exists(
    base_url: str, full_name: str, branch: str, token: Optional[str] = None, timeout: float = 15.0
) -> Optional[bool]:
    """``full_name``（``owner/repo``）裡還有沒有這個分支（``GET …/branches/{branch}``）。

    合併後確認「合併後刪除分支」有沒有真的刪掉：1.19 在別的 PR 也用這個分支時會照回 200 但不刪，
    新版則是刪不掉也照回 200。回傳 True 還在、False 不在了、None 確認不了。

    分支回 404 時，要先確認讀得到那個 repo 才算「不在了」：從讀不到的 fork 開的 PR，分支與 repo 都會回 404，
    那是「確認不了」，不是「刪掉了」。
    """
    owner, _, name = full_name.partition("/")
    if not owner or not name or not branch:
        return None
    url = f"{_repo_api(base_url, owner, name)}/branches/{urllib.parse.quote(branch, safe='/')}"
    try:
        _api_get(url, token, timeout)
    except PrMetadataError as exc:
        if exc.status != 404:
            return None
        try:
            fetch_repo_info(base_url, owner, name, token, timeout)
        except PrMetadataError:
            return None
        return False
    return True


def explain_merge_refusal(status: int, message: str, cause: str = "") -> Tuple[str, str]:
    """把合併 API 的拒絕翻成 ``(原因代碼, 給使用者看的白話)``。

    比對的字串取自 Gitea 的 ``routers/api/v1/repo/pull.go``（release/v1.19 與 main 的 MergePullRequest）。
    回應的 JSON 只有 ``message``，``ctx.Error`` 的第二個參數（例如 1.19 的「PR is not ready to be merged」）不會出現在回應裡。
    """
    lowered = message.lower()
    if status == 405:
        if "user not allowed to merge" in lowered:
            return "no_permission", "你在這個專案沒有合併的權限"
        if "work in progress" in lowered:
            return "work_in_progress", "這個 PR 還標著進行中"
        if "merge style" in lowered:
            return "style_not_allowed", "這個專案不允許這種合併方式"
        if "already merged" in lowered:
            return "already_merged", "這個 PR 已經合併了"
        if not message:
            # 1.19 的「已經合併」回的是空的說明，但沒有說明不一定就是已經合併：呼叫端以重讀的 PR 為準
            return "no_reason", "Gitea 拒絕了這次合併，沒有說明原因，請到 Gitea 查看"
        # 1.19：「not allowed to merge [reason: …]」、「Please try again later」；新版是「Please try again later」或 Gitea 給的說明。
        # 讀得出是哪一個原因時只寫那一個：頁面上同時寫著「檢查（CI）：通過」，再說「或檢查還沒通過」會互相矛盾（2026-12-02 設計審查第 8 則）
        # 原因的字取自 Gitea 的分支保護檢查（services/pull 的 CheckPullBranchProtections）；認不出的不猜，請使用者看原文
        for needle, plain in (
            ("enough approvals", "核准的人數還不夠"),
            ("requested changes", "有人要求修改，還沒有處理"),
            ("official review request", "指定的審查者還沒有看"),
            ("behind the base branch", "分支落後目標分支，要先更新"),
            ("protected file", "改到了受保護的檔案"),
            ("status check", "必要的檢查還沒有通過"),
        ):
            if needle in lowered:
                return "not_ready", f"還不能合併：{plain}"
        if "try again later" in lowered:
            return "not_ready", "Gitea 還在確認能不能合併，請稍後再試一次"
        return "not_ready", "還不能合併：原因請看下面 Gitea 的原文"
    if status == 409:
        if "head out of date" in lowered:
            return "head_moved", "作者在你核准之後推了新的 commit，沒有合併"
        if "push out of date" in lowered:
            return "base_moved", "合併時目標分支剛好有新的變更，沒有合併，可以再試一次"
        if "pushrejected" in lowered:
            return "push_rejected", "Gitea 拒絕了這次推送，可能被伺服器端的檢查擋下"
        # 衝突的回應沒有 message（回的是衝突的細節）
        return "conflict", "和目標分支有衝突，要請作者處理"
    if status == 423:
        return "archived", "這個專案已經封存"
    if status in (401, 403):
        if cause == "token_scope":
            return "token_scope", "token 的權限不夠：合併需要 repository 的「讀寫」權限"
        return "forbidden", "Gitea 拒絕了這個請求"
    if status == 404:
        # 1.19 對已關閉的 PR、封存的專案都回 404
        return "not_found", "Gitea 找不到可以合併的 PR：可能已經關閉，或專案已經封存"
    if status == 422:
        return "rejected", "Gitea 不接受這次合併的內容"
    return "server_error", "Gitea 回應錯誤，沒有完成合併"


def merge_pull(
    base_url: str,
    owner: str,
    repo: str,
    number: int,
    token: str,
    style: str,
    head_commit_id: str,
    delete_branch: bool,
    timeout: float = MERGE_TIMEOUT,
) -> Dict[str, Any]:
    """合併一個 PR（``POST …/pulls/{index}/merge``）。只有使用者在頁面上按下「合併」時才會被呼叫。

    內容用大寫的 ``Do``：1.19 的欄位沒有 json tag，鍵名就是 ``Do``；新版的 ``UnmarshalJSON`` 同時收 ``do`` 與 ``Do``。
    ``head_commit_id`` 是使用者看過的那一版：作者之後推了新的 commit，Gitea 會回 409 而不合併。
    不送 ``force_merge``、``merge_when_checks_succeed``，也不自訂合併訊息，讓 Gitea 用它的預設訊息。

    回傳 ``{"status", "cause", "plain", "server_message"}``，不因為被拒絕而丟出例外。``cause`` 是 ``no_response``
    （請求送出後沒有拿到回應，``status`` 是 0）或 ``gateway``（代理的錯誤）時，Gitea 可能已經合併了；
    ``unreachable`` 是請求根本沒有送到。**呼叫端不論結果如何，都要重讀一次 PR**，
    以 ``merged`` 為準：1.19 在合併成功、但刪分支失敗時會回 403 或 404。
    """
    if style not in MERGE_STYLE_NAMES:
        raise PrMetadataError(f"不支援的合併方式：{style!r}", cause="invalid")
    payload = {"Do": style, "head_commit_id": head_commit_id, "delete_branch_after_merge": bool(delete_branch)}
    url = f"{_repo_api(base_url, owner, repo)}/pulls/{int(number)}/merge"
    try:
        status, _ = _api_call(url, token, timeout, payload)
    except PrMetadataError as exc:
        if exc.outcome == outcomes.UNSURE and outcomes.still_working(exc.status):
            # 沒有收到回應，或中間的代理等不及：Gitea 可能還在合併，不能說成「沒有合併」
            return {"status": exc.status or 0, "cause": "gateway" if exc.status else "no_response",
                    "plain": MERGE_UNKNOWN, "server_message": exc.server_message}
        if exc.status is None:
            return {"status": 0, "cause": "unreachable", "plain": "連不上 Gitea，沒有合併", "server_message": ""}
        cause, plain = explain_merge_refusal(exc.status, exc.server_message, exc.cause)
        return {"status": exc.status, "cause": cause, "plain": plain, "server_message": exc.server_message}
    # 201：新版的合併佇列收下了，輪到時才會合併
    return {"status": status, "cause": "queued" if status == 201 else "", "plain": "", "server_message": ""}
