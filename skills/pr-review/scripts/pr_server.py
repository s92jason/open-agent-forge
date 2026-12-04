#!/usr/bin/env python3
"""pr-review 的本機 review 服務：讓 review 頁面可以忽略 AI 意見、寫留言草稿，並把一份 review 送到 Gitea。

設計上的幾條界線：

- **只聽 127.0.0.1**，而且每次啟動產生一把金鑰：頁面要帶著金鑰開啟一次（換成 HttpOnly cookie），
  之後的寫入請求還要帶自訂標頭並通過 Host／Origin 檢查，其他網頁無法代替使用者呼叫。
- **token 不進瀏覽器**：送出 review 由這個服務代為呼叫 Gitea，頁面只知道「有沒有連上」。
- **寫入 Gitea 只發生在使用者按下頁面上的按鈕時**：留言先存成本機的草稿，按「送出」才成為一份 review，
  送出前頁面會列出全部內容；「解決討論／重新開啟」則是按下去就生效，可以隨時改回來。
  「合併」只在核准送出之後的同一個視窗裡問，而且能不能合併由這個服務重新向 Gitea 確認，不信任頁面送來的值。
- 草稿、忽略的意見、「已看」與合併的結果存在 PR 的長期狀態目錄（``review.json``），關掉瀏覽器或換一輪都還在。
- 「問 AI」（``/api/ai/*``）由 ``pr_ask.AskService`` 處理：回答只有使用者自己看得到，不會自己變成留言、也不會送到 Gitea。
  提問的回應是逐行的 JSON（``application/x-ndjson``），回答邊產生邊送；頁面關掉時服務會發現連線斷了，停止那次提問。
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pr_config as cfg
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
    set_comment_resolved,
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
    ) -> None:
        """``page_data`` 回傳目前這一輪的頁面資料；``target`` 回傳要連的 Gitea（網址、owner、repo、token）；
        ``render`` 把頁面資料變成 HTML；``remember`` 在讀到 PR 的標題等資訊時被呼叫，讓它們存進長期狀態；
        ``project_id`` 是這個專案在「用過的專案」清單裡的 id，有它頁面才能切換要不要預先分析、記住要問哪一家 AI；
        ``ask_inputs`` 回傳「問 AI」整理附件要的原料（diff、分析、PR 的描述、worktree），沒有時不能問 AI。"""
        self._remember = remember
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
        )

    # ------------------------------------------------------------------ 本機狀態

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

    @staticmethod
    def _thread_roots(comments: List[Dict[str, Any]]) -> Dict[Tuple[str, str, Optional[int]], List[Dict[str, Any]]]:
        """``(路徑, 新舊側, 行號) -> 這一行上每一串討論的第一則留言``。Gitea 把「解決了沒」記在第一則留言上。

        同一行上來自不同 review 的留言，在 Gitea 的檔案頁面合成一串、在對話頁面各自成串，
        所以一行上有幾份 review，就有幾則第一則留言；全部都解決了，這一行才算解決。
        """
        grouped: Dict[Tuple[str, str, Optional[int]], Dict[Any, Dict[str, Any]]] = {}
        for item in comments:
            if not isinstance(item.get("id"), int):
                continue
            per_review = grouped.setdefault((item["path"], item["side"], item["line"]), {})
            first = per_review.get(item["review_id"])
            if first is None or item["id"] < first["id"]:
                per_review[item["review_id"]] = item
        return {key: list(per_review.values()) for key, per_review in grouped.items()}

    def _server_version(self, base: str, token: Optional[str]) -> str:
        """這台 Gitea 的版本；讀到一次就記住（服務的存活時間內不會變）。讀不到時回傳空字串。"""
        if base not in self._versions:
            try:
                self._versions[base] = fetch_server_version(base, token)
            except PrMetadataError:
                return ""
        return self._versions[base]

    # ------------------------------------------------------------------ Gitea 的狀態

    def _remote(self, force: bool = False) -> Dict[str, Any]:
        """連線狀態與 PR 上既有的留言；一分鐘內重複詢問時用快取。"""
        with self._lock:
            if not force and self._remote_cache and time.monotonic() - self._remote_at < REMOTE_TTL_SECONDS:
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
                "message": "",
                "cause": "",
                "token_page": f"{base.rstrip('/')}/user/settings/applications" if base else "",
            }
            info: Dict[str, Any] = {"connection": connection, "comments": [], "reviews": [], "head_sha": "", "pr": None}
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
            connection["plain"] = (
                "" if connection["ok"] else PLAIN_REASONS.get(connection["cause"], "還讀不到這個 PR 在 Gitea 上的資料。")
            )
            self._remote_cache, self._remote_at = info, time.monotonic()
            return info

    def live(self, force: bool = False) -> Dict[str, Any]:
        """頁面需要的即時狀態：連線、既有留言、草稿、忽略的意見與「已看」。"""
        with self._lock:
            data = self._page_data()
            review = self._load()
            remote = self._remote(force)
            index = self._diff_index(data)
            head = (data.get("round") or {}).get("head_sha") or ""
            user = remote["connection"]["user"]
            own_reviews = {item.get("review_id") for item in review["submitted"]}

            roots = self._thread_roots(remote["comments"])
            comments = []
            for item in remote["comments"]:
                lines = index.get((item["path"], item["side"]))
                anchor = "file"
                if item["line"] and lines and item["line"] in lines:
                    if item["commit_id"] == head or _last_hunk_line(item["diff_hunk"]) == lines[item["line"]]:
                        anchor = "line"
                comments.append(
                    {
                        "id": item["id"], "user": item["user"], "body": item["body"], "path": item["path"],
                        "side": item["side"], "line": item["line"],
                        "resolved": all(
                            root["resolved"] for root in roots.get((item["path"], item["side"], item["line"]), [item])
                        ),
                        "created_at": item["created_at"], "url": item["url"], "anchor": anchor,
                        "in_diff": lines is not None,
                        "mine": bool((user and item["user"] == user) or item["review_id"] in own_reviews),
                    }
                )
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
        return self._render(data)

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
        """把一行上的討論標成已解決，或重新開啟。使用者在頁面上按下時立刻對 Gitea 生效，可以再改回來。

        ``id`` 是那一行上任何一則留言；實際要改的是那一行上每一串討論的第一則留言（見 ``_thread_roots``）。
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
            anchor = next((item for item in comments if item["id"] == comment_id), None)
            if anchor is None:
                # 只處理這個 PR 上看得到的留言，不讓頁面指定任意的留言編號
                return {"ok": False, "message": "找不到這則留言，請按「重新讀取」之後再試一次。"}
            try:
                for root in self._thread_roots(comments)[(anchor["path"], anchor["side"], anchor["line"])]:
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

            inline: List[Dict[str, Any]] = []
            general: List[str] = []
            sent: List[Dict[str, Any]] = []
            kept = 0
            for draft in review["drafts"]:
                text = self._final_body(draft)
                if draft.get("line") is None:
                    prefix = f"`{draft['path']}`：" if draft.get("path") else ""
                    general.append(prefix + text)
                    sent.append(draft)
                    continue
                lines = index.get((draft.get("path") or "", draft.get("side") or "new"))
                if lines and draft["line"] in lines:
                    inline.append({"path": draft["path"], "side": draft.get("side") or "new", "line": draft["line"], "body": text})
                    sent.append(draft)
                else:
                    kept += 1
            body = "\n\n".join(part for part in [summary, *general] if part)
            if event == "COMMENT" and not inline and not body:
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
            try:
                result = create_review(base, target["owner"], target["repo"], self.number, token, event, body, head, inline)
            except PrMetadataError as exc:
                return {"ok": False, "message": f"沒有送出。{exc}"}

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
            review["submitted"].append(
                {
                    "at": rs.now_iso(), "round": (data.get("round") or {}).get("number"), "event": event,
                    "review_id": result["id"], "url": result["url"], "comments": len(inline), "head_sha": head,
                    # 作者推了新 commit、使用者仍然送出：他看的不是最新的那一版，所以之後不問合併
                    "forced": forced,
                }
            )
            self._save(review)
            merge = self._merge_offer(target, head) if event == "APPROVED" and not forced else None
            return {
                "ok": True, "url": result["url"], "event": event, "sent": len(inline), "kept": kept,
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


def make_server(
    service: ReviewService, port: int = 0, idle_seconds: float = DEFAULT_IDLE_SECONDS, code: str = ""
) -> Tuple[ThreadingHTTPServer, str]:
    """建立只聽 127.0.0.1 的 HTTP 服務，回傳 ``(server, 金鑰)``。閒置超過 ``idle_seconds`` 會自己關掉。

    ``code`` 是這個行程載入的程式的指紋，由 ``/api/ping`` 回報，讓 ``serve`` 分辨執行中的服務是不是舊版。
    """
    key = secrets.token_urlsafe(24)
    actions: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
        "/api/decision": service.set_decision,
        "/api/draft": service.save_draft,
        "/api/draft/delete": service.delete_draft,
        "/api/viewed": service.set_viewed,
        "/api/theme": service.set_theme,
        "/api/hint": service.dismiss_hint,
        "/api/prerun": service.set_prerun,
        "/api/settings": service.set_settings,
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
    }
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
            origin = self.headers.get("Origin")
            return origin is None or origin in (f"http://127.0.0.1:{self._port()}", f"http://localhost:{self._port()}")

        def _cookie_name(self) -> str:
            return f"forge_pr_{self._port()}"

        def _authed(self) -> bool:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == self._cookie_name() and hmac.compare_digest(value, key):
                    return True
            return False

        # -- 回應
        def _send(self, status: int, body: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.server.last_seen = time.monotonic()  # type: ignore[attr-defined]
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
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
                self._json(200, {"ok": True, "service": SERVICE_NAME, "pr": service.number, "code": code})
                return
            if parsed.path in ("/", "/index.html"):
                given = urllib.parse.parse_qs(parsed.query).get("k", [""])[0]
                if given:
                    if not hmac.compare_digest(given, key):
                        self._text(403, "這個連結已經失效，請回到對話重新開啟 review 頁面。")
                        return
                    # 用 Lax 不用 Strict：Safari 把休眠的分頁叫回來時是「從歷史紀錄載入」，這種載入不送 Strict 的 cookie
                    # （WebKit bug 232666），頁面就會被當成沒登入。Lax 只跟著頂層的 GET 導覽送出；會改東西的請求都是 POST，
                    # 另外有 Origin 與 X-Forge-Request 兩道檢查，所以跨站偽造的請求仍然進不來。
                    cookie = f"{self._cookie_name()}={key}; HttpOnly; SameSite=Lax; Path=/"
                    self._send(302, b"", "text/plain; charset=utf-8", {"Location": "/", "Set-Cookie": cookie})
                    return
                if not self._authed():
                    self._text(403, "請回到對話重新開啟 review 頁面（這個頁面要從對話給的連結進入）。")
                    return
                try:
                    self._send(200, service.page().encode("utf-8"), "text/html; charset=utf-8")
                except Exception as exc:  # noqa: BLE001 - 把原因顯示在頁面上
                    self._text(500, f"頁面產生失敗：{exc}")
                return
            if parsed.path == "/api/live":
                # Lax 的 cookie 會跟著別的網站發起的頂層導覽送來，所以讀資料的 GET 也要有頁面才會加的自訂標頭
                if not (self._authed() and self.headers.get("X-Forge-Request") == "1"):
                    self._json(403, {"ok": False, "message": "拒絕存取。"})
                    return
                # fresh=1：不用 60 秒的快取，重新向 Gitea 讀（按下「送出 review」時，預設結論要以 Gitea 現在的狀態為準）
                fresh = urllib.parse.parse_qs(parsed.query).get("fresh", [""])[0] == "1"
                self._json(200, {"ok": True, "live": service.live(force=fresh)})
                return
            self._text(404, "找不到。")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            action = actions.get(parsed.path)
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
                self._json(500, {"ok": False, "message": f"發生錯誤：{exc}"})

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
    return server, key
