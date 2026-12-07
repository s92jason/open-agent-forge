#!/usr/bin/env python3
"""「問 AI」的對外入口：review 頁面的第二段（``pr_server.py`` 的端點與設定面板）只需要匯入這個模組。

典型的一次提問::

    import pr_ai

    project_id = pr_review.project_identity(repo)                 # 與 projects.json 同一個識別
    prepared = pr_ai.build_context(
        diff=diff_json, analysis=analysis_json, pr_title=title, pr_body=body, pr_number=128,
        worktree=worktree_path, target={"kind": "lines", "path": "app/Foo.kt", "line": 42, "end_line": 44},
        max_tokens=pr_ai.context_limit(project_id),
    )
    request, extra = prepared.request("這裡為什麼要先查快取？", history=[])
    cancel = pr_ai.CancelToken()                                  # 頁面按「停止」時呼叫 cancel.cancel()
    try:
        for event in pr_ai.ask(project_id, request, cancel):      # 設定有問題時在這一行就丟出 AiError
            send(event.to_dict())                                 # {"type": "text", …} 或最後一個 {"type": "done", …}
    except pr_ai.AiError as exc:
        send(exc.to_dict())                                       # {"type": "error", "cause", "message", "detail", "partial"}

同一串追問：把 ``prepared.to_dict()`` 與先前的問答存起來，下一次用 ``PreparedContext.from_dict()`` 讀回、
把先前的問答放進 ``history``。附件一個字都不變，Anthropic 的快取才接得上。

資料形狀與每個函式的說明見 ``references/ai-providers.md``。
"""
from __future__ import annotations

import dataclasses
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from pr_ai_cli import cli_status, stream_cli  # noqa: E402,F401
from pr_ai_context import (  # noqa: E402,F401  (對外重新匯出)
    DEFAULT_MAX_CONTEXT_TOKENS,
    MAX_EXTRA_FILES,
    SYSTEM_PROMPT,
    ContextLimits,
    PreparedContext,
    build_context,
    extend_context,
    list_tracked_files,
    redact,
)
from pr_ai_http import STREAMERS  # noqa: E402
from pr_ai_http import list_models as _http_list_models  # noqa: E402
from pr_ai_providers import Provider, all_providers, get_provider  # noqa: E402,F401
from pr_ai_settings import (  # noqa: E402,F401
    LIMITS,
    TIMEOUT_CHOICES,
    choose_provider,
    cli_models,
    chosen_provider,
    connection_for,
    connection_for_project,
    max_context_tokens,
    projects_using,
    provider_status,
    provider_summary,
    remove_provider,
    save_provider,
)
from pr_ai_types import (  # noqa: E402,F401
    CAUSES,
    AiError,
    CancelToken,
    ChatRequest,
    Connection,
    EffortFallback,
    Finished,
    TextChunk,
)


def stream(conn: Connection, request: ChatRequest, cancel: Optional[CancelToken] = None) -> Iterator[Any]:
    """用指定的連線問一次。依那一列的接法交給對應的實作；加一家相容格式的服務不用改這裡。"""
    transport = conn.provider.transport
    if transport == "cli":
        return stream_cli(conn, request, cancel)
    streamer = STREAMERS.get(transport)
    if streamer is None:
        raise AiError("unknown_provider", f"不認得的接法：{transport}")
    return streamer(conn, request, cancel)


def ask(project_id: str, request: ChatRequest, cancel: Optional[CancelToken] = None) -> Iterator[Any]:
    """問這個專案選的那一家。

    設定有問題（還沒選、缺 token、不認得的供應者）時**在呼叫的當下**就丟出 :class:`AiError`，
    還沒選過就是 ``not_selected``，不會送給任何一家。之後的錯誤（連不上、token 被拒、中途斷線、取消、逾時）
    在讀取回傳的 iterator 時丟出。iterator 依序產生 :class:`TextChunk`，最後一個是 :class:`Finished`。
    """
    conn = connection_for_project(project_id)
    return _with_effort_fallback(conn, request, cancel)


def _with_effort_fallback(conn: Connection, request: ChatRequest, cancel: Optional[CancelToken]) -> Iterator[Any]:
    """問一次；模型不收選的那一級 Effort（``effort_rejected``，而且還沒收到任何回答）時，改用預設（不送 Effort）再問一次，
    中間送出 :class:`EffortFallback` 讓頁面在回答上方註明。Claude Code 會自己降級，不會走到這裡。"""
    events = stream(conn, request, cancel)
    try:
        for event in events:
            yield event
        return
    except AiError as exc:
        if exc.cause != "effort_rejected" or exc.partial or not conn.effort:
            raise
    finally:
        close = getattr(events, "close", None)
        if close is not None:
            close()
    yield EffortFallback(conn.effort)
    yield from stream(dataclasses.replace(conn, effort=""), request, cancel)


def context_limit(project_id: str) -> int:
    """這個專案選的那一家設定的內容上限；還沒選時是預設值（整理內容用，不會送出任何東西）。"""
    provider_id = chosen_provider(project_id) if project_id else None
    return max_context_tokens(provider_id) if provider_id else DEFAULT_MAX_CONTEXT_TOKENS


def list_models(provider_id: str, refresh: bool = False) -> Dict[str, Any]:
    """查某一家的模型清單。查不到不算錯誤：回傳的 ``manual`` 為 True，頁面讓使用者自己填模型名稱。

    回傳 ``{"models": [{"id", "name", "efforts"?, "default_effort"?}], "manual": bool, "message": 白話,
    "cause": 原因代碼或空字串, "detail": 原文, "fetched_at": 什麼時候讀的, "cached": 是不是沿用快取, "note": 這份清單的說明}``。
    模型有 ``efforts`` 代表查得到它支援哪幾級（空的＝這個模型不收 Effort）；沒有這一欄時照那一家文件上的級別。
    命令列工具的清單有快取（``refresh`` 是使用者按了「重新查」）；要貼 token 的每次都向服務查。
    """
    provider = get_provider(provider_id)
    empty = {"models": [], "manual": True, "cause": "", "detail": "", "fetched_at": "", "cached": False, "note": ""}
    if provider is None:
        return {**empty, "message": f"不認得「{provider_id}」這一家。", "cause": "unknown_provider"}
    if provider.models == "manual":
        return {**empty, "message": provider.note or "這一家的模型請自己填。"}
    try:
        if provider.transport == "cli":
            listed = cli_models(provider, refresh)
            models, fetched_at, cached, note = listed["models"], listed["fetched_at"], listed["cached"], listed.get("note", "")
        else:
            models = _http_list_models(connection_for(provider_id, require_model=False))
            fetched_at, cached, note = datetime.now(timezone.utc).isoformat(timespec="seconds"), False, ""
    except AiError as exc:
        return {**empty, "cause": exc.cause, "detail": exc.detail, "message": f"查不到模型清單：{exc}　可以直接填模型名稱。"}
    if not models:
        return {**empty, "message": "沒有列出任何模型，可以直接填模型名稱。"}
    return {"models": models, "manual": False, "cause": "", "detail": "", "message": "",
            "fetched_at": fetched_at, "cached": cached, "note": note}
