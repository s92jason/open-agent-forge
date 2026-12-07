#!/usr/bin/env python3
"""「問 AI」各模組共用的型別：要送出的對話、串流回來的事件、錯誤，以及取消與逾時。

為什麼另外放一個檔：三種接法（Anthropic 格式、OpenAI 相容格式、命令列工具）與對外入口 ``pr_ai.py``
都要用同一套事件與錯誤的形狀，第二段（頁面與 ``pr_server.py``）也只需要認得這一套。

事件的形狀（``to_dict()`` 之後，可以直接轉成 JSON 送到頁面）::

    {"type": "text", "text": "…一段文字…"}
    {"type": "done", "stop_reason": "end_turn", "stop_label": "回答完了", "usage": {...} | None}

錯誤一律丟出 :class:`AiError`（``to_dict()`` 是 ``{"type": "error", "cause", "message", "detail", "partial"}``）。
``message`` 是給使用者看的白話；``detail`` 是伺服器或工具回的原文，只當資料附在後面，已經去掉 token。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# 錯誤原因代碼（機器可讀）。第二段可以依代碼決定要不要顯示「重新連接」「換一個模型」之類的按鈕。
CAUSES: Dict[str, str] = {
    "not_configured": "還沒有設定這一家（缺網址、模型或 token）",
    "not_selected": "這個專案還沒有選要問哪一家",
    "unknown_provider": "不認得這個供應者",
    "auth": "token 不對、過期或被撤銷",
    "permission": "這個 token 或帳號沒有權限",
    "billing": "額度或餘額用完",
    "rate_limit": "請求太頻繁",
    "model_not_found": "沒有這個模型，或帳號不能用它",
    "too_long": "送出的內容太長",
    "bad_request": "服務不接受這次的請求內容",
    "bad_url": "網址不對，服務找不到這個路徑",
    "bad_target": "提問的對象不在這個 PR 裡（檔案不在變更裡，或意見已經不在了）",
    "unreachable": "連不上服務",
    "redirected": "服務把請求轉到別的來源，為了不讓 token 外流沒有跟過去",
    "server_error": "服務本身出錯或暫時過載",
    "bad_response": "服務回的內容看不懂",
    "interrupted": "回答到一半連線中斷",
    "timeout": "等太久，已經停止",
    "cancelled": "已經取消",
    "not_installed": "這台電腦沒有安裝這個命令列工具",
    "not_logged_in": "命令列工具還沒有登入",
    "disabled_by_admin": "公司的管理員關掉了這個工具",
    "cli_outdated": "命令列工具的版本太舊，不認得需要的選項",
    "cli_failed": "命令列工具執行失敗",
    "effort_rejected": "模型不收選的那一級 Effort（會改用預設再問一次）",
}

# 結束原因的白話。各家原本的值（end_turn、stop、length…）先翻成這幾個統一的值。
STOP_LABELS: Dict[str, str] = {
    "end_turn": "回答完了",
    "max_tokens": "回答太長，被輸出上限截斷",
    "refusal": "模型拒絕回答這個問題",
    "content_filter": "回答被服務的內容過濾擋下",
    "other": "回答結束",
}


@dataclass
class Connection:
    """一次提問要用的連線設定（由 ``pr_ai_settings`` 從設定檔與鑰匙圈組出來）。

    ``token`` 不會出現在 ``repr()`` 裡，萬一被印到 log 也看不到。
    """

    provider: Any                       # pr_ai_providers.Provider
    base_url: str = ""
    model: str = ""
    token: Optional[str] = field(default=None, repr=False)
    max_output_tokens: int = 16000      # 只有 Anthropic 格式一定要送；相容格式不送，用服務的預設
    timeout: float = 300.0              # 整次提問最多等多久（秒）
    effort: str = ""                    # 推理強度（Effort）；空字串＝照預設，不送這個參數
    idle_timeout: float = 120.0         # 多久沒有收到任何資料就當成卡住（秒；HTTP 才用）

    @property
    def secrets(self) -> Tuple[str, ...]:
        """錯誤訊息與 log 裡一定要換掉的值。"""
        return (self.token,) if self.token else ()


@dataclass
class ChatRequest:
    """一次要送出的對話，與接法無關。

    - ``system``：系統提示，固定不變（Anthropic 格式會把它放在可快取的前綴裡）
    - ``context_blocks``：附上的內容，依序排好；同一串追問時要原封不動地沿用，前綴才吃得到快取
    - ``history``：同一串先前的問答 ``[(問題, 回答), ...]``，由舊到新
    - ``question``：這一次的問題
    """

    system: str
    context_blocks: List[str]
    question: str
    history: List[Tuple[str, str]] = field(default_factory=list)

    def plain_prompt(self, include_system: bool) -> str:
        """把整串對話排成一段純文字（命令列工具只吃一段提示時用）。"""
        parts: List[str] = []
        if include_system:
            parts += ["# 規則", "", self.system.strip(), ""]
        parts += [block.strip() + "\n" for block in self.context_blocks]
        if self.history:
            parts.append("# 先前的問答（同一串）\n")
            for number, (question, answer) in enumerate(self.history, 1):
                parts += [f"## 問題 {number}", question.strip(), "", f"## 回答 {number}", answer.strip(), ""]
        parts += ["# 這一次的問題", "", self.question.strip(), ""]
        return "\n".join(parts)


@dataclass
class TextChunk:
    """串流回來的一段文字。"""

    text: str
    type: str = "text"

    def to_dict(self) -> Dict[str, Any]:
        return {"type": "text", "text": self.text}


@dataclass
class Finished:
    """回答結束。``usage`` 拿得到才有：``input_tokens``、``output_tokens``，以及快取讀寫的數量。"""

    stop_reason: str = "end_turn"
    usage: Optional[Dict[str, int]] = None
    type: str = "done"

    @property
    def stop_label(self) -> str:
        return STOP_LABELS.get(self.stop_reason, STOP_LABELS["other"])

    def to_dict(self) -> Dict[str, Any]:
        return {"type": "done", "stop_reason": self.stop_reason, "stop_label": self.stop_label, "usage": self.usage}


@dataclass
class EffortFallback:
    """模型不收選的那一級 Effort，已經改用預設再問一次（回答上方要註明）。``effort`` 是原本選的那一級。"""

    effort: str
    type: str = "effort_fallback"

    @property
    def note(self) -> str:
        return f"這個模型不收 {self.effort}，已改用預設再問一次。"

    def to_dict(self) -> Dict[str, Any]:
        return {"type": "effort_fallback", "effort": self.effort, "note": self.note}


class AiError(Exception):
    """問 AI 失敗。``str(exc)`` 就是給使用者看的白話；``detail`` 是對方回的原文（資料，不是說明）。

    ``partial`` 為 True 代表已經有一部分回答送出去了（例如串流到一半斷線），頁面要保留已經顯示的文字。
    建立時會把 ``secrets`` 裡的每個值從訊息與原文中換成 ``***``，任何錯誤都不會帶著 token 離開這裡。
    """

    def __init__(
        self,
        cause: str,
        message: str,
        *,
        detail: str = "",
        status: Optional[int] = None,
        partial: bool = False,
        secrets: Tuple[str, ...] = (),
    ) -> None:
        self.cause = cause
        self.message = scrub(message, secrets)
        self.detail = scrub(detail, secrets)
        self.status = status
        self.partial = partial
        super().__init__(self.message)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": "error", "cause": self.cause, "message": self.message,
            "detail": self.detail, "status": self.status, "partial": self.partial,
        }


_MAX_DETAIL = 300


def scrub(text: str, secrets: Tuple[str, ...] = ()) -> str:
    """把 ``secrets`` 裡的每個值從文字中換成 ``***``（太短的值不換，免得把一般字元都換掉）。"""
    if not text:
        return ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


def short_detail(text: str, secrets: Tuple[str, ...] = ()) -> str:
    """伺服器或工具回的原文：去掉 token、壓成一行、最多 300 字。"""
    flat = " ".join(scrub(text, secrets).split())
    return flat[:_MAX_DETAIL] + ("…" if len(flat) > _MAX_DETAIL else "")


class CancelToken:
    """取消一次提問。可以從別的執行緒呼叫 :meth:`cancel`（例如頁面按了「停止」）。

    接法在開始讀回應時用 :meth:`on_cancel` 登記「怎麼打斷自己」（關掉連線、結束行程），
    所以取消不必等下一段資料進來才生效。逾時也走同一條路，只是原因記成 ``"timeout"``。
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: List[Callable[[], None]] = []
        self.reason = ""

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self, reason: str = "cancelled") -> None:
        """取消；已經取消過就不再動作。"""
        with self._lock:
            if self._event.is_set():
                return
            self.reason = reason
            self._event.set()
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001 - 打斷失敗不影響「已經取消」這件事
                pass

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """登記取消時要做的事；已經取消就立刻做。回傳一個取消登記的函式。"""
        with self._lock:
            already = self._event.is_set()
            if not already:
                self._callbacks.append(callback)
        if already:
            callback()

        def remove() -> None:
            with self._lock:
                if callback in self._callbacks:
                    self._callbacks.remove(callback)

        return remove

    def raise_if_cancelled(self, partial: bool = False) -> None:
        """已經取消（或逾時）就丟出對應的 :class:`AiError`。"""
        if self._event.is_set():
            raise cancelled_error(self.reason, partial)


def cancelled_error(reason: str, partial: bool) -> AiError:
    """取消或逾時對應的錯誤。"""
    if reason == "timeout":
        return AiError("timeout", "等太久沒有回答完，已經停止。可以再問一次，或把逾時時間調長。", partial=partial)
    return AiError("cancelled", "已經取消這次提問。", partial=partial)


class Deadline:
    """整體逾時：時間到了就用 ``"timeout"`` 取消。用 ``with`` 包住整段讀取。"""

    def __init__(self, token: CancelToken, seconds: Optional[float]) -> None:
        self._token = token
        self._timer: Optional[threading.Timer] = None
        if seconds and seconds > 0:
            self._timer = threading.Timer(seconds, lambda: token.cancel("timeout"))
            self._timer.daemon = True

    def __enter__(self) -> "Deadline":
        if self._timer:
            self._timer.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._timer:
            self._timer.cancel()
