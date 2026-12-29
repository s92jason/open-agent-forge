#!/usr/bin/env python3
"""pr-review 的本機 review 服務：讓 review 頁面可以忽略 AI 意見、寫留言草稿，並把一份 review 送到 Gitea。

設計上的幾條界線：

- **只聽 127.0.0.1**，三把金鑰各做一件事（:class:`_Keys`）：網址上的入口用一次就失效、換成 HttpOnly 的 cookie；
  cookie 的金鑰只在記憶體裡，不寫進檔案也不出現在網址；命令列要新的入口時用另一把控制金鑰（``server.json``，0600）。
  寫入的請求還要帶自訂標頭、通過 Host 檢查，而且一定要有相符的 ``Origin``，其他網頁無法代替使用者呼叫。
- **token 不進瀏覽器**：送出 review 由這個服務代為呼叫 Gitea，頁面只知道「有沒有連上」。
- **寫入 Gitea 只發生在使用者按下頁面上的按鈕時**：留言先存成本機的草稿，按「送出」才成為一份 review，
  送出前頁面會列出全部內容；「解決討論／重新開啟」則是按下去就生效，可以隨時改回來。
  「合併」只在核准送出之後的同一個視窗裡問，而且能不能合併由這個服務重新向 Gitea 確認，不信任頁面送來的值。
- 草稿、忽略的意見、「已看」與合併的結果存在 PR 的長期狀態目錄（``review.json``），關掉瀏覽器或換一輪都還在。
- 「問 AI」（``/api/ai/*``）由 ``pr_ask.AskService`` 處理：回答只有使用者自己看得到，不會自己變成留言、也不會送到 Gitea。
  提問的回應是逐行的 JSON（``application/x-ndjson``），回答邊產生邊送；頁面關掉時服務會發現連線斷了，停止那次提問。
- 「回報 bug」與「我的回報」（``/api/feedback/*``）由 ``pr_feedback`` 處理：寫到一半的內容、
  確認會公開的那一份（送出的一定是它）、預先填好的 GitHub 表單網址，以及看進度。登入 GitHub 的人可以直接在頁面上送出與回覆
  （``pr_feedback_login``、``pr_feedback_send``）；頁面只看得到帳號名稱，憑證不離開服務。
  這裡發生的錯誤（500）會記下來並回傳編號，頁面的「回報這個錯誤」帶上那一筆。
"""
from __future__ import annotations

import hmac
import json
import secrets
import select
import socket
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pr_config as cfg
import pr_feedback as feedback
import pr_feedback_login as github_login
import pr_feedback_send as feedback_send
import pr_state as rs
from pr_ask import AskService, ClientGone
from pr_ai_types import CancelToken
from pr_source import (
    MERGE_STYLE_NAMES,
    REVIEW_EVENTS,
    PrMetadataError,
    branch_exists,
    check_repo_access,
    create_review,
    fetch_check_state,
    fetch_current_user,
    fetch_pr_metadata,
    fetch_repo_info,
    fetch_reviews,
    fetch_server_version,
    merge_pull,
    rejects_verdict_on_closed,
    reply_to_comment,
    set_comment_resolved,
    supports_reply_api,
    supports_resolve,
    url_origin,
)

AI_LABEL = "_（AI 輔助審查）_"
REVIEW_FILE = "review.json"
SERVER_FILE = "server.json"
# 上次選的合併方式。放在來源（主機／owner／repo）的資料夾，同一個 repo 的每個 PR 共用，兩個來源各記各的
MERGE_FILE = "merge.json"
# 一次標成「已看」的檔案數上限（整組已看一次送一組的檔案）
MAX_VIEWED_FILES = 5000
# 頁面顯示的輪次和服務目前這一輪不同時（例如分頁開著的期間又跑了 prepare）：送出、合併、新的行內留言都不收
STALE_PAGE_MESSAGE = "這一頁顯示的不是最新的一輪。請重新整理頁面，看過新的內容再送出。"
# Gitea 預設的「進行中」標題前綴（setting.Repository.PullRequest.WorkInProgressPrefixes）。
# 1.19 的 PR 回應沒有 draft，只能用標題判斷；專案改過前綴時認不出來，那時頁面說的是比較籠統的原因
WIP_PREFIXES = ("WIP:", "[WIP]")
SERVICE_NAME = "forge-pr-review"
REMOTE_TTL_SECONDS = 60.0
MAX_REQUEST_BYTES = 1_000_000
MAX_COMMENT_CHARS = 20_000
DEFAULT_IDLE_SECONDS = 12 * 3600
# 還沒用過的入口最多留幾個（每次要開頁面給一個，沒打開的會留著）；滿了就丟掉最舊的
MAX_ENTRIES = 20
# 頁面有請求時通知「這個 PR 剛被用過」的間隔（暫存清理看「幾天沒開」用，一小時記一次就夠）
TOUCH_SECONDS = 3600.0

# 頁面上給使用者看的白話說明；完整的技術訊息另外放在「詳細資訊」裡。
PLAIN_REASONS = {
    "login_required": "這台 Gitea 要登入才能讀取資料，貼上 token 就可以了。",
    "token_rejected": "目前存的 token 已經失效（可能被撤銷或過期），請貼上新的。",
    "token_scope": "目前存的 token 權限不夠，請重新產生一個，並勾選下面寫的權限。",
    "token_public_only": "目前存的 token 只能讀公開的專案，請重新產生一個。",
    "no_repo_access": "這個帳號沒有這個專案的讀取權限，請找專案的管理者。",
    "unreachable": "連不上 Gitea，請確認網路或 VPN 之後按「連接」再試一次。",
    "blocked": "請求在到達 Gitea 之前被擋下了。可能需要先連 VPN，或下面的網址不是 Gitea 真正的網址。",
    "redirected": "請求被轉到別的網址了。請確認下面填的是 Gitea 真正的網址。",
    "not_found": "在這台 Gitea 上找不到這個 PR，請確認下面的網址。",
}


def _last_hunk_line(hunk: str) -> Optional[str]:
    """留言當時所在的那一行（``diff_hunk`` 的最後一行，去掉開頭的 ``+``／``-``／空白）。"""
    lines = [line for line in hunk.split("\n") if line and not line.startswith("\\")]
    if not lines:
        return None
    last = lines[-1].rstrip("\r")
    return last[1:] if last[:1] in ("+", "-", " ") else last


LineIndex = Dict[Tuple[str, str], Dict[int, str]]


def comment_anchor(item: Dict[str, Any], index: LineIndex, head: str) -> str:
    """一則既有的留言在目前的 diff 裡放在哪裡：``line``（還在那一行上）或 ``file``（那一行已經改了，放在檔案上方）。

    還在那一行上 = 那一行在目前的 diff 裡，而且留言就是留在這一版上，或留言當時那一行的內容和現在一樣。
    """
    lines = index.get((item["path"], item["side"]))
    if item["line"] and lines and item["line"] in lines:
        if item["commit_id"] == head or _last_hunk_line(item["diff_hunk"]) == lines[item["line"]]:
            return "line"
    return "file"


def _created_order(item: Dict[str, Any]) -> Tuple[float, int]:
    """排「哪一則最早」用的鍵：建立時間（精確到秒，和 Gitea 存的一樣），同秒再比 id。讀不到時間的排最後。"""
    text = str(item.get("created_at") or "")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        moment = float("inf")
    return (moment, item["id"])


def thread_roots(comments: List[Dict[str, Any]], index: LineIndex, head: str) -> Dict[int, Dict[str, Any]]:
    """``留言 id -> 它所在那一串的第一則留言``。規則以 Gitea 的「檔案變更」頁面為準：

    - 一串 = 同一個檔案、同一側、同一行，而且留言當時那一行的內容相同的留言，不分是哪一份 review 留的
      （從頁面回覆、在 Gitea 網頁回覆，Gitea 都可能記成另一份 review）。
    - 還在目前 diff 那一行上的留言（``comment_anchor`` 是 ``line``）算同一串；那一行已經改了的舊留言，
      照它留言當時那一行的內容（``diff_hunk`` 的最後一行）各自成串。Gitea 不會改舊留言的行號，不同時期的留言會撞同一個行號。
    - 第一則 = 那一串裡建立時間最早的（同秒比 id）。Gitea 把「已解決」記在單一則留言上，網頁只看第一則。

    Gitea 的「對話」頁面是每份 review 的同一行各自一串，兩頁本來就可能不一致；這裡跟檔案變更頁面一樣。
    """
    threads: Dict[Tuple[str, str, Optional[int], Optional[str]], List[Dict[str, Any]]] = {}
    for item in comments:
        if not isinstance(item.get("id"), int) or isinstance(item.get("id"), bool):
            continue
        if comment_anchor(item, index, head) == "line":
            text: Optional[str] = index[(item["path"], item["side"])][item["line"]]
        else:
            text = _last_hunk_line(item["diff_hunk"] or "")
        threads.setdefault((item["path"], item["side"], item["line"], text), []).append(item)
    roots: Dict[int, Dict[str, Any]] = {}
    for members in threads.values():
        first = min(members, key=_created_order)
        for item in members:
            roots[item["id"]] = first
    return roots


def _branch_of(ref: Optional[str]) -> str:
    """head ref 是分支名稱時原樣回傳，不是時回傳空字串。

    來源分支刪掉之後，Gitea 把 head ref 回報成 ``refs/pull/<N>/head``；AGit 流程開的 PR 一開始就是這樣
    （release/v1.19 與 main 的 ``services/convert/pull.go``）。那不是分支，不能拿來顯示、刪除或查詢。
    """
    return "" if not ref or ref.startswith("refs/") else ref


def _not_mergeable_reason(meta: Dict[str, Any]) -> str:
    """PR 的 ``mergeable`` 是 false 時給使用者看的原因。

    false 不只代表衝突：Gitea 還在檢查、檢查出錯，或 PR 標著進行中也是 false（models/issues/pull.go 的 Mergeable）。
    """
    draft = meta.get("draft")
    if draft is True or (draft is None and (meta.get("title") or "").upper().startswith(WIP_PREFIXES)):
        return "這個 PR 還標著進行中，現在不能合併。"
    return "現在不能合併：和目標分支有衝突，或 Gitea 還在檢查。"


class ReviewService:
    """一個 PR 的 review 狀態與對 Gitea 的讀寫。HTTP 層只負責驗證請求，再呼叫這裡的方法。"""

    def __init__(
        self,
        *,
        number: int,
        state_dir: Path,
        page_data: Callable[[], Dict[str, Any]],
        target: Callable[[], Dict[str, Any]],
        render: Callable[[Dict[str, Any]], str],
        remember: Optional[Callable[[Dict[str, Any]], None]] = None,
        project_id: str = "",
        ask_inputs: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        on_use: Optional[Callable[[], None]] = None,
        storage: Optional[Callable[[str], Dict[str, Any]]] = None,
        projects: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        schedule: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        repo_root: Optional[Path] = None,
    ) -> None:
        """``page_data`` 回傳目前這一輪的頁面資料；``target`` 回傳要連的 Gitea（網址、owner、repo、token）；
        ``render`` 把頁面資料變成 HTML；``remember`` 在讀到 PR 的標題等資訊時被呼叫，讓它們存進長期狀態；
        ``project_id`` 是這個專案在「用過的專案」清單裡的 id，有它頁面才能切換要不要預先分析、記住要問哪一家 AI；
        ``ask_inputs`` 回傳「問 AI」整理附件要的原料（diff、分析、PR 的描述、worktree），沒有時不能問 AI；
        ``on_use`` 在頁面有請求時被呼叫（一小時最多一次），記下這個 PR 最後被使用的時間；
        ``storage(action)`` 是設定的「暫存空間」：``"status"`` 回傳現在的樣子，``"clean"`` 照規則清一次；
        ``projects`` 回傳用過的每個專案（``[{"id", "name", "path"}]``），設定的「每個專案問哪一家」用；
        ``schedule(action, payload)`` 是設定的「排程預先分析」：``status``、``save``、``run``（現在試跑一次）、``project``；
        ``repo_root`` 是這個專案的資料夾，「回報 bug」用它認出要換成代稱的 owner／repo 與路徑。"""
        self._remember = remember
        self._repo_root = repo_root
        self._schedule = schedule
        self._on_use = on_use
        self._storage = storage
        self._touched_at = float("-inf")
        self._project_id = project_id
        self.number = number
        self._state_dir = state_dir
        self._page_data = page_data
        self._target = target
        self._render = render
        self._lock = threading.RLock()
        self._remote_cache: Optional[Dict[str, Any]] = None
        self._remote_at = 0.0
        self._versions: Dict[str, str] = {}
        self.ai = AskService(
            state_dir=state_dir, project_id=project_id, page_data=page_data, inputs=ask_inputs,
            is_current=self._shows_current_round, stale_message=STALE_PAGE_MESSAGE, diff_index=self._diff_index,
            projects=projects,
        )

    # ------------------------------------------------------------------ 本機狀態

    def touch(self) -> None:
        """頁面有請求：通知「這個 PR 剛被用過」。一小時最多一次，失敗也不影響請求本身。"""
        if self._on_use is None or time.monotonic() - self._touched_at < TOUCH_SECONDS:
            return
        self._touched_at = time.monotonic()
        try:
            self._on_use()
        except Exception:  # noqa: BLE001 - 記不下來只影響清理的判斷
            pass

    def _load(self) -> Dict[str, Any]:
        raw = rs.read_json(self._state_dir / REVIEW_FILE)
        review = raw if isinstance(raw, dict) else {}
        review.setdefault("schema_version", 1)
        for key, empty in (("decisions", {}), ("drafts", []), ("submitted", []), ("viewed", {}), ("merges", [])):
            if not isinstance(review.get(key), type(empty)):
                review[key] = empty
        return review

    def _save(self, review: Dict[str, Any]) -> None:
        rs.write_json_atomic(self._state_dir / REVIEW_FILE, review)

    @staticmethod
    def _diff_index(data: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[int, str]]:
        """``(路徑, 新舊側) -> {行號: 內容}``，用來確認留言與草稿指到的行還在目前的 diff 裡。"""
        index: Dict[Tuple[str, str], Dict[int, str]] = {}
        for entry in data.get("files") or []:
            new_lines: Dict[int, str] = {}
            old_lines: Dict[int, str] = {}
            for hunk in entry.get("hunks") or []:
                for line in hunk.get("lines") or []:
                    if line.get("new") is not None:
                        new_lines[line["new"]] = line.get("text", "")
                    if line.get("old") is not None:
                        old_lines[line["old"]] = line.get("text", "")
            index[(entry["path"], "new")] = new_lines
            index[(entry["path"], "old")] = old_lines
        return index

    @staticmethod
    def _final_body(draft: Dict[str, Any]) -> str:
        """實際會送到 Gitea 的文字：由 AI 意見、或由問 AI 的回答轉成的留言，結尾加上標示。"""
        body = str(draft.get("body") or "").strip()
        return f"{body}\n\n{AI_LABEL}" if draft.get("finding") or draft.get("ai_thread") else body

    def _server_version(self, base: str, token: Optional[str]) -> str:
        """這台 Gitea 的版本；讀到一次就記住（服務的存活時間內不會變）。讀不到時回傳空字串。"""
        if base not in self._versions:
            try:
                self._versions[base] = fetch_server_version(base, token)
            except PrMetadataError:
                return ""
        return self._versions[base]

    # ------------------------------------------------------------------ Gitea 的狀態

    def _remote(self, force: bool = False, max_age: Optional[float] = None) -> Dict[str, Any]:
        """連線狀態與 PR 上既有的留言；一分鐘內重複詢問時用快取。

        ``max_age``：快取比這個秒數舊就重抓（頁面切回分頁時用 10 秒：使用者可能剛在 Gitea 上解決或回覆了討論）。
        """
        ttl = REMOTE_TTL_SECONDS if max_age is None else max(0.0, min(max_age, REMOTE_TTL_SECONDS))
        with self._lock:
            if not force and self._remote_cache and time.monotonic() - self._remote_at < ttl:
                return self._remote_cache
            try:
                target = self._target()
                problem = ""
            except Exception as exc:  # noqa: BLE001 - 例如 repo 的 remote 被改掉了
                target, problem = {}, str(exc)
            base = target.get("base_url") or ""
            token = target.get("token")
            connection: Dict[str, Any] = {
                "ok": False,
                "host": base,
                "host_guessed": bool(target.get("guessed")),
                "has_token": bool(token),
                "user": "",
                "version": "",
                "can_resolve": None,  # True 可以、False 版本不夠、None 還不知道（沒連上或讀不到版本）
                "reply_api": False,
                "message": "",
                "cause": "",
                "token_page": f"{base.rstrip('/')}/user/settings/applications" if base else "",
            }
            info: Dict[str, Any] = {
                "connection": connection, "comments": [], "reviews": [], "head_sha": "", "pr": None,
                # 這一份是什麼時候向 Gitea 讀的；頁面寫在「重新讀取」旁邊
                "fetched_at": rs.now_iso(),
            }
            if not base:
                connection["message"] = problem or "推不出這台 Gitea 的網址。"
            else:
                try:
                    meta = fetch_pr_metadata(base, target["owner"], target["repo"], self.number, token)
                    connection["ok"] = True
                    info["head_sha"] = meta.get("head_sha") or ""
                    # 送出視窗的預設結論要以 Gitea 現在的狀態為準：頁面開著的期間 PR 可能被合併或關閉
                    info["pr"] = {"author": meta.get("author") or "", "state": meta.get("state") or "", "merged": bool(meta.get("merged"))}
                    if self._remember:
                        self._remember(meta)
                    fetched = fetch_reviews(base, target["owner"], target["repo"], self.number, token)
                    info["comments"], info["reviews"] = fetched["comments"], fetched["reviews"]
                except PrMetadataError as exc:
                    if connection["ok"]:
                        connection["message"] = f"讀不到 PR 上既有的留言：{exc}"
                    else:
                        connection["message"], connection["cause"] = str(exc), exc.cause
                if connection["ok"] and token:
                    try:
                        connection["user"] = fetch_current_user(base, token)
                    except PrMetadataError:
                        connection["user"] = ""
                    connection["version"] = self._server_version(base, token)
                    connection["can_resolve"] = supports_resolve(connection["version"])
                    # 1.27 起回覆用回覆 API 送出（接在原本那一串）；更舊或讀不到版本時是同一行的一則新留言
                    connection["reply_api"] = supports_reply_api(connection["version"])
            connection["plain"] = (
                "" if connection["ok"] else PLAIN_REASONS.get(connection["cause"], "還讀不到這個 PR 在 Gitea 上的資料。")
            )
            self._remote_cache, self._remote_at = info, time.monotonic()
            return info

    def live(self, force: bool = False, max_age: Optional[float] = None) -> Dict[str, Any]:
        """頁面需要的即時狀態：連線、既有留言、草稿、忽略的意見與「已看」。

        每一則既有留言帶著 ``thread``（它那一串第一則的 id）與 ``resolved``（第一則解決了沒）：
        頁面以「串」為單位顯示狀態與按鈕，同一行上可以有好幾串（見 ``thread_roots``）。
        """
        with self._lock:
            data = self._page_data()
            review = self._load()
            remote = self._remote(force, max_age)
            index = self._diff_index(data)
            head = (data.get("round") or {}).get("head_sha") or ""
            user = remote["connection"]["user"]
            own_reviews = {item.get("review_id") for item in review["submitted"]}

            roots = thread_roots(remote["comments"], index, head)
            comments = []
            for item in remote["comments"]:
                if item["id"] not in roots:
                    continue  # 沒有 id 的留言沒辦法回覆或解決，也對不到串
                root = roots[item["id"]]
                comments.append(
                    {
                        "id": item["id"], "user": item["user"], "body": item["body"], "path": item["path"],
                        "side": item["side"], "line": item["line"],
                        "thread": root["id"], "first": root["id"] == item["id"], "resolved": bool(root["resolved"]),
                        "created_at": item["created_at"], "url": item["url"], "anchor": comment_anchor(item, index, head),
                        "in_diff": (item["path"], item["side"]) in index,
                        "mine": bool((user and item["user"] == user) or item["review_id"] in own_reviews),
                    }
                )
            # 同一串排在一起、第一則在前；串與串之間照第一則的時間（Gitea 回傳的順序跨行不固定）
            by_id = {item["id"]: item for item in remote["comments"] if item["id"] in roots}
            comments.sort(key=lambda entry: (_created_order(roots[entry["id"]]), _created_order(by_id[entry["id"]])))
            reviews = [
                {**item, "mine": bool((user and item["user"] == user) or item["id"] in own_reviews)}
                for item in remote["reviews"]
                if item["body"].strip() or item["state"] in ("APPROVED", "REQUEST_CHANGES")
            ]
            drafts = []
            for draft in review["drafts"]:
                lines = index.get((draft.get("path") or "", draft.get("side") or "new"))
                valid = draft.get("line") is None or bool(lines and draft["line"] in lines)
                drafts.append({**draft, "valid": valid, "final_body": self._final_body(draft)})
            return {
                "ai_label": AI_LABEL,
                "connection": remote["connection"],
                "fetched_at": remote.get("fetched_at") or "",
                # 服務目前這一輪：頁面拿它和自己顯示的那一輪比，不同就是舊分頁（送出與合併都不能按）
                "round": {"number": (data.get("round") or {}).get("number"), "head_sha": head},
                "pr": self._live_pr(remote.get("pr"), user, remote["connection"]["version"]),
                "head_moved": bool(remote["head_sha"] and head and remote["head_sha"] != head),
                "decisions": review["decisions"],
                "drafts": drafts,
                "comments": comments,
                "reviews": reviews,
                "submitted": review["submitted"][-5:],
                "viewed": review["viewed"],
                # 問 AI 的每一串（只有自己看得到）；附上的內容留在服務這邊，這裡只有清單
                "ai_threads": self.ai.live_threads(data),
                # 這個專案現在選哪一家、連接了哪幾家：別的分頁改了，這一頁的「會送到」跟著改
                "ai": self.ai.page_state(),
            }

    @staticmethod
    def _shows_current_round(payload: Dict[str, Any], data: Dict[str, Any]) -> bool:
        """頁面送來的輪次與 head（``round``、``head``）是不是服務目前這一輪。

        服務的頁面資料每次都重新找最新的一輪，所以分頁開著的期間又跑了 prepare，舊分頁送來的請求
        會被套到新的一輪上：核准掛在使用者沒看過的 commit 上、合併也合併那一版。頁面一律帶著自己這一頁的輪次，
        對不上（或沒帶）就不收。
        """
        current = data.get("round") or {}
        return (
            payload.get("round") == current.get("number")
            and isinstance(payload.get("head"), str)
            and payload.get("head") == (current.get("head_sha") or "")
        )

    @staticmethod
    def _live_pr(meta: Optional[Dict[str, Any]], user: str, version: str) -> Optional[Dict[str, Any]]:
        """送出視窗要的 PR 狀態：作者、開著或關了、是不是自己的 PR，以及這台 Gitea 收不收對已關閉的 PR 表態。

        讀不到 PR 時是 None，頁面改用準備時記下的資料。
        """
        if not meta:
            return None
        author = meta.get("author") or ""
        return {
            "author": author,
            "state": "merged" if meta.get("merged") else (meta.get("state") or ""),
            # 對自己的 PR 核准或要求修改，1.19 到 main 都回 422（routers/api/v1/repo/pull_review.go 的 preparePullReviewType）。
            # 讀不到登入的帳號或作者時是 None（不知道），頁面這時預設「只留言」
            "own": (user.lower() == author.lower()) if user and author else None,
            "closed_review_blocked": rejects_verdict_on_closed(version),
        }

    def page(self) -> str:
        """目前這一輪的 review 頁面（內含即時狀態）。"""
        data = self._page_data()
        data["live"] = self.live()
        data["theme"] = cfg.load_theme()
        data["hints_seen"] = cfg.load_hints()
        data["settings"] = cfg.load_review_settings()
        data["settings_defaults"] = {
            "request_changes_text": cfg.DEFAULT_REQUEST_CHANGES_TEXT, "max_text": cfg.MAX_REQUEST_CHANGES_TEXT,
        }
        data.update(self._prerun_state())
        data["ai"] = self.ai.page_state()
        data["storage"] = self._storage_settings()
        data["schedule"] = {"available": self._schedule is not None}
        data["feedback"] = feedback.page_state()
        if data["feedback"].get("available"):
            # 頁面一打開就要的約定（必填、欄位名稱、等級的說明、要補充資訊時那一句）與側欄推開內容的門檻
            data["feedback"].update(contract=feedback.page_contract(), min_content_width=cfg.report_panel_min_content(),
                                    github=github_login.state())
        return self._render(data)

    def _storage_settings(self) -> Dict[str, Any]:
        """設定的「暫存空間」一打開就要的值（不含大小：大小在打開分頁時另外讀，不擋住頁面）。"""
        return {
            "available": self._storage is not None,
            "settings": cfg.load_cleanup_settings(),
            "worktree": cfg.worktree_enabled(self._project_id) if self._project_id else True,
            "project": bool(self._project_id),
            "choices": {
                "closed_days": list(cfg.CLEANUP_CLOSED_DAYS), "idle_days": list(cfg.CLEANUP_IDLE_DAYS),
                "max_worktrees": list(cfg.CLEANUP_MAX_WORKTREES),
            },
            "defaults": dict(cfg.DEFAULT_CLEANUP),
        }

    # ------------------------------------------------------------------ 暫存空間

    def storage_status(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """這個專案的暫存佔多少、每個 PR 照目前的規則會怎麼處理（會量大小，大的專案要一兩秒）。"""
        if self._storage is None:
            return {"ok": False, "message": "這個頁面看不到暫存的狀態。"}
        return {"ok": True, **self._storage("status")}

    def storage_clean(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """「現在清理」：照規則清一次這個專案的暫存。這個頁面的 PR 不動。只動 .ai-artifacts/pr-review/ 裡面的東西。"""
        if self._storage is None:
            return {"ok": False, "message": "這個頁面不能清理暫存。"}
        with self._lock:
            return {"ok": True, **self._storage("clean")}

    def set_storage(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """改暫存清理的一項設定（所有專案共用），或這個專案建不建立完整檔案（``worktree``）。一次只送一項。"""
        fields = [key for key in ("auto", "closed_days", "idle_days", "max_worktrees", "worktree") if key in payload]
        if len(fields) != 1:
            return {"ok": False, "message": "設定沒有存起來。"}
        field, value = fields[0], payload[fields[0]]
        with self._lock:
            if field == "worktree":
                if not isinstance(value, bool) or not self._project_id or not cfg.set_worktree_enabled(self._project_id, value):
                    return {"ok": False, "message": "設定沒有存起來。"}
            elif not cfg.save_cleanup_settings(**{field: value}):
                return {"ok": False, "message": "設定沒有存起來。"}
            return {"ok": True, "storage": self._storage_settings()}

    # ------------------------------------------------------------------ 排程（pr-review 自己掛的系統排程）

    def _schedule_call(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._schedule is None:
            return {"ok": False, "message": "這個頁面不能設定排程。"}
        # 不拿這個 PR 的鎖：排程的檔案和 review 的狀態無關，讀現況要跑三個工具的 --version，不能擋住頁面的其他請求
        return self._schedule(action, payload)

    def schedule_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """排程的現況。打開分頁時讀一次（會執行三個工具的 --version，不花額度）；
        試跑時頁面每幾秒問一次，那時送 ``versions: false`` 不重跑 --version。"""
        return self._schedule_call("status", {"versions": payload.get("versions") is not False} if isinstance(payload, dict) else {})

    def set_schedule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """改排程的設定（開關、星期、時間、工具、模型、Effort），系統排程跟著更新；空的內容是「重新設定」。"""
        return self._schedule_call("save", payload if isinstance(payload, dict) else {})

    def schedule_run(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """「現在試跑一次」：在背景用目前的設定真的跑一次（會花那個工具帳號的額度），馬上回來；頁面再輪詢狀態。"""
        return self._schedule_call("run", {})

    def set_schedule_project(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """專案清單的一列：要不要預先分析、範圍、從清單移除。"""
        return self._schedule_call("project", payload if isinstance(payload, dict) else {})

    def _prerun_state(self) -> Dict[str, Any]:
        """頁面上和排程預先分析有關的值。

        - ``prerun``：這個專案要不要預先分析；認不出專案時是 None，頁面就不顯示專案的那幾個選項
        - ``prerun_scope``：這個專案自己設的範圍（``"mine"``／``"all"``），沿用整體的設定時是 None
        - ``prerun_pull``：這個 PR 要不要預先分析（標成不用再跑時是 False）
        - ``prerun_settings``：整體的設定（範圍、其他人的草稿、上限），「設定」面板用
        """
        enabled = cfg.prerun_enabled(self._project_id) if self._project_id else None
        return {
            "prerun": enabled,
            "prerun_scope": cfg.project_scope(self._project_id) if enabled is not None else None,
            "prerun_pull": cfg.pull_prerun_off(self._state_dir) is None,
            "prerun_settings": cfg.load_prerun_settings(),
            "prerun_defaults": {"limit": cfg.DEFAULT_PRERUN_LIMIT, "max_limit": cfg.MAX_PRERUN_LIMIT},
        }

    # ------------------------------------------------------------------ 回報 bug、我的回報

    def repo_paths(self) -> List[Path]:
        """這個專案的資料夾（回報時用來認出要換成代稱的名稱）；不知道時是空的。"""
        return [self._repo_root] if self._repo_root else []

    @property
    def state_dir(self) -> Path:
        """這個 PR 的長期狀態資料夾（回報時遮蔽的範圍包含它）。"""
        return self._state_dir

    def _feedback_context(self) -> Dict[str, Any]:
        """遮蔽要的範圍：這個 PR 的長期狀態（分支、標題、作者、改過的檔案由 ``pr_feedback`` 從這裡讀），
        登入 Gitea 的帳號（只在記憶體裡），以及這個專案的資料夾。草稿編輯過的其他 PR 由 ``pr_feedback`` 自己從草稿讀。"""
        remote = self._remote_cache or {}
        user = ((remote.get("connection") or {}).get("user")) or ""
        # Gitea 的帳號：登入的人，加上在這個 PR 留過言的人（作者由 pr_feedback 從長期狀態讀）
        people = {str(user)} if user else set()
        people.update(str(item.get("user")) for item in remote.get("comments") or [] if isinstance(item, dict) and item.get("user"))
        return {"repo_paths": self.repo_paths(), "state_dir": str(self._state_dir),
                "names": {"person": sorted(people)} if people else {},
                "gitea_version": next((v for v in self._versions.values() if v), None)}

    def _draft_reply(self, result: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        """草稿的版本號對不上（別的分頁改過）：附上最新的草稿，頁面換成它。"""
        if result.get("conflict") and isinstance(result.get("draft"), dict):
            result = {**result, "draft": feedback.draft_view(result["draft"], context)}
        return result

    def feedback_state(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """打開側欄、分頁重新看得見時：寫到一半的內容、在哪一步、一定會附上的版本與環境、會一起附上的錯誤訊息與檔案、
        入口的標記要的數，以及頁面要的約定（必填、欄位名稱、等級的說明）。"""
        context = self._feedback_context()
        return {"ok": True, "draft": feedback.draft_view(feedback.load_draft(), context), "entry": feedback.page_state(),
                "contract": feedback.page_contract(), "github": github_login.state()}

    def feedback_draft(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """存寫到一半的內容、附上或拿掉文字檔、記下打算貼幾張截圖（只有張數，圖不會送到這裡）、回到寫內容的那一步、
        換成「回報這個錯誤」的那一筆、再寫一則。帶上次讀到的版本號，對不上就不存。"""
        context = self._feedback_context()
        patch = {key: payload[key] for key in ("fields", "attach_error", "error_ref", "file", "shots", "step", "reset") if key in payload}
        base = payload.get("base") if isinstance(payload.get("base"), int) else None
        result = feedback.update_draft(patch, base, state_dir=context["state_dir"])
        if not result.get("ok"):
            return self._draft_reply(result, context)
        draft = result["draft"]
        changed = bool({"error_ref", "file", "attach_error"} & set(patch)) or patch.get("reset") is True or patch.get("step") == "write"
        return {"ok": True, "version": draft["version"], "step": draft["step"],
                **({"draft": feedback.draft_view(draft, context)} if changed else {})}

    def feedback_preview(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「預覽公開內容」：照送出的樣子產生一份（記在草稿裡，編號是全文的 sha256），回傳給頁面顯示。"""
        context = self._feedback_context()
        base = payload.get("base") if isinstance(payload.get("base"), int) else None
        return self._draft_reply(feedback.preview(base, context), context)

    def feedback_toggle(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「用原本的名稱」「換成代稱」：這個字換不換，預覽與編號重新產生。"""
        return feedback.toggle_name(str(payload.get("key") or ""), str(payload.get("preview") or ""), self._feedback_context())

    def feedback_send(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """送出剛才顯示的那一份（頁面只傳編號）：存進回報清單、清掉草稿，回傳 GitHub 表單的網址。不替使用者送出。"""
        return feedback_send.send_by_form(str(payload.get("preview") or ""), self._feedback_context(), shots=payload.get("shots"))

    def feedback_unsend(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """送出之後的「回去修改」：把那一份放回草稿、回到寫內容的那一步，移除那一則還沒送出的。"""
        context = self._feedback_context()
        base = payload.get("base") if isinstance(payload.get("base"), int) else None
        result = feedback.unsend(str(payload.get("report") or ""), base)
        if result.get("ok"):
            return {"ok": True, "draft": feedback.draft_view(result["draft"], context)}
        return self._draft_reply(result, context)

    def feedback_copy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「複製」：預覽過的那一份裡某一欄的字（只認預覽的編號）。"""
        return feedback.copy_text(str(payload.get("preview") or ""), str(payload.get("field") or ""))

    def feedback_reply(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """要補充資訊時的回覆：照貼到 GitHub 的樣子產生一份（遮過、換過代稱）。"""
        return feedback.reply_preview(str(payload.get("report") or ""), str(payload.get("text") or ""), self._feedback_context())

    def feedback_reply_toggle(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """回覆的「用原本的名稱」「換成代稱」。"""
        return feedback.reply_toggle(str(payload.get("report") or ""), str(payload.get("key") or ""),
                                     str(payload.get("preview") or ""), self._feedback_context())

    def feedback_reply_copy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「複製回覆，到 GitHub 上貼上」：預覽過的那一份回覆與那一則的網址（只認預覽的編號）。"""
        return feedback.reply_copy(str(payload.get("report") or ""), str(payload.get("preview") or ""))

    def feedback_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「我的回報」：每一則的進度，結果快取幾分鐘；``refresh`` 是使用者按了「重新查」。

        登入 GitHub 的人用他的身分查（每小時 5000 次），沒登入的不登入查（同一個網路共用 60 次）。"""
        who = github_login.logged_in()
        result = feedback.report_statuses(force=payload.get("refresh") is True, who=who, opener=github_login.status_opener(),
                                          events=github_login.issue_events if who else None)
        return {**result, "github": github_login.state()}

    # -- 登入 GitHub、直接送出（約定檔沒有 client ID 時，頁面不會叫到這些）

    @staticmethod
    def _with_login(result: Dict[str, Any]) -> Dict[str, Any]:
        """附上登入現在的樣子：送到一半才發現登入過期時，頁面上的帳號也要跟著變。"""
        return {**result, "github": github_login.state()}

    def feedback_submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「公開送出」：用登入的帳號送出剛才顯示的那一份（只認編號）。``check`` 是上次沒等到回應，只查有沒有送出去。"""
        return self._with_login(feedback_send.send(str(payload.get("preview") or ""), self._feedback_context(),
                                                   only_check=payload.get("check") is True, shown_as=str(payload.get("as") or ""),
                                                   shots=payload.get("shots")))

    def feedback_reply_send(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「公開送出回覆」：用登入的帳號在那一則底下留言（只認預覽過的編號）。"""
        result = feedback_send.reply(str(payload.get("report") or ""), str(payload.get("preview") or ""),
                                     only_check=payload.get("check") is True, shown_as=str(payload.get("as") or ""))
        return self._with_login({**result, "entry": feedback.page_state()})  # 回覆過的不再算進入口的「要你補充」

    def feedback_login(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """開始登入：要一組驗證碼，或沿用還能用的那一組。``renew`` 是「換一組新的」，``switch`` 是「換帳號」。"""
        try:
            return {"ok": True, "github": github_login.start(renew=payload.get("renew") is True, switch=payload.get("switch") is True)}
        except github_login.GitHubError as error:
            return self._with_login({"ok": False, "problem": error.kind,
                                     "message": github_login.START_PROBLEMS.get(error.kind, github_login.START_REFUSED)})

    def feedback_login_poll(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """登入頁開著時每隔幾秒問一次：使用者在 GitHub 上完成了沒。"""
        return {"ok": True, "github": github_login.poll()}

    def feedback_login_cancel(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """登入頁的「返回」：這一組驗證碼不要了；換帳號時原本的登入還在。"""
        return {"ok": True, "github": github_login.cancel()}

    def feedback_logout(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """登出：刪掉這台電腦上的登入資料。"""
        return {"ok": True, "github": github_login.logout()}

    def feedback_shots_check(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「還差截圖」的畫面問：使用者貼到 GitHub 上了沒。"""
        return {**feedback_send.check_shots(str(payload.get("report") or "")), "entry": feedback.page_state()}

    def feedback_shots_drop(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「不放截圖了」：這一則不再提醒。"""
        return {**feedback_send.drop_shots(str(payload.get("report") or "")), "entry": feedback.page_state()}

    def feedback_seen(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """使用者看過了「我的回報」：記下每一則現在的進度，有結果的之後不再出現在入口上。"""
        rows = payload.get("reports")
        feedback.mark_seen(rows if isinstance(rows, list) else [])
        return {"ok": True, "entry": feedback.page_state()}

    def feedback_remove(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """從「我的回報」拿掉一則（只刪這台電腦的紀錄，GitHub 上的 issue 不動）。"""
        report_id = str(payload.get("id") or "")
        if not feedback.remove_report(report_id):
            return {"ok": False, "message": "找不到這一則。"}
        return {"ok": True}

    def feedback_error(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """頁面上的程式出錯（JavaScript 的例外）：記成最近的錯誤，回報時帶進去。回傳它的編號。"""
        message = feedback.redact_then_cut(str(payload.get("message") or ""), 2000)
        where = feedback.redact_then_cut(str(payload.get("where") or ""), 200)
        ref = feedback.record_error(f"{message}\n{where}".strip(), "review 頁面") if message else None
        return {"ok": True, "ref": ref}

    # ------------------------------------------------------------------ 使用者的操作

    def set_decision(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """忽略一則 AI 意見，或把它復原。"""
        finding_id = str(payload.get("id") or "").strip()
        status = payload.get("status")
        if not finding_id or status not in ("ignored", "open"):
            return {"ok": False, "message": "不認得這個操作。"}
        with self._lock:
            # 意見的編號每次分析都從 f1 重新編：舊分頁的 f3 和新一輪的 f3 是不同的意見，不能讓舊分頁改到新一輪的決定
            if ("round" in payload or "head" in payload) and not self._shows_current_round(payload, self._page_data()):
                return {"ok": False, "stale": True, "message": STALE_PAGE_MESSAGE}
            review = self._load()
            if status == "open":
                review["decisions"].pop(finding_id, None)
            else:
                review["decisions"][finding_id] = {
                    "status": "ignored",
                    "title": str(payload.get("title") or "")[:300],
                    "analyzed_at": str(payload.get("analyzed_at") or ""),
                    "at": rs.now_iso(),
                }
            self._save(review)
            return {"ok": True, "live": self.live()}

    def save_draft(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """新增或修改一則留言草稿。``line`` 省略時是整體留言（會併進 review 的說明）。"""
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            return {"ok": False, "message": "留言是空的。"}
        if len(body) > MAX_COMMENT_CHARS:
            return {"ok": False, "message": "留言太長了。"}
        line = payload.get("line")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line <= 0):
            return {"ok": False, "message": "行號不正確。"}
        finding = str(payload.get("finding") or "").strip() or None
        reply_to = payload.get("reply_to")
        if reply_to is not None and (isinstance(reply_to, bool) or not isinstance(reply_to, int)):
            return {"ok": False, "message": "不認得要回覆的留言。"}
        # 由問 AI 的回答轉成的留言：要指到一串還在的問答，送出時結尾加上「AI 輔助審查」
        ai_thread = payload.get("ai_thread")
        if ai_thread is not None and not self.ai.has_thread(ai_thread):
            return {"ok": False, "message": "找不到這則問 AI 的回答，可能已經刪掉了。"}
        with self._lock:
            review = self._load()
            drafts: List[Dict[str, Any]] = review["drafts"]
            draft_id = str(payload.get("id") or "").strip()
            existing = next((d for d in drafts if d.get("id") == draft_id), None) if draft_id else None
            if existing is None and finding:
                existing = next((d for d in drafts if d.get("finding") == finding), None)
            # 頁面寫新的行內留言、採用 AI 意見時都帶著輪次：行號照頁面上的 diff 算，意見的編號每次分析都重新編，
            # 舊分頁的請求放到新的一輪上會指到別的程式碼、或蓋掉另一則意見的草稿。整體留言與修改既有草稿的內文不靠這些，頁面不帶輪次
            if ("round" in payload or "head" in payload) and not self._shows_current_round(payload, self._page_data()):
                return {"ok": False, "stale": True, "message": STALE_PAGE_MESSAGE}
            if existing is not None:
                existing["body"] = body
                existing["updated_at"] = rs.now_iso()
            else:
                used = {d.get("id") for d in drafts}
                number = len(drafts) + 1
                while f"d{number}" in used:
                    number += 1
                drafts.append(
                    {
                        "id": f"d{number}",
                        "path": str(payload.get("path") or ""),
                        "side": "old" if payload.get("side") == "old" else "new",
                        "line": line,
                        "body": body,
                        "finding": finding,
                        "reply_to": reply_to,
                        "ai_thread": ai_thread,
                        "created_at": rs.now_iso(),
                    }
                )
            self._save(review)
            return {"ok": True, "live": self.live()}

    def delete_draft(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """刪除一則草稿。"""
        draft_id = str(payload.get("id") or "")
        with self._lock:
            review = self._load()
            review["drafts"] = [d for d in review["drafts"] if d.get("id") != draft_id]
            self._save(review)
            return {"ok": True, "live": self.live()}

    def set_viewed(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """記住檔案看過了（以檔案簽章為準，內容變了就自動失效）；簽章是空的代表取消。

        一次一個檔案是 ``{"path", "signature"}``；「整組已看」一次送一組：``{"files": [{"path", "signature"}, …]}``。
        沒有另外記「組」的狀態：整組已看就是把那一組的檔案簽章一次寫進去，內容變了的檔案照樣自己失效。
        """
        files = payload.get("files")
        if files is None:
            files = [{"path": payload.get("path"), "signature": payload.get("signature")}]
        if not isinstance(files, list) or not files or len(files) > MAX_VIEWED_FILES:
            return {"ok": False, "message": "沒有指定檔案。"}
        changes: List[Tuple[str, Optional[str]]] = []
        for item in files:
            path = item.get("path") if isinstance(item, dict) else None
            if not isinstance(path, str) or not path:
                return {"ok": False, "message": "沒有指定檔案。"}
            signature = item.get("signature")
            changes.append((path, signature if isinstance(signature, str) and signature else None))
        with self._lock:
            review = self._load()
            for path, signature in changes:
                if signature:
                    review["viewed"][path] = signature
                else:
                    review["viewed"].pop(path, None)
            self._save(review)
            return {"ok": True}

    def set_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """改 review 頁面「設定」裡的值（只改送來的欄位）。它是這台電腦的偏好，不屬於某一個 PR。"""
        fields = {key: payload[key] for key in ("default_event", "request_changes_text", "ask_merge") if key in payload}
        if not fields:
            return {"ok": False, "message": "沒有要改的設定。"}
        with self._lock:
            if not cfg.save_review_settings(**fields):
                return {"ok": False, "message": "設定沒有存起來。"}
            return {"ok": True, "settings": cfg.load_review_settings()}

    def set_theme(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """記住頁面的主題。它是這台電腦的偏好，不屬於某一個 PR，所以存在設定資料夾。"""
        theme = payload.get("theme")
        if not isinstance(theme, str) or theme not in cfg.THEMES:
            return {"ok": False, "message": "不認得這個主題。"}
        with self._lock:
            if not cfg.save_theme(theme):
                return {"ok": False, "message": "主題沒有存起來。"}
            return {"ok": True, "theme": theme}

    def dismiss_hint(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """記住使用者已經看過某個一次性的提示（按了「知道了」），之後不再顯示。"""
        hint = payload.get("id")
        with self._lock:
            if not isinstance(hint, str) or not cfg.save_hint(hint):
                return {"ok": False, "message": "不認得這個提示。"}
            return {"ok": True, "hints_seen": cfg.load_hints()}

    def set_prerun(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """改排程預先分析的一項設定；一次只送一項：

        - ``enabled``（bool）：這個專案要不要預先分析
        - ``scope``（``"mine"``／``"all"``／``"inherit"``）：這個專案自己的範圍，``inherit`` 是沿用整體的設定
        - ``pull``（bool）：這個 PR 要不要預先分析（False 是不用再跑，True 是恢復）
        - ``global_scope``、``other_drafts``、``limit``（整數或 null＝不限）：整體的設定，「設定」面板用

        都是這台電腦的設定，和頁面顯示的是第幾輪無關，所以不檢查舊分頁。
        """
        fields = [key for key in ("enabled", "scope", "pull", "global_scope", "other_drafts", "limit") if key in payload]
        if len(fields) != 1:
            return {"ok": False, "message": "設定沒有存起來。"}
        field, value = fields[0], payload[fields[0]]
        with self._lock:
            if field == "enabled":
                if not isinstance(value, bool) or not self._project_id or not cfg.set_prerun(self._project_id, value):
                    return {"ok": False, "message": "設定沒有存起來。"}
                return {"ok": True, "prerun": value}
            if field == "scope":
                if value not in (*cfg.PRERUN_SCOPES, "inherit") or not self._project_id or not cfg.set_project_scope(
                    self._project_id, None if value == "inherit" else value
                ):
                    return {"ok": False, "message": "設定沒有存起來。"}
                return {"ok": True, "prerun_scope": cfg.project_scope(self._project_id)}
            if field == "pull":
                title = str(rs.load_state(self._state_dir).get("title") or "")
                if not isinstance(value, bool) or not cfg.set_pull_prerun(self._state_dir, value, rs.now_iso(), title):
                    return {"ok": False, "message": "設定沒有存起來。"}
                return {"ok": True, "prerun_pull": value}
            # 整體的設定：global_scope 存成 scope。None 在 save_prerun_settings 是「不動」（limit 例外，是不限），
            # 所以範圍與草稿先擋掉不是正確型別的值，免得送了 null 卻回報已儲存
            if (field == "global_scope" and value not in cfg.PRERUN_SCOPES) or (
                field == "other_drafts" and not isinstance(value, bool)
            ):
                return {"ok": False, "message": "設定沒有存起來。"}
            changes: Dict[str, Any] = {"scope" if field == "global_scope" else field: value}
            if not cfg.save_prerun_settings(**changes):
                return {"ok": False, "message": "設定沒有存起來。"}
            return {"ok": True, "prerun_settings": cfg.load_prerun_settings()}

    def connect(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """存入這台 Gitea 的 token。先確認它讀得到這個 repo，確認不了就不存。"""
        target = self._target()
        base = cfg.normalize_host_url(str(payload.get("url") or target.get("base_url") or ""))
        token = str(payload.get("token") or "").strip()
        if not base:
            return {"ok": False, "message": "Gitea 的網址不正確。"}
        if not token:
            return {"ok": False, "message": "沒有貼上 token。"}
        try:
            check_repo_access(base, target["owner"], target["repo"], token)
        except PrMetadataError as exc:
            return {"ok": False, "message": f"這個 token 沒有儲存。{exc}"}
        config = cfg.load_config()
        if not cfg.write_token(config, base, token) or cfg.read_token(config, base) != token:
            return {"ok": False, "message": f"寫入 {cfg.store_label(config)} 失敗，token 沒有儲存。"}
        entry = config["hosts"].setdefault(base, {"ssh_hosts": []})
        origin = url_origin(base)
        remote_host = target.get("remote_host") or ""
        if target.get("ssh") and origin and remote_host and remote_host != origin[1]:
            entry["ssh_hosts"] = sorted(set(entry.get("ssh_hosts") or []) | {remote_host})
        cfg.save_config(config)
        return {"ok": True, "live": self.live(force=True)}

    def resolve(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把一串討論標成已解決，或重新開啟。使用者在頁面上按下時立刻對 Gitea 生效，可以再改回來。

        ``id`` 是那一串裡任何一則留言；實際只對那一串的第一則送一次（見 ``thread_roots``）。
        同一行上的其他串不受影響。
        """
        resolved = payload.get("resolved")
        comment_id = payload.get("id")
        if not isinstance(resolved, bool) or isinstance(comment_id, bool) or not isinstance(comment_id, int):
            return {"ok": False, "message": "不認得這個操作。"}
        with self._lock:
            target = self._target()
            token, base = target.get("token"), target.get("base_url")
            if not base or not token:
                return {"ok": False, "message": "還沒有連接 Gitea，沒辦法解決討論。"}
            comments = self._remote()["comments"]
            data = self._page_data()
            roots = thread_roots(comments, self._diff_index(data), (data.get("round") or {}).get("head_sha") or "")
            root = roots.get(comment_id)
            if root is None:
                # 只處理這個 PR 上看得到的留言，不讓頁面指定任意的留言編號
                return {"ok": False, "message": "找不到這則留言，請按「重新讀取」之後再試一次。"}
            try:
                set_comment_resolved(base, target["owner"], target["repo"], root["id"], token, resolved)
            except PrMetadataError as exc:
                return {"ok": False, "message": f"沒有完成。{exc}", "live": self.live(force=True)}
            return {"ok": True, "live": self.live(force=True)}

    def refresh(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """重新向 Gitea 讀取連線狀態與既有的留言。"""
        return {"ok": True, "live": self.live(force=True)}

    # ------------------------------------------------------------------ 問 AI（細節在 pr_ask.py）

    def ai_delete(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """刪掉一串問答，回傳最新的即時狀態讓頁面重畫。"""
        result = self.ai.delete(payload)
        if result.get("ok"):
            result["live"] = self.live()
        return result

    def ai_stop(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """停止一串正在回答的提問；提問的那個請求會接著回報「已經取消」並存下已經收到的部分。"""
        return self.ai.stop(payload)

    def ai_ask(self, payload: Dict[str, Any], emit: Callable[[Dict[str, Any]], None], cancel: CancelToken) -> None:
        """問 AI 一次；事件由 ``emit`` 逐一送給頁面（見 ``AskService.ask``）。"""
        self.ai.ask(payload, emit, cancel)

    def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """把草稿送成一份 review。只有使用者在頁面上按下送出時才會被呼叫。

        頁面要帶著自己顯示的輪次與 head（``round``、``head``）：和服務目前這一輪不同就不送，
        免得核准掛在使用者沒看過的 commit 上。

        回覆（有 ``reply_to`` 的草稿）：Gitea 1.27 以上改用回覆 API，一則一個請求，接在原本那一串；
        失敗的留在待送出，回應的 ``reply_failures`` 說明原因。1.26 以前（或讀不到版本）照舊當成同一行的一則留言，
        和其他行內留言一起放進這份 review。只有回覆、結論是「只留言」時不另外建一份空的 review。
        """
        event = payload.get("event")
        if event not in REVIEW_EVENTS:
            return {"ok": False, "message": "請選擇這份 review 的類型。"}
        summary = str(payload.get("body") or "").strip()
        with self._lock:
            target = self._target()
            token = target.get("token")
            base = target.get("base_url")
            if not base or not token:
                return {"ok": False, "message": "還沒有連接 Gitea，沒辦法送出。"}
            data = self._page_data()
            if not self._shows_current_round(payload, data):
                return {"ok": False, "stale": True, "message": STALE_PAGE_MESSAGE}
            review = self._load()
            index = self._diff_index(data)
            head = (data.get("round") or {}).get("head_sha") or ""
            # 回覆 API 只回覆這個 PR 上看得到的留言；被回覆的那一則不在了就照舊當成同一行的留言
            reply_targets = (
                {item["id"] for item in self._remote()["comments"] if isinstance(item.get("id"), int)}
                if supports_reply_api(self._server_version(base, token)) else set()
            )

            inline: List[Dict[str, Any]] = []
            general: List[str] = []
            sent: List[Dict[str, Any]] = []
            replies: List[Dict[str, Any]] = []
            kept = 0
            for draft in review["drafts"]:
                text = self._final_body(draft)
                if draft.get("line") is None:
                    prefix = f"`{draft['path']}`：" if draft.get("path") else ""
                    general.append(prefix + text)
                    sent.append(draft)
                    continue
                lines = index.get((draft.get("path") or "", draft.get("side") or "new"))
                if not (lines and draft["line"] in lines):
                    kept += 1
                elif draft.get("reply_to") in reply_targets:
                    replies.append(draft)
                else:
                    inline.append({"path": draft["path"], "side": draft.get("side") or "new", "line": draft["line"], "body": text})
                    sent.append(draft)
            body = "\n\n".join(part for part in [summary, *general] if part)
            only_replies = event == "COMMENT" and not inline and not body and bool(replies)
            if event == "COMMENT" and not inline and not body and not replies:
                return {"ok": False, "message": "沒有可以送出的內容。"}
            if event == "REQUEST_CHANGES" and not body.strip():
                # Gitea 規定「要求修改」一定要有說明（只有行內留言不夠），先在這裡擋下，不讓使用者看到 422
                return {
                    "ok": False, "need_body": True,
                    "message": "「要求修改」要寫一段整體說明，Gitea 才會接受。請在「整體說明」寫下要作者修改什麼。",
                }

            if not payload.get("force"):
                try:
                    meta = fetch_pr_metadata(base, target["owner"], target["repo"], self.number, token)
                    if meta.get("head_sha") and head and meta["head_sha"] != head:
                        return {
                            "ok": False,
                            "head_moved": True,
                            "message": "作者在你 review 的期間推了新的 commit。現在送出，留言會掛在你看的那一版上，"
                            "在 Gitea 可能被標成過時。建議先回到對話重新 review 一次；要照樣送出，請再按一次送出。",
                        }
                except PrMetadataError:
                    pass
            result: Dict[str, Any] = {"id": None, "url": ""}
            if not only_replies:
                try:
                    result = create_review(base, target["owner"], target["repo"], self.number, token, event, body, head, inline)
                except PrMetadataError as exc:
                    return {"ok": False, "message": f"沒有送出。{exc}"}
            # 回覆一則一個請求；review 已經送出了，所以有一則失敗也照樣送其他的，失敗的留在待送出
            failures: List[Dict[str, Any]] = []
            for draft in replies:
                try:
                    reply_to_comment(
                        base, target["owner"], target["repo"], self.number, draft["reply_to"], token, self._final_body(draft)
                    )
                    sent.append(draft)
                except PrMetadataError as exc:
                    failures.append({"id": draft["id"], "message": str(exc)})
            if only_replies and not any(draft in sent for draft in replies):
                return {
                    "ok": False, "reply_failures": failures, "live": self.live(force=True),
                    "message": "回覆沒有送出：" + "；".join(item["message"] for item in failures[:3]),
                }

            sent_ids = {draft["id"] for draft in sent}
            review["drafts"] = [d for d in review["drafts"] if d.get("id") not in sent_ids]
            titles = {f.get("id"): f.get("title") or "" for f in ((data.get("analysis") or {}).get("findings") or [])}
            analyzed_at = (data.get("round") or {}).get("analyzed_at") or ""
            for draft in sent:
                if draft.get("finding"):
                    review["decisions"][draft["finding"]] = {
                        "status": "sent", "title": titles.get(draft["finding"], ""),
                        "analyzed_at": analyzed_at, "at": rs.now_iso(),
                    }
            forced = bool(payload.get("force"))
            replied = len(replies) - len(failures)
            review["submitted"].append(
                {
                    "at": rs.now_iso(), "round": (data.get("round") or {}).get("number"), "event": event,
                    "review_id": result["id"], "url": result["url"], "comments": len(inline), "head_sha": head,
                    # 用回覆 API 送出的回覆（不屬於這一份 review；只有回覆時沒有建 review，review_id 是 None）
                    "replies": replied,
                    # 作者推了新 commit、使用者仍然送出：他看的不是最新的那一版，所以之後不問合併
                    "forced": forced,
                }
            )
            self._save(review)
            merge = self._merge_offer(target, head) if event == "APPROVED" and not forced else None
            return {
                "ok": True, "url": result["url"], "event": event, "sent": len(inline) + replied,
                "kept": kept + len(failures), "reply_failures": failures,
                "merge": merge, "live": self.live(force=True),
            }

    # ------------------------------------------------------------------ 合併

    def _preferred_style(self, styles: List[str], default_style: str) -> str:
        """合併方式預設選哪一個：這個 repo 上次選的，其次是 repo 設定的預設，再其次是第一個允許的。"""
        saved = rs.read_json(self._state_dir.parent / MERGE_FILE)
        last = saved.get("style") if isinstance(saved, dict) else None
        for candidate in (last, default_style):
            if candidate in styles:
                return str(candidate)
        return styles[0] if styles else ""

    def _remember_style(self, style: str) -> None:
        """記住這個 repo 上次選的合併方式（長期狀態，不放 ``.ai-artifacts/``）。"""
        try:
            rs.write_json_atomic(self._state_dir.parent / MERGE_FILE, {"style": style, "updated_at": rs.now_iso()})
        except OSError:
            pass  # 記不住只影響下一次的預設值

    def _merge_offer(self, target: Dict[str, Any], head: str) -> Optional[Dict[str, Any]]:
        """核准送出之後要不要接著問合併；不該問時回傳 None。

        條件全部由這裡重新向 Gitea 讀取：設定開著、PR 還開著、作者沒有再推新的 commit、
        目前的帳號在這個 repo 有 push 權限。``mergeable`` 不是 true、專案封存了，或沒有允許的合併方式時，
        仍然回傳這一題，但只帶一句原因（``blocked``），頁面不給按鈕。
        """
        base, token = target.get("base_url"), target.get("token")
        if not base or not token or not cfg.load_review_settings()["ask_merge"]:
            return None
        owner, name = target["owner"], target["repo"]
        try:
            meta = fetch_pr_metadata(base, owner, name, self.number, token)
            repo = fetch_repo_info(base, owner, name, token)
        except PrMetadataError:
            return None  # 確認不了就不問
        if not repo["can_push"] or meta["merged"] or meta["state"] != "open":
            return None
        if head and meta["head_sha"] and meta["head_sha"] != head:
            return None
        branch = _branch_of(meta["head_ref"])
        offer: Dict[str, Any] = {
            # 不是從分支開的 PR（AGit 流程，或分支已經刪了）：顯示成 PR 編號，也不提供「合併後刪除分支」
            "head_ref": branch, "head_label": branch or f"PR #{self.number}", "base_ref": meta["base_ref"],
            "styles": repo["merge_styles"], "style": self._preferred_style(repo["merge_styles"], repo["default_merge_style"]),
            "can_delete_branch": bool(branch), "delete_branch": bool(branch) and repo["default_delete_branch"],
            "checks": "", "blocked": "",
        }
        if repo["archived"]:
            offer["blocked"] = "這個專案已經封存，不能合併。"
        elif self._cannot_merge_reason(meta):
            offer["blocked"] = self._cannot_merge_reason(meta)
        elif not repo["merge_styles"]:
            offer["blocked"] = "這個專案沒有開放任何合併方式，請到 Gitea 處理。"
        else:
            try:
                # 盡力而為：讀不到（新版可能要另一種 token 權限）就不顯示，也不報錯
                offer["checks"] = fetch_check_state(base, owner, name, head or meta["head_sha"], token)
            except PrMetadataError:
                offer["checks"] = ""
        return offer

    @staticmethod
    def _cannot_merge_reason(meta: Dict[str, Any]) -> str:
        """``mergeable`` 不是 true 時給使用者看的原因；是 true 時回傳空字串。

        合併沒辦法復原，所以只有 Gitea 明確說可以（true）才給按鈕；欄位缺了（None）也不合併。
        """
        if meta["mergeable"] is True:
            return ""
        if meta["mergeable"] is False:
            return _not_mergeable_reason(meta)
        return "Gitea 沒有回報這個 PR 能不能合併，請到 Gitea 上合併。"

    @staticmethod
    def _merge_refusal(meta: Dict[str, Any], repo: Dict[str, Any], head: str, style: str) -> str:
        """按下「合併」時再確認一次；不能合併時回傳給使用者看的原因，可以時回傳空字串。已經合併的情況由呼叫端先處理。"""
        if meta["state"] != "open":
            return "這個 PR 已經關閉，沒有合併。"
        if head and meta["head_sha"] and meta["head_sha"] != head:
            return "作者在你核准之後推了新的 commit，沒有合併。"
        if not repo["can_push"]:
            return "你在這個專案沒有合併的權限。"
        if repo["archived"]:
            return "這個專案已經封存，不能合併。"
        not_mergeable = ReviewService._cannot_merge_reason(meta)
        if not_mergeable:
            return not_mergeable
        if style not in repo["merge_styles"]:
            return "這個專案不允許這種合併方式。"
        return ""

    @staticmethod
    def _branch_report(base: str, token: str, head_repo: str, head_ref: str) -> Tuple[Optional[bool], str]:
        """要求刪分支時，確認分支還在不在：回傳 ``(刪掉了沒, 給使用者看的一句話)``，``None`` 代表確認不了。

        分支在 PR 回應的 ``head.repo`` 裡（從 fork 開的 PR 不是目標 repo）。回應沒有這一欄時（例如 fork 已經刪了）
        不去猜目標 repo 裡的同名分支，直接說確認不了；不知道分支名稱時也一樣。
        """
        if not head_ref:
            return None, "沒辦法確認分支有沒有刪掉，請到 Gitea 看一下。"
        try:
            exists = branch_exists(base, head_repo, head_ref, token) if head_repo else None
        except Exception:  # noqa: BLE001 - 確認不了就照實說，不影響合併的結果
            exists = None
        deleted = None if exists is None else not exists
        if deleted:
            return True, f"分支 {head_ref} 已刪除。"
        if deleted is False:
            return False, f"分支 {head_ref} 沒有刪掉，要的話請到 Gitea 刪除。"
        return None, f"沒辦法確認分支 {head_ref} 有沒有刪掉，請到 Gitea 看一下。"

    def merge(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """合併這個服務所屬的那一個 PR。只有使用者在核准之後、於同一個視窗按下「合併」時才會被呼叫。

        頁面要帶著自己顯示的輪次與 head（``round``、``head``）：和服務目前這一輪不同就不合併。
        送出合併請求之後，不管 Gitea 回什麼、甚至送出那一步丟出例外，都重讀一次 PR，以 ``merged`` 為準：
        1.19 在合併成功、但刪分支失敗時會回 403 或 404；新版忽略刪分支的失敗、照回 200，所以分支有沒有刪掉另外確認。
        結果（時間、方式、結果）記進 ``review.json`` 的 ``merges``。
        """
        style, delete_branch = payload.get("style"), payload.get("delete_branch")
        if not isinstance(style, str) or style not in MERGE_STYLE_NAMES or not isinstance(delete_branch, bool):
            return {"ok": False, "message": "不認得這個合併方式。"}
        with self._lock:
            target = self._target()
            base, token = target.get("base_url"), target.get("token")
            if not base or not token:
                return {"ok": False, "message": "還沒有連接 Gitea，沒辦法合併。"}
            if not cfg.load_review_settings()["ask_merge"]:
                return {"ok": False, "message": "設定裡關掉了「核准後問我要不要合併」，沒有合併。"}
            data = self._page_data()
            if not self._shows_current_round(payload, data):
                return {"ok": False, "stale": True, "message": STALE_PAGE_MESSAGE, "retry": False}
            head = (data.get("round") or {}).get("head_sha") or ""
            submitted = self._load()["submitted"]
            last = submitted[-1] if submitted else {}
            if last.get("event") != "APPROVED" or last.get("head_sha") != head or last.get("forced"):
                return {"ok": False, "message": "只有在核准你看的這一版之後，才能從這裡合併。"}
            owner, name = target["owner"], target["repo"]
            try:
                meta = fetch_pr_metadata(base, owner, name, self.number, token)
                repo = fetch_repo_info(base, owner, name, token)
            except PrMetadataError as exc:
                return {"ok": False, "message": f"沒有合併：讀不到 PR 現在的狀態。{exc}", "retry": True}
            if meta["merged"]:
                # 已經合併了（例如上一次「還確認不到」其實合併了，或別人先合併了）：這是使用者要的結果，照成功呈現。
                # 分支刪掉之後 head ref 會變成 refs/pull/N/head，這時用準備時記下的分支名稱
                branch = _branch_of(meta["head_ref"]) or _branch_of((data.get("pr") or {}).get("head_ref"))
                return self._finish_merge(data, style, delete_branch, base, token, meta, None, meta, branch)
            refusal = self._merge_refusal(meta, repo, head, style)
            if refusal:
                return {"ok": False, "message": refusal, "retry": False}

            branch = _branch_of(meta["head_ref"])
            # 不是從分支開的 PR 沒有分支可以刪（頁面也不給這個選項）：不要求 Gitea 刪任何東西
            delete_branch = delete_branch and bool(branch)
            self._remember_style(style)
            try:
                outcome = merge_pull(base, owner, name, self.number, token, style, head, delete_branch)
            except Exception:  # noqa: BLE001 - 不管送出那一步發生什麼（例如回應讀到一半斷掉），都照常重讀 PR
                outcome = {"status": 0, "cause": "no_response", "plain": "還確認不到有沒有合併，請稍後到 Gitea 查看", "server_message": ""}
            try:
                after: Optional[Dict[str, Any]] = fetch_pr_metadata(base, owner, name, self.number, token)
            except Exception:  # noqa: BLE001 - 讀不到就是「還確認不到」
                after = None
            return self._finish_merge(data, style, delete_branch, base, token, meta, outcome, after, branch)

    def _finish_merge(
        self, data: Dict[str, Any], style: str, delete_branch: bool, base: str, token: str,
        meta: Dict[str, Any], outcome: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]], branch: str,
    ) -> Dict[str, Any]:
        """依重讀的 PR（``after``）決定要告訴使用者什麼，記進 ``review.json``，回傳給頁面。

        ``outcome`` 是合併請求的結果；None 代表按下去之前就已經合併了、這次沒有送出請求。
        """
        merged = bool(after and after["merged"])
        cause = outcome["cause"] if outcome else ""
        branch_deleted: Optional[bool] = None
        lines: List[str] = []
        if merged:
            if outcome is None:
                result, message = "already_merged", "這個 PR 已經合併了。"
            elif cause in ("already_merged", "no_reason"):
                # Gitea 說已經合併（1.19 是沒有說明的 405），重讀也是已合併：是按下去之前合併的，不說成這次合併的
                result, message = "already_merged", "這個 PR 在你按下合併之前已經合併了。"
            else:
                result, message = "merged", f"已合併到 {meta['base_ref']}。"
            if delete_branch:
                branch_deleted, line = self._branch_report(base, token, meta["head_repo"], branch)
                lines.append(line)
        elif after is None or cause in ("gateway", "no_response"):
            # 重讀失敗、反向代理逾時或沒有收到回應：Gitea 可能還在合併，不說成「沒有合併」
            result, message = "unknown", "還確認不到有沒有合併，請稍後到 Gitea 查看。"
        elif cause == "queued":
            result, message = "queued", "Gitea 把這個 PR 排進了合併佇列，輪到時會自己合併。"
        elif outcome and outcome["status"] in (200, 201):
            result, message = "unknown", "Gitea 收到了合併的請求，但 PR 還沒有合併，請稍後到 Gitea 查看。"
        else:
            result, message = "refused", (outcome["plain"] if outcome else "") or "沒有合併。"
        # 再按一次可能就好的：Gitea 確定沒合併、而且原因會自己消失（還在檢查、目標分支剛好變了、伺服器錯誤）
        retry = result == "refused" and cause in ("not_ready", "base_moved", "server_error")
        review = self._load()
        review["merges"].append(
            {
                "at": rs.now_iso(), "round": (data.get("round") or {}).get("number"),
                "head_sha": (data.get("round") or {}).get("head_sha") or "",
                "style": style, "delete_branch": delete_branch, "result": result, "merged": merged,
                "branch_deleted": branch_deleted, "status": outcome["status"] if outcome else None, "cause": cause,
                "server_message": outcome["server_message"] if outcome else "",
            }
        )
        try:
            self._save(review)
        except OSError:
            lines.append("這次的結果沒有存進這台電腦的紀錄，不影響 Gitea 上的結果。")
        try:
            live: Optional[Dict[str, Any]] = self.live(force=True)
        except Exception:  # noqa: BLE001 - 合併的結果比頁面的即時狀態重要，照樣回報
            live = None
        return {
            "ok": merged or result == "queued", "merged": merged, "result": result, "message": message,
            "lines": lines, "detail": "" if merged or not outcome else outcome["server_message"], "retry": retry,
            "live": live,
        }


# --------------------------------------------------------------------------- HTTP 層


class _Keys:
    """服務的三把金鑰。網址會留在瀏覽器的歷史、對話與行程清單裡，所以網址上的那一把不能和 cookie 是同一把。

    - ``session``：cookie 的值。只在記憶體裡，服務重開就換新
    - ``control``：命令列要新的入口時用（``/api/entry``），存在 ``server.json``
    - 入口（:meth:`new_entry`）：網址的 ``?k=``，用過一次就失效
    """

    def __init__(self) -> None:
        self.session = secrets.token_urlsafe(24)
        self.control = secrets.token_urlsafe(24)
        self._entries: List[str] = []
        self._lock = threading.Lock()

    def new_entry(self) -> str:
        entry = secrets.token_urlsafe(24)
        with self._lock:
            self._entries = [*self._entries, entry][-MAX_ENTRIES:]
        return entry

    def use_entry(self, given: str) -> bool:
        """這個入口能不能用；能用的話當場作廢。同一個入口同時來兩次，只有一次會過。"""
        with self._lock:
            found = next((entry for entry in self._entries if hmac.compare_digest(given.encode(), entry.encode())), None)
            if found is None:
                return False
            self._entries.remove(found)
            return True


def make_server(
    service: ReviewService, port: int = 0, idle_seconds: float = DEFAULT_IDLE_SECONDS, code: str = ""
) -> Tuple[ThreadingHTTPServer, str]:
    """建立只聽 127.0.0.1 的 HTTP 服務，回傳 ``(server, 控制金鑰)``。閒置超過 ``idle_seconds`` 會自己關掉。

    控制金鑰只能用來要新的入口（``POST /api/entry``），不能拿來呼叫其他的端點。
    ``code`` 是這個行程載入的程式的指紋，由 ``/api/ping`` 回報，讓 ``serve`` 分辨執行中的服務是不是舊版。
    """
    keys = _Keys()
    actions: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
        "/api/decision": service.set_decision,
        "/api/draft": service.save_draft,
        "/api/draft/delete": service.delete_draft,
        "/api/viewed": service.set_viewed,
        "/api/theme": service.set_theme,
        "/api/hint": service.dismiss_hint,
        "/api/prerun": service.set_prerun,
        "/api/settings": service.set_settings,
        # 設定的「暫存空間」：現在的樣子（會量大小）、改設定、現在清理
        "/api/storage": service.storage_status,
        "/api/storage/settings": service.set_storage,
        "/api/storage/clean": service.storage_clean,
        # 設定的「排程預先分析」：現況、改設定、現在試跑一次、專案清單
        "/api/schedule": service.schedule_status,
        "/api/schedule/settings": service.set_schedule,
        "/api/schedule/run": service.schedule_run,
        "/api/schedule/project": service.set_schedule_project,
        "/api/connect": service.connect,
        "/api/resolve": service.resolve,
        "/api/refresh": service.refresh,
        "/api/submit": service.submit,
        "/api/merge": service.merge,
        # 問 AI：設定面板、看會附上什麼、停止、刪除（提問本身是串流，另外處理）
        "/api/ai/status": service.ai.status,
        "/api/ai/provider": service.ai.save_provider,
        "/api/ai/models": service.ai.models,
        "/api/ai/choose": service.ai.choose,
        "/api/ai/preview": service.ai.preview,
        "/api/ai/files": service.ai.files,
        "/api/ai/stop": service.ai_stop,
        "/api/ai/delete": service.ai_delete,
        # 回報 bug：寫到一半的內容、會公開的那一份、改回來、送出（給表單網址）、回去修改、複製；
        # 我的回報：看進度、記下看過了、拿掉一則、回覆；記下頁面上的錯誤
        "/api/feedback/state": service.feedback_state,
        "/api/feedback/draft": service.feedback_draft,
        "/api/feedback/preview": service.feedback_preview,
        "/api/feedback/toggle": service.feedback_toggle,
        "/api/feedback/send": service.feedback_send,
        "/api/feedback/unsend": service.feedback_unsend,
        "/api/feedback/copy": service.feedback_copy,
        "/api/feedback/reply": service.feedback_reply,
        "/api/feedback/reply/toggle": service.feedback_reply_toggle,
        "/api/feedback/reply/copy": service.feedback_reply_copy,
        "/api/feedback/status": service.feedback_status,
        "/api/feedback/seen": service.feedback_seen,
        "/api/feedback/remove": service.feedback_remove,
        "/api/feedback/error": service.feedback_error,
        # 登入 GitHub 之後直接公開送出與回覆：會送東西到 GitHub，所以只收從這個頁面來的（一定要有相符的 Origin，見 do_POST）
        "/api/feedback/submit": service.feedback_submit,
        "/api/feedback/reply/send": service.feedback_reply_send,
        "/api/feedback/login": service.feedback_login,
        "/api/feedback/login/poll": service.feedback_login_poll,
        "/api/feedback/login/cancel": service.feedback_login_cancel,
        "/api/feedback/logout": service.feedback_logout,
        # 截圖由使用者自己貼到 GitHub：這裡只查貼好了沒，圖本身不會送到服務。用表單送出的人也要貼，所以沒有登入這個功能時照樣能用
        "/api/feedback/shots/check": service.feedback_shots_check,
        "/api/feedback/shots/drop": service.feedback_shots_drop,
    }
    # 要有登入這個功能才有的端點（約定檔沒有 client ID 時和不存在一樣）
    login_paths = {"/api/feedback/submit", "/api/feedback/reply/send", "/api/feedback/login", "/api/feedback/login/poll",
                   "/api/feedback/login/cancel", "/api/feedback/logout"}
    # 回應是逐行的 JSON、邊產生邊送的端點
    streams: Dict[str, Callable[[Dict[str, Any], Callable[[Dict[str, Any]], None], CancelToken], None]] = {
        "/api/ai/ask": service.ai_ask,
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = SERVICE_NAME
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # noqa: D401 - 不輸出存取紀錄
            """Silence request logging."""

        # -- 驗證
        def _port(self) -> int:
            return self.server.server_address[1]

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in (f"127.0.0.1:{self._port()}", f"localhost:{self._port()}")

        def _origin_ok(self) -> bool:
            """寫入的請求一定要有相符的 ``Origin``：瀏覽器的 POST 一定會帶，沒有帶的就不是從這個頁面來的。"""
            return self.headers.get("Origin") in (f"http://127.0.0.1:{self._port()}", f"http://localhost:{self._port()}")

        def _cookie_name(self) -> str:
            return f"forge_pr_{self._port()}"

        def _authed(self) -> bool:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == self._cookie_name() and hmac.compare_digest(value.encode(), keys.session.encode()):
                    return True
            return False

        # -- 回應
        def _send(self, status: int, body: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.server.last_seen = time.monotonic()  # type: ignore[attr-defined]
            if status == 200 and self._authed():
                service.touch()  # 頁面在用：記下最後使用時間（一小時最多一次）
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            # 不讓別的網頁把這一頁嵌進去：同一台電腦的別的連接埠算同一個網站，cookie 會帶上，蓋一層就能騙人按到送出
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: Dict[str, Any]) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _text(self, status: int, message: str) -> None:
            self._send(status, message.encode("utf-8"), "text/plain; charset=utf-8")

        def _stream(self, run: Callable[[Dict[str, Any], Callable[[Dict[str, Any]], None], CancelToken], None],
                    payload: Dict[str, Any]) -> None:
            """逐行送出 JSON 事件（chunked）。頁面關掉、重新整理或放棄讀取時，連線一斷就取消這次提問。

            斷線有兩種發現的方式：寫入失敗（有資料要送時），以及另一個執行緒每半秒看一次連線有沒有被對方關掉
            （AI 還沒有回任何東西時也發現得到）。取消之後，``pr_ai`` 會收掉對 AI 的連線或命令列工具的子行程。
            """
            self.server.last_seen = time.monotonic()  # type: ignore[attr-defined]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            cancel = CancelToken()
            finished = threading.Event()
            gone = threading.Event()
            write_lock = threading.Lock()

            def lost() -> None:
                gone.set()
                cancel.cancel()

            def emit(event: Dict[str, Any]) -> None:
                if gone.is_set():
                    raise ClientGone()
                data = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                try:
                    with write_lock:
                        self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
                        self.wfile.flush()
                except OSError:
                    lost()
                    raise ClientGone() from None
                self.server.last_seen = time.monotonic()  # type: ignore[attr-defined]

            def watch() -> None:
                connection = self.connection
                while not finished.wait(0.5):
                    try:
                        readable, _, _ = select.select([connection], [], [], 0)
                        if readable and not connection.recv(1, socket.MSG_PEEK):
                            lost()
                            return
                    except (OSError, ValueError):
                        lost()
                        return
                    self.server.last_seen = time.monotonic()  # type: ignore[attr-defined]  # 回答中不算閒置

            threading.Thread(target=watch, daemon=True).start()
            try:
                run(payload, emit, cancel)
            except ClientGone:
                pass
            except Exception:  # noqa: BLE001 - 不把例外的內容送出去；頁面只需要知道沒有完成
                try:
                    emit({"type": "error", "cause": "server", "message": "發生錯誤，這次提問沒有完成。",
                          "detail": "", "status": None, "partial": False, "settings": False})
                except ClientGone:
                    pass
            finally:
                finished.set()
                if gone.is_set():
                    self.close_connection = True
                else:
                    try:
                        with write_lock:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                    except OSError:
                        self.close_connection = True

        # -- 路由
        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._text(403, "拒絕存取。")
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/ping":
                # 不用驗證，所以只回這四項：``serve`` 靠 PR 編號與程式指紋認出執行中的服務（裝在別處的舊版也是），
                # 少回的話舊版會以為沒有服務、再開一個，兩個行程同時寫同一份草稿。登入、帳號、回報的事都不能放進來
                self._json(200, {"ok": True, "service": SERVICE_NAME, "pr": service.number, "code": code})
                return
            if parsed.path in ("/", "/index.html"):
                given = urllib.parse.parse_qs(parsed.query).get("k", [""])[0]
                if given:
                    if not keys.use_entry(given):
                        if self._authed():
                            # 用過的入口再開一次（按了對話裡的舊連結、瀏覽器預先載入過一次）：這個瀏覽器已經有 cookie，直接進頁面
                            self._send(302, b"", "text/plain; charset=utf-8", {"Location": "/"})
                            return
                        self._text(403, "這個連結已經用過或失效了，請回到對話重新開啟 review 頁面。")
                        return
                    # 用 Lax 不用 Strict：Safari 把休眠的分頁叫回來時是「從歷史紀錄載入」，這種載入不送 Strict 的 cookie
                    # （WebKit bug 232666），頁面就會被當成沒登入。Lax 只跟著頂層的 GET 導覽送出；會改東西的請求都是 POST，
                    # 另外有 Origin 與 X-Forge-Request 兩道檢查，所以跨站偽造的請求仍然進不來。
                    cookie = f"{self._cookie_name()}={keys.session}; HttpOnly; SameSite=Lax; Path=/"
                    self._send(302, b"", "text/plain; charset=utf-8", {"Location": "/", "Set-Cookie": cookie})
                    return
                if not self._authed():
                    self._text(403, "請回到對話重新開啟 review 頁面（這個頁面要從對話給的連結進入）。")
                    return
                try:
                    self._send(200, service.page().encode("utf-8"), "text/html; charset=utf-8")
                except Exception as exc:  # noqa: BLE001 - 把原因顯示在頁面上
                    feedback.record_error(f"頁面產生失敗：{exc.__class__.__name__}: {exc}", "review 服務")
                    # 頁面打不開就按不到「回報 bug」：在這裡直接給回報連結（沒有預覽，看起來像內部的名稱直接換掉）
                    link = feedback.report_url_or_none(repo_paths=service.repo_paths(), where="review 頁面",
                                                       state_dirs=[str(service.state_dir)])
                    extra = (f"\n\n要回報這個問題，請打開這個連結，在 GitHub 上看過內容再送出：\n{link}\n{feedback.FORM_TYPING_NOTE}"
                             if link else "")
                    self._text(500, f"頁面產生失敗：{feedback.redact_then_cut(str(exc), 500)}{extra}")
                return
            if parsed.path == "/api/live":
                # Lax 的 cookie 會跟著別的網站發起的頂層導覽送來，所以讀資料的 GET 也要有頁面才會加的自訂標頭
                if not (self._authed() and self.headers.get("X-Forge-Request") == "1"):
                    self._json(403, {"ok": False, "message": "拒絕存取。"})
                    return
                # fresh=1：不用 60 秒的快取，重新向 Gitea 讀（按下「送出 review」時，預設結論要以 Gitea 現在的狀態為準）
                # max_age=<秒>：快取比這個舊才重讀（切回分頁時用 10：使用者可能剛在 Gitea 上解決或回覆了討論）
                query = urllib.parse.parse_qs(parsed.query)
                fresh = query.get("fresh", [""])[0] == "1"
                try:
                    max_age: Optional[float] = float(query["max_age"][0]) if "max_age" in query else None
                except ValueError:
                    max_age = None
                self._json(200, {"ok": True, "live": service.live(force=fresh, max_age=max_age)})
                return
            self._text(404, "找不到。")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/entry":
                # 命令列要一個新的入口（服務已經在執行、要再開一次頁面）。認的是控制金鑰，不是 cookie
                given = self.headers.get("X-Forge-Control", "")
                if not (self._host_ok() and hmac.compare_digest(given.encode(), keys.control.encode())):
                    self._json(403, {"ok": False, "message": "拒絕存取。"})
                    return
                self._json(200, {"ok": True, "entry": keys.new_entry()})
                return
            action = actions.get(parsed.path)
            if parsed.path in login_paths and github_login.client_id() is None:
                action = None  # 沒有登入這個功能：這幾個端點和不存在一樣
            if not (self._host_ok() and self._origin_ok() and self._authed()) or self.headers.get("X-Forge-Request") != "1":
                self._json(403, {"ok": False, "message": "拒絕存取。"})
                return
            stream = streams.get(parsed.path)
            if action is None and stream is None:
                self._json(404, {"ok": False, "message": "找不到。"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_REQUEST_BYTES:
                    self._json(413, {"ok": False, "message": "內容太大。"})
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("payload must be an object")
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"ok": False, "message": "請求的格式不正確。"})
                return
            if stream is not None:
                self._stream(stream, payload)
                return
            assert action is not None
            try:
                self._json(200, action(payload))
            except Exception as exc:  # noqa: BLE001 - 把原因回給頁面，服務本身繼續運作
                # 沒預期到的錯誤：記下來並回傳編號，頁面在錯誤訊息下面放「回報這個錯誤」，帶上的就是這一筆
                ref = feedback.record_error(f"{parsed.path}：{exc.__class__.__name__}: {exc}", "review 服務")
                self._json(500, {"ok": False, "message": f"發生錯誤：{feedback.redact_then_cut(str(exc), 500)}", "error_ref": ref})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.last_seen = time.monotonic()  # type: ignore[attr-defined]

    def watchdog() -> None:
        while True:
            time.sleep(min(30.0, max(0.2, idle_seconds / 4)))
            if time.monotonic() - server.last_seen > idle_seconds:  # type: ignore[attr-defined]
                server.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    return server, keys.control
