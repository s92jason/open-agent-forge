#!/usr/bin/env python3
"""登入 GitHub：讓「回報 bug」可以直接在頁面上公開送出與回覆。登入是選用的，沒登入的人照舊用 GitHub 的表單。

需求來源：2026-12-21 定案的登入做法（規格 §5.3、§8.12）。用 GitHub App 的 device flow，只需要約定檔裡公開的 client ID，
不需要 client secret 或 private key。設計上的幾條界線：

- **憑證只存在一個檔**（``github-login.json``，用 :func:`pr_config.write_private` 寫，0600）。頁面拿得到的只有
  :func:`state` 列出來的那幾項（登入了沒、帳號名稱、給使用者輸入的驗證碼）。
- **錯誤訊息不帶憑證**：這裡丟出去的例外都是 :class:`GitHubError`，只有種類與時間；GitHub 回的內容不放進去，
  也不留原本的例外（``from None``），紀錄與畫面就不可能印出憑證。
- **不跟著轉址**：轉到別的主機時，``Authorization`` 會跟著送過去。
- **輪詢、續期、登出都拿同一把檔案鎖**：每個 PR 的服務是不同的行程。續期用的憑證用過一次就失效，
  兩個行程同時續期會互相作廢，所以拿到鎖之後先重讀檔，別人續好了就直接用。
- **登入到一半也存成檔**（``github-login-pending.json``）：關掉側欄再打開、換到別的 PR 的頁面，看到的是同一組驗證碼。
  輪詢的間隔記在檔裡，開幾個頁面都不會比 GitHub 允許的更頻繁。
- **換帳號時原本的登入留到換好為止**（2026-12-23 規格 §5）：換到一半只寫登入到一半的那個檔（``switching``），成功了才蓋過登入的檔；
  取消、過期、失敗、換到不能用的帳號，原本的照樣能送。
- **公司管理的帳號不留憑證**：GitHub 不讓這種帳號（名稱結尾是底線加公司的代碼）在公司以外的專案開回報或留言。
  一知道是誰就停，憑證不寫進硬碟；1.11.0 已經存下來的，讀到時刪掉。
- **沒有 client ID 就沒有這個功能**：:func:`state` 回傳 None，頁面不出現任何登入的東西。
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pr_config as cfg
import pr_feedback as feedback
import pr_state as rs

LOGIN_FILE = "github-login.json"
PENDING_FILE = "github-login-pending.json"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT_SECONDS = 15
# 離到期不到這麼久就先續，免得送到一半過期
REFRESH_EARLY_SECONDS = 300
DEFAULT_INTERVAL = 5
DEFAULT_CODE_SECONDS = 900
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{8,80}$")
_USER_CODE_RE = re.compile(r"^[A-Z0-9]{2,8}(?:-[A-Z0-9]{2,8})*$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]{10,500}\Z")
# 公司管理的帳號（Enterprise Managed Users）：名稱是「識別名_代碼」，代碼 3～8 個英數字；個人帳號的名稱不能有底線（GitHub 官方文件）
_MANAGED_RE = re.compile(r"_[A-Za-z0-9]{3,8}\Z")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_\-]{0,99})(?:\[bot\])?$")


class GitHubError(Exception):
    """GitHub 沒有照要求做。``kind``：

    ``offline`` 連不到（確定沒有送到）、``unsure`` 送出之後沒等到回應（不知道有沒有做）、``limited`` 被限流（``retry_at``）、
    ``expired`` 登入過期、``forbidden`` 這個帳號或 App 沒有權限、``refused`` 其他的拒絕、``writer`` 這個帳號改得動公開庫（不保存登入）、
    ``managed`` 公司管理的帳號（不保存登入，``who`` 是帳號名稱）。
    """

    def __init__(self, kind: str, retry_at: Optional[float] = None, status: Optional[int] = None, who: Optional[str] = None) -> None:
        super().__init__(f"GitHub：{kind}" + (f"（{status}）" if status else ""))
        self.kind = kind
        self.retry_at = retry_at
        self.status = status
        self.who = who


# --------------------------------------------------------------------------- 對 GitHub 發請求


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D102
        return None


def _limited_until(headers: Any, body: Dict[str, Any], now: float) -> Optional[float]:
    """這個 403／429 是不是限流；是的話什麼時候可以再試（官方文件：先看 retry-after，再看額度用完時的 reset，都沒有就至少一分鐘）。"""
    after = str(headers.get("Retry-After") or "")
    if re.match(r"[0-9]{1,6}\Z", after):
        return now + int(after)
    if str(headers.get("X-RateLimit-Remaining") or "") == "0":
        reset = str(headers.get("X-RateLimit-Reset") or "")
        return float(reset) if re.match(r"[0-9]{1,11}\Z", reset) else now + 60
    if re.search(r"rate limit|abuse detection", str(body.get("message") or ""), re.IGNORECASE):
        return now + 60
    return None


def call(url: str, *, token: Optional[str] = None, form: Optional[Dict[str, str]] = None,
         payload: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> Any:
    """發一個請求、回傳解開的 JSON。``form`` 是登入用的（表單編碼），``payload`` 是 API 用的（JSON）；都沒有就是 GET。

    失敗一律丟 :class:`GitHubError`，裡面沒有網址、標頭或 GitHub 回的內容。"""
    moment = time.time() if now is None else now
    headers = {"Accept": "application/json" if form is not None else "application/vnd.github+json", "User-Agent": "forge-pr-review"}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("ascii")
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    writes = payload is not None
    problem: Optional[GitHubError] = None
    try:
        with urllib.request.build_opener(_NoRedirect).open(
                urllib.request.Request(url, data=data, headers=headers), timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError, http.client.HTTPException):
                body = {}
        body = body if isinstance(body, dict) else {}
        limited = _limited_until(exc.headers, body, moment) if exc.code in (403, 429) else None
        if exc.code == 401:
            kind = "expired"
        elif limited is not None:
            kind = "limited"
        elif exc.code in (403, 404):
            kind = "forbidden"
        elif exc.code >= 500:
            kind = "unsure" if writes else "offline"  # 502 這類：GitHub 可能已經做了
        else:
            kind = "refused"
        problem = GitHubError(kind, limited, exc.code)
    except urllib.error.URLError as exc:
        # urllib 只把「連線與送出請求」這一段的錯包成 URLError：請求沒有完整送到，GitHub 不可能做了
        problem = GitHubError("offline")
        del exc
    except (OSError, http.client.HTTPException, ValueError, socket.timeout, ssl.SSLError):
        problem = GitHubError("unsure" if writes else "offline")  # 請求送出去了，沒等到（或看不懂）回應
    assert problem is not None
    raise problem from None


# --------------------------------------------------------------------------- 存放的檔


def client_id() -> Optional[str]:
    """約定檔裡的 client ID；沒有（還沒註冊 App）或格式不對時是 None，整個登入的功能不出現。"""
    value = (feedback.contract().get("github_app") or {}).get("client_id")
    return value if isinstance(value, str) and _CLIENT_ID_RE.match(value) else None


def _path(name: str) -> Path:
    return feedback.feedback_dir() / name


def _write(name: str, value: Dict[str, Any]) -> None:
    cfg.write_private(_path(name), json.dumps(value, ensure_ascii=False))


def _remove(name: str) -> None:
    """刪掉一個檔，連同寫到一半留下來的暫存檔。"""
    for path in (_path(name), _path(name + ".tmp")):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _read(name: str) -> Optional[Dict[str, Any]]:
    """讀登入或登入到一半的檔；client ID 換過（plugin 更新、改了約定檔）時當作沒有：舊的憑證續不了。"""
    raw = rs.read_json(_path(name))
    return raw if isinstance(raw, dict) and raw.get("client_id") == client_id() else None


def _saved() -> Optional[Dict[str, Any]]:
    """存下來的登入（可能過期了）。公司管理的帳號當作沒有登入：它送不出去。"""
    saved = _read(LOGIN_FILE)
    login = saved.get("login") if saved else None
    return saved if isinstance(login, str) and _LOGIN_RE.match(login) and not _MANAGED_RE.search(login) else None


def _forget_managed() -> None:
    """1.11.0 還認不出公司管理的帳號，可能已經存了它的憑證：刪掉，留下原因給登入頁。拿到鎖之後重讀，別的視窗可能剛換好帳號。"""
    def found() -> Optional[str]:
        login = (_read(LOGIN_FILE) or {}).get("login")
        return login if isinstance(login, str) and _LOGIN_RE.match(login) and _MANAGED_RE.search(login) else None

    if found():
        with feedback.locked("login"):
            who = found()
            if who:
                _remove(LOGIN_FILE)
                _write(PENDING_FILE, {"client_id": client_id(), "status": "managed", "who": who})


# --------------------------------------------------------------------------- 頁面看得到的


def _pending_view(pending: Optional[Dict[str, Any]], now: float) -> Optional[Dict[str, Any]]:
    if not pending:
        return None
    status = str(pending.get("status") or "waiting")
    if status == "waiting" and now >= float(pending.get("expires_at") or 0):
        status = "expired"
    return {"code": pending.get("user_code") if status == "waiting" else None, "status": status,
            "minutes": DEFAULT_CODE_SECONDS // 60 if not pending.get("minutes") else pending["minutes"],
            "interval": pending.get("interval") or DEFAULT_INTERVAL, "who": pending.get("who") if status == "managed" else None,
            "offline": status == "waiting" and bool(pending.get("offline"))}


def state(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """頁面要的全部：登入的帳號名稱、登入過期了沒、登入到一半的驗證碼與進度。沒有 client ID 時是 None。

    ``switching``：已經登入、正在換成別的帳號（``login`` 是原本的，還能用）。``signed_at`` 是登入的時間：換到同一個帳號時
    名稱一樣，頁面靠它知道換好了。

    這是唯一會離開服務的登入資料，欄位一個一個列出來：以後檔裡多存了什麼，都不會自己跑到頁面上。"""
    if client_id() is None:
        return None
    moment = time.time() if now is None else now
    _forget_managed()
    read_at = time.time()  # 讀檔之前記：頁面拿它認出晚到的舊回應
    saved, pending = _saved(), _read(PENDING_FILE)
    expired = bool(saved and saved.get("expired"))
    good = bool(saved) and not expired
    switching = good and bool(pending and pending.get("switching"))
    app = feedback.contract().get("github_app") or {}
    return {"at": read_at, "login": saved["login"] if saved and good else None, "expired": expired,
            "signed_at": saved.get("saved_at") if saved and good else None, "switching": switching,
            "pending": None if good and not switching else _pending_view(pending, moment),
            "code_url": f"{feedback.GITHUB_WEB}/login/device", "signup_url": app.get("signup_url") or f"{feedback.GITHUB_WEB}/signup",
            "revoke_url": app.get("revoke_url") or f"{feedback.GITHUB_WEB}/settings/apps/authorizations"}


# --------------------------------------------------------------------------- 登入


def start(renew: bool = False, switch: bool = False, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """開始登入：要一組驗證碼。已經有一組還能用的就沿用，兩個分頁看到同一組（``renew`` 是使用者按了「換一組新的」）。

    ``switch``：已經登入，要換成別的帳號。沒有這個的話，已經登入就直接回現在的狀態。"""
    app = client_id()
    if app is None:
        return None
    moment = time.time() if now is None else now
    with feedback.locked("login"):
        saved = _saved()
        good = bool(saved) and not (saved or {}).get("expired")
        if good and not switch:
            return state(moment)
        view = _pending_view(_read(PENDING_FILE), moment)
        if view and view["status"] == "waiting" and not renew:
            return state(moment)
        # offline_access：App 就算關掉「憑證會到期」，也給會到期、可以續的那一種（官方文件）
        made = call(f"{feedback.GITHUB_WEB}/login/device/code", form={"client_id": app, "scope": "offline_access"}, now=moment)
        made = made if isinstance(made, dict) else {}
        user_code, device_code = str(made.get("user_code") or ""), made.get("device_code")
        if not _USER_CODE_RE.match(user_code) or not isinstance(device_code, str) or not device_code:
            raise GitHubError("refused")  # 例如 App 沒有開啟 device flow
        seconds = _positive(made.get("expires_in"), DEFAULT_CODE_SECONDS)
        interval = _positive(made.get("interval"), DEFAULT_INTERVAL)
        _write(PENDING_FILE, {"client_id": app, "user_code": user_code, "device_code": device_code, "status": "waiting",
                              "expires_at": moment + seconds, "minutes": max(1, seconds // 60), "interval": interval,
                              "next_poll_at": moment + interval, "switching": good})
        return state(moment)


def _positive(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def poll(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """問一次 GitHub 使用者完成了沒，回傳 :func:`state`。還沒到 GitHub 允許的間隔就不問。

    連不到 GitHub 時照樣回現在的狀態（多一個 ``offline``，頁面寫得出來）：驗證碼還有效，下一次再問。"""
    app = client_id()
    if app is None:
        return None
    moment = time.time() if now is None else now
    with feedback.locked("login"):
        pending = _read(PENDING_FILE)
        view = _pending_view(pending, moment)
        if not pending or not view or view["status"] != "waiting" or moment < float(pending.get("next_poll_at") or 0):
            return state(moment)
        pending["next_poll_at"] = moment + _positive(pending.get("interval"), DEFAULT_INTERVAL)
        try:
            answer = call(f"{feedback.GITHUB_WEB}/login/oauth/access_token", now=moment, form={
                "client_id": app, "device_code": str(pending["device_code"]), "grant_type": DEVICE_GRANT})
        except GitHubError as exc:
            if exc.retry_at:
                pending["next_poll_at"] = max(pending["next_poll_at"], exc.retry_at)
            _write(PENDING_FILE, {**pending, "offline": True})
            return state(moment)
        pending.pop("offline", None)
        answer = answer if isinstance(answer, dict) else {}
        if _TOKEN_RE.match(str(answer.get("access_token") or "")):
            tokens = _tokens(answer, moment)
            try:
                login = _who(tokens["access_token"], moment)
            except GitHubError as exc:
                # 問不到是誰就不算登入。這一組驗證碼已經換成憑證、不能再用一次：留下原因，頁面才說得出為什麼
                # 換帳號時原本的登入沒有動過，還能用
                _write(PENDING_FILE, {"client_id": app, "status": exc.kind if exc.kind in ("writer", "unchecked", "managed") else "failed",
                                      "switching": bool(pending.get("switching")), "who": exc.who})
                return state(moment)
            _write(LOGIN_FILE, {"schema_version": 1, "client_id": app, "login": login, "saved_at": rs.now_iso(), **tokens})
            _remove(PENDING_FILE)
            return state(moment)
        error = str(answer.get("error") or "")
        if error == "slow_down":
            interval = _positive(answer.get("interval"), _positive(pending.get("interval"), DEFAULT_INTERVAL) + 5)
            pending.update(interval=interval, next_poll_at=moment + interval)
        elif error == "access_denied":
            pending = {**_without_secrets(pending), "status": "denied"}
        elif error != "authorization_pending":  # expired_token，或 App 的設定不對：這一組都不能用了
            pending = {**_without_secrets(pending), "status": "expired" if error == "expired_token" else "failed"}
        _write(PENDING_FILE, pending)
        return state(moment)


def _without_secrets(pending: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in pending.items() if key not in ("device_code", "user_code")}


def _tokens(answer: Dict[str, Any], moment: float) -> Dict[str, Any]:
    """GitHub 給的憑證與到期的時間。沒有到期時間的（App 關掉了到期）記成 None，不續。"""
    kept: Dict[str, Any] = {"access_token": str(answer["access_token"]), "access_expires_at": None,
                            "refresh_token": None, "refresh_expires_at": None}
    if _TOKEN_RE.match(str(answer.get("refresh_token") or "")):
        kept.update(refresh_token=answer["refresh_token"],
                    access_expires_at=moment + _positive(answer.get("expires_in"), 28800),
                    refresh_expires_at=moment + _positive(answer.get("refresh_token_expires_in"), 15897600))
    return kept


def _who(token: str, moment: float) -> str:
    """登入的帳號名稱。改得動公開庫的帳號（維護者）不保存登入：那一把憑證貼得上「自動修」的放行標籤（規格 §5.5 的退路）。

    約定檔的 ``github_app.refuse_writers`` 明確寫 false 才不擋；公開庫的放行確定認得出「透過這個 App 貼的標籤」之後才可以改。"""
    spec = feedback.contract()
    user = call(f"{feedback.GITHUB_API}/user", token=token, now=moment)
    login = str((user if isinstance(user, dict) else {}).get("login") or "")
    if not _LOGIN_RE.match(login):
        raise GitHubError("refused")
    if _MANAGED_RE.search(login):  # 先看名稱：公開庫的權限不用問了，問了也是沒有
        raise GitHubError("managed", who=login)
    if (spec.get("github_app") or {}).get("refuse_writers") is not False:
        repo = call(f"{feedback.GITHUB_API}/repos/{spec['repo']}", token=token, now=moment)
        rights = (repo if isinstance(repo, dict) else {}).get("permissions")
        rights = rights if isinstance(rights, dict) else {}
        owner = str(spec["repo"]).split("/")[0].lower() == login.lower()
        if owner or any(rights.get(key) for key in ("admin", "maintain", "push", "triage")):
            raise GitHubError("writer")
        if "push" not in rights:  # 查不到就不能當成沒有權限
            raise GitHubError("unchecked")
    return login


# 開始登入時連不上、或 GitHub 不給驗證碼
START_PROBLEMS = {
    "offline": "連不到 GitHub，還不能登入。你寫的內容還在。",
    "limited": "GitHub 說試得太快了，過幾分鐘再登入。你寫的內容還在。",
}
START_REFUSED = "GitHub 現在不能登入。你寫的內容還在。"


def cancel(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """登入頁的「返回」：這一組驗證碼不要了，換帳號的話原本的登入還在。剛好在這時候登入完成的，照登入完成算。"""
    with feedback.locked("login"):
        _remove(PENDING_FILE)
    return state(now)


def logout(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """登出：刪掉這台電腦上的憑證。GitHub 上的授權要使用者自己到 ``revoke_url`` 撤銷（撤銷要 client secret，這裡沒有）。"""
    with feedback.locked("login"):
        _remove(LOGIN_FILE)
        _remove(PENDING_FILE)
    return state(now)


# --------------------------------------------------------------------------- 拿憑證來用


def _expire(saved: Dict[str, Any]) -> None:
    """登入過期了：憑證刪掉，只留帳號名稱與「過期」，頁面才能說要再登入一次。呼叫的人要拿著鎖。"""
    _write(LOGIN_FILE, {"schema_version": 1, "client_id": saved["client_id"], "login": saved["login"], "expired": True})


def _token(now: float) -> Tuple[str, str]:
    """（憑證、帳號名稱）。快到期就先續；沒登入或續不了時丟 ``expired``，連不到時丟 ``offline``（憑證留著）。"""
    saved = _saved()
    if saved and _still_good(saved, now):
        return str(saved["access_token"]), str(saved["login"])
    with feedback.locked("login"):
        saved = _saved()  # 等鎖的時候，別的分頁或別的 PR 的服務可能已經續好了
        if not saved or saved.get("expired"):
            raise GitHubError("expired")
        if _still_good(saved, now):
            return str(saved["access_token"]), str(saved["login"])
        if not saved.get("refresh_token") or now >= float(saved.get("refresh_expires_at") or 0):
            _expire(saved)
            raise GitHubError("expired")
        answer = call(f"{feedback.GITHUB_WEB}/login/oauth/access_token", now=now, form={
            "client_id": str(saved["client_id"]), "grant_type": "refresh_token", "refresh_token": str(saved["refresh_token"])})
        answer = answer if isinstance(answer, dict) else {}
        if not _TOKEN_RE.match(str(answer.get("access_token") or "")):
            _expire(saved)
            raise GitHubError("expired")
        saved = {**saved, **_tokens(answer, now)}
        _write(LOGIN_FILE, saved)
        return str(saved["access_token"]), str(saved["login"])


def _still_good(saved: Dict[str, Any], now: float) -> bool:
    if saved.get("expired") or not saved.get("access_token"):
        return False
    expires = saved.get("access_expires_at")
    return expires is None or now < float(expires) - REFRESH_EARLY_SECONDS


def logged_in() -> Optional[str]:
    """登入的帳號名稱；沒登入、登入過期、沒有這個功能時是 None。"""
    if client_id() is None:
        return None
    saved = _saved()
    return str(saved["login"]) if saved and not saved.get("expired") else None


def api(path: str, payload: Optional[Dict[str, Any]] = None, now: Optional[float] = None, who: Optional[str] = None) -> Any:
    """用登入的身分呼叫 GitHub 的 API（``path`` 從 ``/repos/…`` 開始）。

    GitHub 說憑證無效時：別的行程剛好續過（舊的那一把當場失效）就換新的再試一次，不然就是登入過期。
    401 是 GitHub 還沒開始做就拒絕，所以再試一次不會做兩次。
    ``who``：只能用這個帳號做；別的視窗剛好換了登入的帳號時丟 ``account``，不送。"""
    moment = time.time() if now is None else now
    if client_id() is None:
        raise GitHubError("expired")
    token, login = _token(moment)
    if who and login != who:
        raise GitHubError("account")
    for attempt in (0, 1):
        try:
            return call(f"{feedback.GITHUB_API}{path}", token=token, payload=payload, now=moment)
        except GitHubError as exc:
            if exc.kind != "expired":
                raise
        with feedback.locked("login"):
            saved = _saved()
            if attempt == 0 and saved and saved.get("access_token") and saved["access_token"] != token:
                if who and saved.get("login") != who:
                    raise GitHubError("account")
                token = str(saved["access_token"])
                continue
            if saved and saved.get("access_token") == token:
                _expire(saved)
        break
    raise GitHubError("expired")


def status_opener() -> Any:
    """查進度用的 ``opener``（給 ``pr_feedback.report_statuses``）：登入的人帶著他的登入，沒登入的照舊不帶。

    登入剛好失效時，這一次改成不登入查：看進度不需要登入，不要因為這樣看不到。"""
    if not logged_in():
        return urllib.request.urlopen
    try:
        token, _ = _token(time.time())
    except GitHubError:
        return urllib.request.urlopen

    def opener(request: urllib.request.Request, timeout: float) -> Any:
        signed = urllib.request.Request(request.full_url, headers={**dict(request.header_items()), "Authorization": f"Bearer {token}"})
        try:
            return urllib.request.build_opener(_NoRedirect).open(signed, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            exc.close()
        with feedback.locked("login"):
            saved = _saved()
            if saved and saved.get("access_token") == token:
                _expire(saved)
        return urllib.request.urlopen(request, timeout=timeout)

    return opener


def issue_events(number: int) -> List[Any]:
    """一則回報的標籤紀錄（每一步真正的時間）。"""
    found = api(f"/repos/{feedback.contract()['repo']}/issues/{number}/events?per_page=100")
    return found if isinstance(found, list) else []
