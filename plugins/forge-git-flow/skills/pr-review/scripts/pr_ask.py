#!/usr/bin/env python3
"""review 頁面上的「問 AI」：服務端的端點、問答串的保存，以及一次提問的流程。

``pr_server.ReviewService`` 把 ``/api/ai/*`` 交給這裡的 :class:`AskService`；連接各家 AI 的那一層在 ``pr_ai.py``
（說明在 ``references/ai-providers.md``）。

使用者看到的：在某一行（或一段）、某個檔案、某一則 AI 意見或整個 PR 上問 AI，回答顯示在旁邊，只有自己看得到。
問的時候可以另外附上別的檔案（這個 PR 改到的，或 PR 那一版 git 追蹤的檔案）；追問時也可以再附。
這裡守的界線（需求來源：「問 AI」頁面規格的「服務端的規矩」）：

- **只能問這個服務所屬的那一個 PR**：提問的對象（檔案、行號、意見編號）由這裡對照目前這一輪的 diff 與分析驗證，
  不信任頁面送來的路徑；問答串的編號也要照固定的格式，才拿來組檔名。
- **舊分頁不能問**：會用到 PR 內容的端點（提問、追問、看會附上什麼）都要帶頁面自己這一頁的輪次與 head，
  和服務目前這一輪不同就拒絕。第一批的獨立審查找到過同一類的洞：舊分頁送出的動作被套用在它沒顯示過的新一輪上。
- **專案沒選供應者就不送**：在整理內容之前就先擋下；``pr_ai.ask()`` 本身也會丟出 ``not_selected``。
  公司專案的程式不能因為使用者另外連了個人的供應商就被送過去，所以也不自己挑一個預設。
- **回應不含祕密**：設定的狀態不含 token；送出去的附件（PR 的內容）只存在服務這邊，不回給頁面。
- **有上限**：問題的長度、同時進行的提問數、一串的輪數。取消、逾時與頁面關掉時，由 ``pr_ai`` 收掉連線或子行程。
- **不自動做任何事**：回答不會自己變成留言，也不會送到 Gitea。「轉成留言」只把文字放進頁面的輸入框，
  由使用者改寫後加入待送出；送出時照既有規則標示「AI 輔助審查」（``pr_server`` 的 ``_final_body``）。

問答存在 PR 的長期狀態資料夾（和待送出的留言 ``review.json`` 同一個地方），重新整理、換瀏覽器都還在：

- ``ask_ai.json``：每一串的對象、每一輪的問題與回答、狀態、附了什麼的清單
- ``ask_ai/<串的編號>.json``：第一次整理好的附件（``PreparedContext.to_dict()``）。追問時一個字都不變地沿用，
  Anthropic 的快取才接得上；分開放是因為它可能有上百 KB，不要每存一次問答就重寫一次
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pr_ai
import pr_config as cfg
import pr_state as rs
from pr_ai_types import AiError, CancelToken, EffortFallback, Finished, TextChunk

THREADS_FILE = "ask_ai.json"
CONTEXT_DIR = "ask_ai"
# 一個問題最多幾個字（需求來源：規格「問題的長度有上限」）。一般的問題遠低於這個數字；貼一大段程式進來的請改問那幾行
MAX_QUESTION_CHARS = 4000
# 這個 PR 的頁面同時最多幾個提問在等回答（規格「同一頁同時進行的提問數有上限」）；同一串一次只能有一個
MAX_RUNNING = 3
# 一串最多問幾輪：每一輪追問都會帶上先前的問答，太長的串請開一個新的問題（規格沒寫，見回報）
MAX_TURNS = 20
# 一次最多問幾行（按住 Shift 選的一段）
MAX_LINE_SPAN = 200
# 「附上其他檔案」的選單一次最多列幾個搜尋結果
MAX_FILE_MATCHES = 30
# 「會附上什麼」整理好的附件，送出時直接沿用：使用者看到的就是送出去的
PREVIEW_TTL_SECONDS = 600.0
PREVIEW_CACHE_SIZE = 16
# 這些原因的下一步是到「設定」改（換 token、選一家、換模型、改網址、調低內容上限）：頁面在錯誤下面放「打開設定」
SETTINGS_CAUSES = frozenset({
    "not_configured", "not_selected", "unknown_provider", "auth", "model_not_found", "too_long", "bad_url", "redirected",
    "effort_rejected",
})
# 追問時，先前沒有回答完的那一輪後面加上這一句，免得 AI 以為那是完整的回答
PARTIAL_NOTE = "（這個回答沒有完成）"
# 服務在回答途中被結束（例如閒置逾時、重新啟動）：檔案裡還記著「回答中」的那一輪，照實說沒有完成
LOST_MESSAGE = "這次提問沒有完成：服務在回答途中停止了。可以再問一次。"
_THREAD_ID = re.compile(r"q[1-9][0-9]{0,6}")


class ClientGone(Exception):
    """頁面那一端的連線已經斷了（分頁關掉、重新整理、或放棄讀取）。"""


def _error(cause: str, message: str, **extra: Any) -> Dict[str, Any]:
    """給頁面的錯誤事件，形狀和 ``AiError.to_dict()`` 一樣；``settings`` 為 True 時頁面附上「打開設定」。"""
    payload: Dict[str, Any] = {"type": "error", "cause": cause, "message": message, "detail": "", "status": None, "partial": False}
    payload.update(extra)
    payload["settings"] = cause in SETTINGS_CAUSES
    return payload


def _ai_error(exc: AiError) -> Dict[str, Any]:
    return {**exc.to_dict(), "settings": exc.cause in SETTINGS_CAUSES, "stale": exc.cause == "stale"}


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_THREAD_ID.fullmatch(value))


def _public_manifest(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """附了什麼的清單裡給頁面看的部分：段落的名稱與大小、省略與縮小了什麼、遮了幾處。不含附件的內容。"""
    sections = []
    for item in manifest.get("sections") or []:
        if isinstance(item, dict):
            sections.append({
                "label": str(item.get("label") or ""), "tokens": int(item.get("tokens") or 0),
                "status": str(item.get("status") or ""), "note": str(item.get("note") or ""),
            })
    redactions = manifest.get("redactions") if isinstance(manifest.get("redactions"), dict) else {}
    return {
        "budget_tokens": int(manifest.get("budget_tokens") or 0),
        "total_tokens": int(manifest.get("total_tokens") or 0),
        "sections": sections,
        "omitted": [str(label) for label in manifest.get("omitted") or []],
        "redactions": int(redactions.get("count") or 0),
        "summary": [str(line) for line in manifest.get("summary") or []],
        "no_full_files": manifest.get("no_full_files") is True,
    }


def _history(thread: Dict[str, Any]) -> List[Tuple[str, str]]:
    """追問時帶上的先前問答：只帶有回答的輪次；沒有回答完的在後面註明。"""
    pairs: List[Tuple[str, str]] = []
    for turn in thread.get("turns") or []:
        answer = str(turn.get("answer") or "")
        if not answer.strip():
            continue
        if turn.get("status") != "done":
            answer = f"{answer}\n\n{PARTIAL_NOTE}"
        pairs.append((str(turn.get("question") or ""), answer))
    return pairs


class AskService:
    """一個 PR 的「問 AI」。HTTP 層驗證請求之後呼叫這裡的方法；回傳的 dict 直接轉成 JSON 送給頁面。

    ``page_data`` 回傳目前這一輪的頁面資料（diff、分析、輪次）；``inputs`` 回傳整理附件要的原料
    （``diff``、驗證過的 ``analysis``、PR 的標題與描述、worktree，以及它們屬於第幾輪）；
    ``is_current`` 判斷頁面帶來的輪次與 head 是不是目前這一輪；``diff_index`` 把頁面資料變成
    ``(路徑, 新舊側) -> {行號: 內容}``。
    """

    def __init__(
        self,
        *,
        state_dir: Path,
        project_id: str,
        page_data: Callable[[], Dict[str, Any]],
        inputs: Optional[Callable[[], Optional[Dict[str, Any]]]],
        is_current: Callable[[Dict[str, Any], Dict[str, Any]], bool],
        stale_message: str,
        diff_index: Callable[[Dict[str, Any]], Dict[Tuple[str, str], Dict[int, str]]],
        projects: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> None:
        self._state_dir = state_dir
        self._project_id = project_id
        self._page_data = page_data
        self._inputs = inputs
        self._is_current = is_current
        self._stale_message = stale_message
        self._diff_index = diff_index
        # 用過的每個專案（設定面板的「每個專案問哪一家」）：[{"id", "name", "path"}]，由呼叫端從專案清單整理
        self._projects = projects
        self._lock = threading.RLock()  # 問答檔與「回答中」的登記
        self._running: Dict[str, CancelToken] = {}
        self._previews: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
        # PR 那一版 git 追蹤的檔案（附上其他檔案時的選單與驗證用）：(worktree, head) -> 路徑清單
        self._tracked_cache: Optional[Tuple[Tuple[str, str], List[str]]] = None

    # ------------------------------------------------------------------ 保存

    def _threads_path(self) -> Path:
        return self._state_dir / THREADS_FILE

    def _context_path(self, thread_id: str) -> Path:
        # 編號一定先經過 _valid_id：頁面送來的字串不能變成任意的檔名
        assert _valid_id(thread_id)
        return self._state_dir / CONTEXT_DIR / f"{thread_id}.json"

    def _load(self) -> Dict[str, Any]:
        raw = rs.read_json(self._threads_path())
        data = raw if isinstance(raw, dict) else {}
        threads = [
            item for item in data.get("threads") or []
            if isinstance(item, dict) and _valid_id(item.get("id")) and isinstance(item.get("turns"), list)
        ]
        number = data.get("next")
        return {"version": 1, "next": number if isinstance(number, int) and number > 0 else 1, "threads": threads}

    def _save(self, data: Dict[str, Any]) -> None:
        rs.write_json_atomic(self._threads_path(), data)

    def _thread(self, thread_id: Any) -> Optional[Dict[str, Any]]:
        if not _valid_id(thread_id):
            return None
        with self._lock:
            return next((item for item in self._load()["threads"] if item["id"] == thread_id), None)

    def had_thread(self, thread_id: Any) -> bool:
        """有沒有過這一串問答（「轉成留言」的草稿要指到真的問過的一串）。

        已經刪掉的也算：字還是 AI 的回答改寫的，留言照樣加得進待送出、照樣標示；編號不重複使用，不會指到別的一串。
        """
        if not _valid_id(thread_id):
            return False
        with self._lock:
            return int(thread_id[1:]) < self._load()["next"]

    def _reserve_id(self) -> str:
        """新的一串的編號。編號不重複使用：刪掉的 q3 不會變成另一串，舊分頁送來的 q3 不會指到別的問答。"""
        with self._lock:
            data = self._load()
            number = data["next"]
            used = {item["id"] for item in data["threads"]}
            while f"q{number}" in used:
                number += 1
            data["next"] = number + 1
            self._save(data)
            return f"q{number}"

    def _read_context(self, thread_id: str) -> "pr_ai.PreparedContext":
        try:
            return pr_ai.PreparedContext.from_dict(rs.read_json(self._context_path(thread_id)) or {})
        except ValueError as exc:
            raise AiError("bad_target", "這一串第一次附上的內容讀不到了，請開一個新的問題。") from exc

    # ------------------------------------------------------------------ 對象

    def _validate_target(self, raw: Any, data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """對照目前這一輪的資料驗證提問的對象；回傳 ``(給 build_context 的對象, 存起來的對象)``。

        頁面會送四種對象：某幾行（``lines``）、某個檔案（``file``）、某一則 AI 意見（``finding``）、整個 PR（``pr``）。
        """
        kind = raw.get("kind") if isinstance(raw, dict) else None
        if kind == "pr":
            return {"kind": "pr"}, {"kind": "pr"}
        if kind == "file":
            path = raw.get("path")
            if not isinstance(path, str) or not path:
                raise AiError("bad_target", "沒有指定要問哪個檔案。")
            index = self._diff_index(data)
            if (path, "new") not in index and (path, "old") not in index:
                raise AiError("bad_target", "這個檔案不在這個 PR 的變更裡。")
            return {"kind": "file", "path": path}, {"kind": "file", "path": path}
        if kind == "lines":
            path, side = raw.get("path"), ("old" if raw.get("side") == "old" else "new")
            line, end = raw.get("line"), raw.get("end_line", raw.get("line"))
            if not isinstance(path, str) or not path:
                raise AiError("bad_target", "沒有指定要問哪個檔案。")
            if any(isinstance(n, bool) or not isinstance(n, int) for n in (line, end)) or line < 1 or end < line:
                raise AiError("bad_target", "行號不正確。")
            if end - line >= MAX_LINE_SPAN:
                raise AiError("bad_target", f"一次最多問 {MAX_LINE_SPAN} 行。")
            lines = self._diff_index(data).get((path, side))
            if lines is None:
                raise AiError("bad_target", "這個檔案不在這個 PR 的變更裡。")
            if line not in lines or end not in lines:
                raise AiError("bad_target", "這一行不在目前的 diff 裡，請重新整理頁面。")
            target = {"kind": "lines", "path": path, "side": side, "line": line, "end_line": end}
            return target, {**target, "line_text": lines[line], "end_text": lines[end]}
        if kind == "finding":
            finding_id = raw.get("id")
            findings = (data.get("analysis") or {}).get("findings") or []
            finding = next((item for item in findings if isinstance(item, dict) and item.get("id") == finding_id), None)
            if finding is None:
                raise AiError("bad_target", "找不到這則 AI 意見，請重新整理頁面。")
            # 同一輪重新分析之後，編號可能換給別的意見：頁面一定要帶它看到的標題，而且要對得上
            if not isinstance(raw.get("title"), str) or raw["title"] != str(finding.get("title") or ""):
                raise AiError("bad_target", "這則 AI 意見已經更新過，請重新整理頁面再問。")
            stored = {"kind": "finding", "id": finding_id, "title": str(finding.get("title") or "")}
            for key in ("path", "side", "line", "end_line", "anchor"):
                if finding.get(key) is not None:
                    stored[key] = finding[key]
            return {"kind": "finding", "id": finding_id}, stored
        raise AiError("bad_target", "不認得要問的對象。")

    @staticmethod
    def _anchor(thread: Dict[str, Any], index: Dict[Tuple[str, str], Dict[int, str]],
                findings: Dict[Any, Dict[str, Any]], round_no: Any) -> str:
        """這一串現在顯示在哪裡：

        - ``line``：問的那一行還在 diff 裡（同一輪，或換了一輪但那一行的內容沒變）
        - ``file``：檔案還在，但那一行已經改了（照既有留言「那一行已經改了」的做法，放在檔案的最上面）
        - ``finding``：問的那則 AI 意見還在（編號與標題都對得上）
        - ``whole``：問整個檔案，那個檔案還在這一輪的變更裡（放在那個檔案的最上面）
        - ``pr``：整個 PR 的提問
        - ``gone``：檔案不在這一輪的變更裡、或意見已經不在了；放在「問 AI」區塊，照樣找得到
        """
        target = thread.get("target") or {}
        kind = target.get("kind")
        if kind == "pr":
            return "pr"
        if kind == "file":
            path = str(target.get("path") or "")
            return "whole" if (path, "new") in index or (path, "old") in index else "gone"
        if kind == "lines":
            lines = index.get((str(target.get("path") or ""), "old" if target.get("side") == "old" else "new"))
            if lines is None:
                return "gone"
            line, end = target.get("line"), target.get("end_line") or target.get("line")
            if line in lines and end in lines and (thread.get("round") == round_no or (
                    lines[line] == target.get("line_text")
                    and (end == line or "end_text" not in target or lines[end] == target.get("end_text")))):
                return "line"
            return "file"
        if kind == "finding":
            finding = findings.get(target.get("id"))
            if finding is not None and str(finding.get("title") or "") == str(target.get("title") or ""):
                return "finding"
            return "gone"
        return "gone"

    # ------------------------------------------------------------------ 給頁面看的形狀

    def _public(self, thread: Dict[str, Any], anchor: str, running: bool) -> Dict[str, Any]:
        """一串問答給頁面的樣子：不含附件的內容，只有清單。"""
        turns = []
        for turn in thread.get("turns") or []:
            status = str(turn.get("status") or "done")
            error = turn.get("error") if isinstance(turn.get("error"), dict) else None
            if status == "running" and not running:
                status = "error"
                error = {"cause": "interrupted", "message": LOST_MESSAGE, "detail": "", "status": None}
            if error is not None:
                # 頁面依它決定要不要在錯誤下面放「打開設定」（換 token、選一家、換模型…）
                error = {**error, "settings": error.get("cause") in SETTINGS_CAUSES}
            turns.append({
                "n": turn.get("n"), "question": str(turn.get("question") or ""), "answer": str(turn.get("answer") or ""),
                "status": status, "provider": str(turn.get("provider") or ""),
                "provider_name": str(turn.get("provider_name") or ""), "model": str(turn.get("model") or ""),
                # 這一輪用的 Effort（空字串＝照預設）；模型不收而改用預設再問時，effort_fallback 是原本選的那一級
                "effort": str(turn.get("effort") or ""), "effort_fallback": str(turn.get("effort_fallback") or ""),
                "stop_reason": str(turn.get("stop_reason") or ""), "stop_label": str(turn.get("stop_label") or ""),
                "error": error, "at": str(turn.get("at") or ""),
                "files": [str(path) for path in turn.get("files") or []],
            })
        target = {key: value for key, value in (thread.get("target") or {}).items() if key not in ("line_text", "end_text")}
        return {
            "id": thread["id"], "target": target, "label": str(thread.get("label") or ""), "anchor": anchor,
            "round": thread.get("round"), "created_at": str(thread.get("created_at") or ""),
            "running": running, "manifest": thread.get("manifest") or {}, "turns": turns,
            "files": [str(path) for path in thread.get("files") or []],
        }

    def live_threads(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """這個 PR 的每一串問答（``live`` 的 ``ai_threads``），依建立的先後排列。"""
        with self._lock:
            threads = self._load()["threads"]
            running = set(self._running)
        index = self._diff_index(data)
        findings = {
            item.get("id"): item for item in ((data.get("analysis") or {}).get("findings") or []) if isinstance(item, dict)
        }
        round_no = (data.get("round") or {}).get("number")
        return [self._public(item, self._anchor(item, index, findings, round_no), item["id"] in running) for item in threads]

    def _summary(self, thread_id: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return next((item for item in self.live_threads(data) if item["id"] == thread_id), None)

    # ------------------------------------------------------------------ 設定面板

    def _choice(self) -> Optional[Dict[str, str]]:
        """這個專案選的那一家（顯示名稱與模型，不含祕密）；還沒選時 None。"""
        provider_id = pr_ai.chosen_provider(self._project_id) if self._project_id else None
        return pr_ai.provider_summary(provider_id) if provider_id else None

    def page_state(self) -> Dict[str, Any]:
        """頁面一打開就要知道的：這個專案選了哪一家、連接了哪幾家（「會送到」的選單）。

        不執行命令列工具的 ``--version``（開頁面要快）；設定面板打開時才查完整的狀態。
        """
        base: Dict[str, Any] = {
            "project": bool(self._project_id), "selected": None, "providers": [],
            "max_question": MAX_QUESTION_CHARS, "problem": "", "max_files": pr_ai.MAX_EXTRA_FILES,
        }
        try:
            status = pr_ai.provider_status(self._project_id or None, check_cli=False)
        except Exception:  # noqa: BLE001 - 設定檔壞了也不能讓整個頁面打不開
            base["problem"] = "讀不到問 AI 的設定。"
            return base
        base["selected"] = status["selected"]
        base["providers"] = [
            {key: row.get(key) for key in ("id", "name", "transport", "configured", "ready", "missing", "model", "effort", "efforts")}
            for row in status["providers"]
        ]
        return base

    def _project_rows(self) -> List[Dict[str, Any]]:
        """設定面板的「每個專案問哪一家」：用過的每個專案、選了哪一家；這個專案排第一並標明。"""
        try:
            listed = list(self._projects()) if self._projects else []
        except Exception:  # noqa: BLE001 - 讀不到專案清單只影響這一份清單
            listed = []
        rows = [
            {"id": item["id"], "name": item.get("name") or "", "path": item.get("path") or "",
             "current": item["id"] == self._project_id, "provider": pr_ai.chosen_provider(item["id"])}
            for item in listed if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
        rows.sort(key=lambda row: not row["current"])
        return rows

    def status(self, _payload: Dict[str, Any]) -> Dict[str, Any]:
        """設定面板的完整狀態：每一家連接了沒、網址、模型、命令列工具裝了沒與版本。不含任何 token。"""
        status = pr_ai.provider_status(self._project_id or None, check_cli=True)
        default, low, high = pr_ai.LIMITS["max_context_tokens"]
        projects = self._project_rows()
        names = {row["id"]: row["name"] for row in projects}
        for row in status["providers"]:
            # 每一家底下寫「正在用的專案」：選同一家的專案共用這一組模型與 Effort
            row["used_by"] = [names[pid] for pid in pr_ai.projects_using(row["id"]) if pid in names]
        timeout_default, timeout_low, timeout_high = pr_ai.LIMITS["timeout_seconds"]
        return {
            "ok": True, "project": bool(self._project_id), "selected": status["selected"], "providers": status["providers"],
            "projects": projects,
            "limits": {"max_context_tokens": {"default": default, "min": low, "max": high},
                       "timeout_seconds": {"default": timeout_default, "min": timeout_low, "max": timeout_high,
                                           "choices": list(pr_ai.TIMEOUT_CHOICES)}},
            # token 存在哪裡（鑰匙圈，或改用檔案時的那個檔）：設定面板照實寫
            "store": cfg.store_label(cfg.load_config()),
            "max_question": MAX_QUESTION_CHARS,
        }

    def save_provider(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """連接、修改或移除一家。token 只從這裡進來、存進鑰匙圈；回應裡不會有它。

        ``token`` 是新貼上的 token（空的代表不改）；``remove_token`` 為 True 時刪掉已存的；``remove`` 為 True 時整個移除。
        """
        provider_id = payload.get("id")
        if not isinstance(provider_id, str) or pr_ai.get_provider(provider_id) is None:
            return {"ok": False, "message": "不認得這一家。"}
        if payload.get("remove") is True:
            used = pr_ai.projects_using(provider_id)
            pr_ai.remove_provider(provider_id)
            name = pr_ai.get_provider(provider_id).name
            notice = f"已移除「{name}」。" + (
                f"原本選了它的 {len(used)} 個專案（{'包含這一個' if self._project_id in used else '不含這一個'}）都回到「還沒選」，要問之前請重新選。"
                if used else ""
            )
            return {"ok": True, "removed": True, "notice": notice, "ai": self.page_state()}
        fields: Dict[str, Any] = {}
        for key in ("base_url", "model"):
            if key in payload:
                if not isinstance(payload[key], str):
                    return {"ok": False, "message": "設定的格式不對。"}
                fields[key] = payload[key]
        if payload.get("remove_token") is True:
            fields["token"] = ""
        elif isinstance(payload.get("token"), str) and payload["token"].strip():
            fields["token"] = payload["token"]
        for key in ("max_context_tokens", "timeout_seconds"):
            if key in payload:
                fields[key] = payload[key]
        if "effort" in payload:
            if not isinstance(payload["effort"], str):
                return {"ok": False, "message": "設定的格式不對。"}
            fields["effort"] = payload["effort"]
        try:
            row = pr_ai.save_provider(provider_id, **fields)
        except AiError as exc:
            # 訊息由連接層保證不含 token
            return {"ok": False, "message": str(exc)}
        used = row.pop("used_by_projects", [])
        notice = ""
        others = [project for project in used if project != self._project_id]
        if others and ("base_url" in fields or "token" in fields):
            notice = f"另外有 {len(others)} 個專案也選了「{row['name']}」，之後它們的提問也會照這個設定送出。"
        return {"ok": True, "row": row, "notice": notice, "ai": self.page_state()}

    def models(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """查某一家的模型清單；查不到不算錯（``manual`` 為 True，頁面讓使用者自己填）。"""
        provider_id = payload.get("id")
        if not isinstance(provider_id, str):
            return {"ok": False, "message": "不認得這一家。"}
        return {"ok": True, **pr_ai.list_models(provider_id, refresh=payload.get("refresh") is True)}

    def choose(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """某個專案要問哪一家（``provider`` 是 None 代表回到「還沒選」）。每個專案各自選。

        ``project`` 省略時是這個專案；給了的話只能是「用過的專案」清單上的（設定面板的「每個專案問哪一家」），
        不能替清單以外的任何資料夾指定要送到哪裡。
        """
        project_id = payload.get("project", self._project_id)
        if project_id != self._project_id and not any(row["id"] == project_id for row in self._project_rows()):
            return {"ok": False, "message": "只能替用過的專案選。"}
        if not isinstance(project_id, str) or not project_id:
            return {"ok": False, "message": "認不出這個專案，沒辦法記住要問哪一家。"}
        provider_id = payload.get("provider")
        if provider_id is not None and not isinstance(provider_id, str):
            return {"ok": False, "message": "不認得這一家。"}
        try:
            pr_ai.choose_provider(project_id, provider_id)
        except AiError as exc:
            return {"ok": False, "message": str(exc)}
        with self._lock:
            self._previews.clear()  # 內容上限跟著選的那一家走
        return {"ok": True, "ai": self.page_state()}

    # ------------------------------------------------------------------ 另外附上的檔案

    def _tracked(self, inputs: Optional[Dict[str, Any]]) -> List[str]:
        """PR 那一版 git 追蹤的檔案；沒有 worktree 時是空的（那時只能附這個 PR 改到的檔案）。"""
        if not inputs or not inputs.get("worktree"):
            return []
        key = (str(inputs.get("worktree")), str(inputs.get("head_sha") or ""))
        with self._lock:
            if self._tracked_cache and self._tracked_cache[0] == key:
                return self._tracked_cache[1]
        files = pr_ai.list_tracked_files(inputs.get("worktree"))
        with self._lock:
            self._tracked_cache = (key, files)
        return files

    def _validate_files(self, raw: Any, data: Dict[str, Any]) -> List[str]:
        """另外附上的檔案：只收這個 PR 改到的，或 PR 那一版 git 追蹤的檔案。頁面送來的路徑不直接拿去讀，
        讀的時候還有 worktree 的邊界檢查（``pr_ai_context._safe_path``）。"""
        if raw is None or raw == []:
            return []
        if not isinstance(raw, list) or not all(isinstance(item, str) and item and "\0" not in item for item in raw):
            raise AiError("bad_target", "附上的檔案格式不對。")
        if len(raw) > pr_ai.MAX_EXTRA_FILES:
            raise AiError("bad_target", f"另外附上的檔案最多 {pr_ai.MAX_EXTRA_FILES} 個。")
        changed = {str(item.get("path")) for item in data.get("files") or [] if isinstance(item, dict)}
        tracked: Optional[set] = None
        for path in raw:
            if path in changed:
                continue
            if tracked is None:
                tracked = set(self._tracked(self._inputs() if self._inputs else None))
            if path not in tracked:
                raise AiError("bad_target", f"專案裡找不到「{path[:200]}」，或 PR 這一版沒有這個檔案。")
        return list(dict.fromkeys(raw))

    def files(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """「附上其他檔案」的選單：這個 PR 改到的檔案，以及照名稱搜尋 PR 那一版 git 追蹤的檔案（只回路徑，不讀內容）。

        搜尋的字用空白分開時，每一段都要出現在路徑裡；檔名開頭就對上的排前面。
        """
        data = self._page_data()
        changed = [str(item.get("path")) for item in data.get("files") or [] if isinstance(item, dict) and item.get("path")]
        query = payload.get("query")
        terms = query.strip().lower()[:200].split() if isinstance(query, str) else []
        tracked = self._tracked(self._inputs() if self._inputs else None)
        matches: List[str] = []
        if terms:
            scored = []
            for path in tracked:
                lower = path.lower()
                if not all(term in lower for term in terms):
                    continue
                name = lower.rsplit("/", 1)[-1]
                rank = 0 if name.startswith(terms[0]) else 1 if terms[0] in name else 2
                scored.append((rank, len(path), path))
            matches = [path for _, _, path in sorted(scored)[:MAX_FILE_MATCHES]]
        return {"ok": True, "changed": changed, "matches": matches, "searchable": bool(tracked), "max": pr_ai.MAX_EXTRA_FILES}

    def _extend(self, prepared: "pr_ai.PreparedContext", files: List[str], data: Dict[str, Any],
                thread_round: Any = None) -> Tuple["pr_ai.PreparedContext", List[str]]:
        """追問時另外附上的檔案接在既有附件的後面（先前的附件一個字都不動）。

        這一串是較早的一輪問的時候，新附的是目前這一輪的內容，和前面的附件不是同一版：寫明，AI 與使用者才不會搞混。
        """
        inputs = self._inputs() if self._inputs else None
        if not inputs:
            raise AiError("bad_target", "讀不到這個 PR 的內容，請回到對話重新開啟 review 頁面。")
        if inputs.get("round") != (data.get("round") or {}).get("number"):
            raise AiError("stale", self._stale_message)
        limit = pr_ai.context_limit(self._project_id) if self._project_id else pr_ai.DEFAULT_MAX_CONTEXT_TOKENS
        current = inputs.get("round")
        note = (f"這次附上的是第 {current} 輪（目前這一輪）的內容；前面的附件是第 {thread_round} 輪準備的，兩邊可能不是同一版。"
                if thread_round is not None and thread_round != current else "")
        return pr_ai.extend_context(prepared, diff=inputs.get("diff") or {}, worktree=inputs.get("worktree"),
                                    extra_files=files, max_tokens=limit, note=note)

    # ------------------------------------------------------------------ 整理附件

    def _prepared(self, target: Dict[str, Any], data: Dict[str, Any], files: Optional[List[str]] = None) -> "pr_ai.PreparedContext":
        """整理這個對象要附上的內容；原料（diff、分析、PR 的描述、worktree）與上限都沒變時，十分鐘內沿用
        （「會附上什麼」看到的就是送出去的）。

        快取的鍵包含原料的指紋：同一輪重新分析（``prepare --fresh``）時意見會從 f1 重新編號，
        只看對象與輪次的話，會把舊的那一則意見送出去（需求來源：獨立複查第 1 則）。
        """
        limit = pr_ai.context_limit(self._project_id) if self._project_id else pr_ai.DEFAULT_MAX_CONTEXT_TOKENS
        shown = data.get("round") or {}
        inputs = self._inputs() if self._inputs else None
        if not inputs:
            raise AiError("bad_target", "讀不到這個 PR 的內容，請回到對話重新開啟 review 頁面。")
        if inputs.get("round") != shown.get("number"):
            # 頁面的輪次剛通過檢查、原料卻已經是別的一輪（例如正在準備新的一輪）：和舊分頁一樣請使用者重新整理
            raise AiError("stale", self._stale_message)
        fingerprint = hashlib.sha256(json.dumps(
            [inputs.get(key) for key in ("diff", "analysis", "title", "body", "number", "worktree", "head_sha")],
            sort_keys=True, ensure_ascii=False, default=str,
        ).encode("utf-8")).hexdigest()
        key = json.dumps([target, files or [], shown.get("number"), shown.get("head_sha"), limit, fingerprint], sort_keys=True)
        now = time.monotonic()
        with self._lock:
            hit = self._previews.get(key)
            if hit and now - hit[0] < PREVIEW_TTL_SECONDS:
                self._previews.move_to_end(key)
                return hit[1]
        prepared = pr_ai.build_context(
            diff=inputs.get("diff") or {}, analysis=inputs.get("analysis"), pr_title=str(inputs.get("title") or ""),
            pr_body=str(inputs.get("body") or ""), pr_number=inputs.get("number"), worktree=inputs.get("worktree"),
            target=target, max_tokens=limit, extra_files=files or [],
        )
        with self._lock:
            self._previews[key] = (now, prepared)
            while len(self._previews) > PREVIEW_CACHE_SIZE:
                self._previews.popitem(last=False)
        return prepared

    def preview(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """送出之前看得到會附上什麼。新的問題整理一次附件；追問沿用第一次的附件，另外說明會帶上幾輪先前的問答。"""
        data = self._page_data()
        if not self._is_current(payload, data):
            return {"ok": False, "stale": True, "message": self._stale_message}
        thread_id = payload.get("thread")
        try:
            if thread_id is not None:
                thread = self._thread(thread_id)
                if thread is None:
                    return {"ok": False, "message": "找不到這一串問答，可能已經刪掉了。"}
                prepared = self._read_context(thread["id"])
                manifest = thread.get("manifest") or {}
                files = self._validate_files(payload.get("files"), data)
                if files:
                    # 追問時另外附上檔案：看到的是加上去之後的樣子
                    prepared, _added = self._extend(prepared, files, data, thread.get("round"))
                    manifest = _public_manifest(prepared.manifest)
                _, extra = prepared.request("", _history(thread))
                return {
                    "ok": True, "manifest": manifest, "provider": self._choice(),
                    "history": {"turns": extra["history_turns"], "tokens": extra["history_tokens"]},
                    # 追問沿用第一次的附件：那一串是較早的一輪問的，附上的就是那一輪的內容，頁面要寫出來（獨立複查第 4 則）
                    "rounds": {"thread": thread.get("round"), "current": (data.get("round") or {}).get("number")},
                }
            target, _ = self._validate_target(payload.get("target"), data)
            prepared = self._prepared(target, data, self._validate_files(payload.get("files"), data))
        except AiError as exc:
            return {"ok": False, "message": str(exc), "stale": exc.cause == "stale"}
        return {"ok": True, "manifest": _public_manifest(prepared.manifest), "provider": self._choice(), "history": None}

    # ------------------------------------------------------------------ 提問

    def ask(self, payload: Dict[str, Any], emit: Callable[[Dict[str, Any]], None], cancel: CancelToken) -> None:
        """問一次（新的問題或追問），把事件一個一個交給 ``emit``（HTTP 層逐行送給頁面）。

        事件依序是：``accepted``（這一串的編號，頁面按「停止」用）→ ``start``（已經送出，附這一串的樣子）→
        ``text``…→ ``done`` 或 ``error`` → ``saved``（存好之後這一串的樣子）。送出之前就擋下的情況只有一個 ``error``。
        ``cancel`` 由 HTTP 層建立：頁面關掉或連線斷了，它會被取消，``pr_ai`` 跟著收掉連線或子行程。
        """
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip():
            emit(_error("bad_request", "問題是空的。"))
            return
        question = question.strip()
        if len(question) > MAX_QUESTION_CHARS:
            emit(_error("bad_request", f"問題太長了：最多 {MAX_QUESTION_CHARS:,} 個字。要問一大段程式，請改問那幾行。"))
            return
        data = self._page_data()
        if not self._is_current(payload, data):
            emit(_error("stale", self._stale_message, stale=True))
            return
        choice = self._choice()
        if choice is None:
            # 沒選過就不送，也不自己挑一家（公司的專案不能因為另外連了個人的供應商就被送過去）
            emit(_error("not_selected", "這個專案還沒有選要問哪一家 AI。請先選一家，之後會記住；不同專案要各自選。",
                        ai=self.page_state()))
            return
        if payload.get("provider") != choice["id"]:
            # 頁面寫的「會送到」要和實際送出的是同一家：別的分頁可能已經把這個專案改成另一家（獨立複查第 2 則）。
            # 和輪次一樣，頁面一律帶著它顯示的那一家，對不上（或沒帶）就不送，附上現在的狀態讓頁面更新
            emit(_error("provider_changed", f"這個專案要問的 AI 已經改成「{choice['name']}」了（可能是在別的分頁改的）。"
                        "請看一下「會送到」，再送出一次。", ai=self.page_state()))
            return

        follow = payload.get("thread")
        thread: Optional[Dict[str, Any]] = None
        target: Dict[str, Any] = {}
        stored: Dict[str, Any] = {}
        if follow is not None:
            thread = self._thread(follow)
            if thread is None:
                emit(_error("bad_target", "找不到這一串問答，可能已經刪掉了。"))
                return
            if len(thread["turns"]) >= MAX_TURNS:
                emit(_error("bad_request", f"這一串已經問了 {MAX_TURNS} 輪。請在頁面上開一個新的問題。"))
                return
        else:
            try:
                target, stored = self._validate_target(payload.get("target"), data)
            except AiError as exc:
                emit(_ai_error(exc))
                return
        try:
            files = self._validate_files(payload.get("files"), data)
        except AiError as exc:
            emit(_ai_error(exc))
            return

        with self._lock:
            if len(self._running) >= MAX_RUNNING:
                emit(_error("busy", f"同時最多問 {MAX_RUNNING} 個問題。等其中一個回答完，或按「停止」。"))
                return
            if follow is not None and follow in self._running:
                emit(_error("busy", "這一串還在回答。等它回答完，或按「停止」。"))
                return
            thread_id = follow if follow is not None else self._reserve_id()
            self._running[thread_id] = cancel

        turn: Optional[Dict[str, Any]] = None
        try:
            emit({"type": "accepted", "thread": thread_id})
            added: List[str] = []
            if thread is None:
                prepared = self._prepared(target, data, files)
                added = list(prepared.manifest.get("attached") or [])
            else:
                prepared = self._read_context(thread_id)
                if files:
                    prepared, added = self._extend(prepared, files, data, thread.get("round"))
            request, _ = prepared.request(question, _history(thread) if thread else [])
            cancel.raise_if_cancelled()  # 整理附件的期間按了停止或關掉頁面：什麼都不送
            events = pr_ai.ask(self._project_id, request, cancel)  # 設定有問題時在這裡丟出，還沒送出任何東西
            turn = {
                "question": question, "answer": "", "status": "running", "provider": choice["id"],
                "provider_name": choice["name"], "model": choice["model"], "effort": choice.get("effort") or "",
                "at": rs.now_iso(), "files": added,
            }
            self._start_turn(thread_id, thread is None, stored, prepared, data, turn, extended=bool(added) and thread is not None)
            emit({"type": "start", "thread": self._summary(thread_id, data)})
            parts: List[str] = []
            try:
                for event in events:
                    if isinstance(event, TextChunk):
                        parts.append(event.text)
                    elif isinstance(event, Finished):
                        turn.update(status="done", stop_reason=event.stop_reason, stop_label=event.stop_label)
                    elif isinstance(event, EffortFallback):
                        # 模型不收選的那一級：已經改用預設再問一次，回答上方要註明
                        turn.update(effort_fallback=event.effort, effort="")
                        parts.clear()
                    emit(event.to_dict())
            finally:
                turn["answer"] = "".join(parts)
                close = getattr(events, "close", None)
                if close is not None:
                    close()  # 讓連接層的 finally 收掉連線或子行程
            if turn["status"] == "running":
                turn["status"] = "done"
        except AiError as exc:
            if turn is not None:
                turn["status"] = "cancelled" if exc.cause == "cancelled" else "error"
                turn["error"] = {"cause": exc.cause, "message": exc.message, "detail": exc.detail, "status": exc.status}
            try:
                emit(_ai_error(exc))
            except ClientGone:
                pass
        except ClientGone:
            cancel.cancel()
            if turn is not None and turn["status"] == "running":
                turn["status"] = "cancelled"
                turn["error"] = {"cause": "cancelled", "message": "頁面關掉了，這次提問已經停止。", "detail": "", "status": None}
        finally:
            # 先存好最後的狀態，才從「回答中」拿掉：中間有人讀即時狀態，才不會看到「服務在回答途中停止了」（獨立複查第 6 則）
            with self._lock:
                if turn is not None:
                    self._finish_turn(thread_id, turn)
                if self._running.get(thread_id) is cancel:
                    del self._running[thread_id]
            if turn is not None:
                try:
                    emit({"type": "saved", "thread": self._summary(thread_id, data)})
                except ClientGone:
                    pass

    def _start_turn(self, thread_id: str, new: bool, stored: Dict[str, Any], prepared: Any,
                    data: Dict[str, Any], turn: Dict[str, Any], extended: bool = False) -> None:
        """送出之前先存一輪「回答中」：頁面重新整理也看得到這一輪，服務中途結束時照實說沒有完成。

        ``extended``：追問時另外附上了檔案，附件與清單換成加上去之後的（之後的追問沿用新的這一份）。
        """
        now = rs.now_iso()
        with self._lock:
            saved = self._load()
            thread = next((item for item in saved["threads"] if item["id"] == thread_id), None)
            if thread is None:
                if not new:
                    raise AiError("bad_target", "這一串問答已經刪掉了。")
                rs.write_json_atomic(self._context_path(thread_id), prepared.to_dict())
                shown = data.get("round") or {}
                thread = {
                    "id": thread_id, "target": stored, "label": str(prepared.subject.get("label") or ""),
                    "round": shown.get("number"), "head_sha": shown.get("head_sha") or "",
                    "manifest": _public_manifest(prepared.manifest), "created_at": now, "turns": [],
                    "files": list(prepared.manifest.get("attached") or []),
                }
                saved["threads"].append(thread)
            elif extended:
                rs.write_json_atomic(self._context_path(thread_id), prepared.to_dict())
                thread["manifest"] = _public_manifest(prepared.manifest)
                thread["files"] = list(prepared.manifest.get("attached") or [])
            turn["n"] = max([int(item.get("n") or 0) for item in thread["turns"]] + [0]) + 1
            thread["turns"].append(dict(turn))
            thread["updated_at"] = now
            self._save(saved)

    def _finish_turn(self, thread_id: str, turn: Dict[str, Any]) -> None:
        """回答結束（完成、出錯、停止）後存下這一輪；這一串在回答途中被刪掉時就不存。"""
        with self._lock:
            saved = self._load()
            thread = next((item for item in saved["threads"] if item["id"] == thread_id), None)
            if thread is None:
                return
            for index, item in enumerate(thread["turns"]):
                if item.get("n") == turn.get("n"):
                    thread["turns"][index] = dict(turn)
            thread["updated_at"] = rs.now_iso()
            self._save(saved)

    def stop(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """停止一串正在回答的提問。和輪次無關（不會用到 PR 的內容），所以不檢查舊分頁。"""
        thread_id = payload.get("thread")
        if not _valid_id(thread_id):
            return {"ok": False, "message": "不認得這一串問答。"}
        with self._lock:
            token = self._running.get(thread_id)
        if token is not None:
            token.cancel()
        return {"ok": True, "stopped": token is not None}

    def delete(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """刪掉一串問答（還在回答的先停止）。編號不會再給別的問答用。"""
        thread_id = payload.get("thread")
        if not _valid_id(thread_id):
            return {"ok": False, "message": "不認得這一串問答。"}
        with self._lock:
            token = self._running.get(thread_id)
            if token is not None:
                token.cancel()
            saved = self._load()
            saved["threads"] = [item for item in saved["threads"] if item["id"] != thread_id]
            self._save(saved)
            try:
                self._context_path(thread_id).unlink()
            except FileNotFoundError:
                pass
        return {"ok": True}
