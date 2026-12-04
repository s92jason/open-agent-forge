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

import sys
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
    choose_provider,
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
    return stream(conn, request, cancel)


def context_limit(project_id: str) -> int:
    """這個專案選的那一家設定的內容上限；還沒選時是預設值（整理內容用，不會送出任何東西）。"""
    provider_id = chosen_provider(project_id) if project_id else None
    return max_context_tokens(provider_id) if provider_id else DEFAULT_MAX_CONTEXT_TOKENS


def list_models(provider_id: str) -> Dict[str, Any]:
    """查某一家的模型清單。查不到不算錯誤：回傳的 ``manual`` 為 True，頁面讓使用者自己填模型名稱。

    回傳 ``{"models": [{"id", "name"}], "manual": bool, "message": 白話, "cause": 原因代碼或空字串, "detail": 原文}``。
    """
    provider = get_provider(provider_id)
    if provider is None:
        return {"models": [], "manual": True, "message": f"不認得「{provider_id}」這一家。", "cause": "unknown_provider", "detail": ""}
    if provider.transport == "cli":
        return {"models": [], "manual": True, "cause": "", "detail": "",
                "message": f"{provider.name} 的模型請自己填，不填就用工具自己的預設。"}
    if provider.models == "manual":
        return {"models": [], "manual": True, "cause": "", "detail": "", "message": provider.note or "這一家的模型請自己填。"}
    try:
        models = _http_list_models(connection_for(provider_id, require_model=False))
    except AiError as exc:
        return {"models": [], "manual": True, "cause": exc.cause, "detail": exc.detail,
                "message": f"查不到模型清單：{exc}　可以直接填模型名稱。"}
    if not models:
        return {"models": [], "manual": True, "cause": "", "detail": "", "message": "服務沒有列出任何模型，可以直接填模型名稱。"}
    return {"models": models, "manual": False, "cause": "", "detail": "", "message": ""}
