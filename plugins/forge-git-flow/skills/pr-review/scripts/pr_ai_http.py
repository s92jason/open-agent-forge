#!/usr/bin/env python3
"""用 token 呼叫 AI 的兩種接法：Anthropic Messages 格式與 OpenAI Chat Completions 相容格式。

只用 Python 內建的 ``urllib``，串流（SSE）自己解析。規矩（需求來源：「問 AI」規格第 2 節）：

- **token 只送到那一列設定的網址的同一個來源**（scheme、主機、port 都相同）。轉址到別的來源就不跟，
  沿用 ``pr_source.py`` 對 Gitea token 的做法（``_SameOriginRedirectHandler``）。
- 錯誤翻成白話（:func:`classify_error`），伺服器回的文字只當資料放在 ``AiError.detail``，而且會先把 token 換掉。
- 可以中途取消（``CancelToken``）：取消時直接關掉連線，不用等下一段資料進來；整體逾時也走同一條路。
- 能查模型清單的就提供查詢（:func:`list_models`）。

Anthropic 格式的快取（照 ``claude-api`` skill 的 prompt caching 建議）：快取是「前綴比對」，所以內容由固定到常變排好——
系統提示 → PR 層級的附件 → 這個問題的附件 → 先前的問答 → 這一次的問題，並在三個地方放快取斷點：
PR 層級附件的結尾（同一個 PR 的不同問題共用）、全部附件的結尾（同一串追問共用）、最後一個使用者訊息（下一次追問從這裡接著讀）。
同一串追問時前面的內容一個字都沒變，第二個問題起那一大段只算快取讀取的費用。
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from pr_ai_types import (  # noqa: E402
    AiError,
    CancelToken,
    ChatRequest,
    Connection,
    Deadline,
    Finished,
    TextChunk,
    cancelled_error,
    short_detail,
)
from pr_source import _SameOriginRedirectHandler, url_origin  # noqa: E402

USER_AGENT = "forge-pr-review"
# Anthropic 文件目前的 API 版本（platform.claude.com/docs/en/api/versioning，2026-11-30 查證）。
# 這個版本不接受 temperature、top_p、top_k，這裡本來就不送。
ANTHROPIC_VERSION = "2026-10-21"
_MAX_LINE = 4 * 1024 * 1024        # SSE 單行上限：超過就當成格式不對，避免被無限長的一行塞爆記憶體
_MAX_ERROR_BODY = 16 * 1024
_MAX_JSON_BODY = 8 * 1024 * 1024


def is_loopback(url: str) -> bool:
    """網址是不是這台電腦自己（本機模型的伺服器）：只認 ``localhost`` 這個名稱與 loopback 的 IP（127.0.0.0/8、::1）。

    不認 ``*.localhost``：它實際連到哪裡取決於系統的名稱解析，可能被轉送給 DNS（需求來源：獨立審查第 9 則）。
    """
    origin = url_origin(url)
    if not origin:
        return False
    host = origin[1].strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# --------------------------------------------------------------------------- 錯誤的白話

_TOO_LONG_HINTS = (
    "prompt is too long", "context_length_exceeded", "maximum context length", "context length", "context window",
    "too many tokens", "request too large", "reduce the length", "input is too long", "tokens exceeds",
)
_BILLING_HINTS = (
    "insufficient_quota", "credit_balance", "credit balance", "spend_limit", "enforced_spend_limit_reached",
    "quota_exceeded", "exceeded your current quota", "insufficient balance", "payment_required", "billing",
)
_MODEL_HINTS = ("model_not_found", "does not exist", "not found", "unknown model", "invalid model", "no such model")
# 推理強度被拒：參數名或欄位名出現在 400／422 的訊息裡（各家的說法見 references/ai-providers.md）。
# 只在請求帶了 Effort 時才當成這個原因（pr_ai 會改用預設再問一次），沒帶時照一般的 400 處理
_EFFORT_HINTS = ("reasoning_effort", "reasoning effort", "reasoning.effort", "output_config.effort", "effort")


def classify_error(status: Optional[int], err_type: str = "", code: str = "", message: str = "",
                   effort_sent: bool = False) -> Tuple[str, str]:
    """把錯誤翻成 ``(原因代碼, 白話)``。

    比對依據：各家官方文件的錯誤頁（Anthropic 的 error type、OpenAI 的 error code、DeepSeek／OpenRouter 的 402 等），
    出處列在 ``references/ai-providers.md``。比對不到的就照狀態碼歸類，原文另外附在 ``detail``。
    """
    lowered = " ".join((err_type, code, message)).lower()
    mentions_model = "model" in lowered

    def has(hints: Tuple[str, ...]) -> bool:
        return any(hint in lowered for hint in hints)

    if err_type == "overloaded_error" or status in (500, 502, 503, 529) or err_type in ("api_error", "server_error"):
        return "server_error", "服務本身出錯或暫時過載，稍後再試一次。"
    if status in (408, 504) or err_type == "timeout_error":
        return "server_error", "服務處理太久沒有完成，稍後再試，或把問題的範圍縮小。"
    if status == 401 or err_type == "authentication_error":
        return "auth", "token 不對、過期或被撤銷。請到申請 token 的頁面重新產生一把，貼到設定裡。"
    if status == 402 or err_type == "billing_error" or has(_BILLING_HINTS):
        return "billing", "帳號的額度或餘額用完了，或達到了設定的花費上限。"
    if status == 413 or err_type == "request_too_large" or has(_TOO_LONG_HINTS):
        return "too_long", "送出的內容太長，超過模型能接受的上限。請把「內容上限」調低，或改問比較小的範圍。"
    if status == 429 or err_type == "rate_limit_error":
        return "rate_limit", "請求太頻繁，被服務限流了。等一下再問。"
    if status == 403 or err_type == "permission_error":
        return "permission", "這個 token 或帳號沒有權限使用這個服務或模型（也可能是所在的地區不支援）。"
    if status == 404 or err_type == "not_found_error":
        if mentions_model or has(("model_not_found",)):
            return "model_not_found", "沒有這個模型，或這個帳號不能用它。請檢查模型名稱。"
        return "bad_url", "網址不對：服務找不到這個路徑。請確認網址填到 /v1 這一層（照設定欄位的提示）。"
    if status in (400, 422) or err_type == "invalid_request_error":
        if effort_sent and has(_EFFORT_HINTS):
            return "effort_rejected", "這個模型不收選的那一級 Effort。"
        if mentions_model and has(_MODEL_HINTS):
            return "model_not_found", "沒有這個模型，或這個帳號不能用它。請檢查模型名稱。"
        if "api key" in lowered or "api_key" in lowered:
            return "auth", "token 不對、過期或被撤銷。請到申請 token 的頁面重新產生一把，貼到設定裡。"
        return "bad_request", "服務不接受這次的請求內容。"
    return "server_error", "服務回應了錯誤。"


def _error_fields(payload: Any) -> Tuple[str, str, str]:
    """從各家的錯誤 JSON 取出 ``(type, code, message)``。認得的形狀：

    ``{"type": "error", "error": {"type", "message"}}``（Anthropic）、``{"error": {"message", "type", "code"}}``
    （OpenAI 與大部分相容服務）、``{"error": "…"}``（Ollama）、``{"detail": …}``、``{"message": …}``、
    以及外面多包一層陣列的寫法。
    """
    if isinstance(payload, list) and payload:
        payload = payload[0]
    if not isinstance(payload, dict):
        return "", "", ""
    error = payload.get("error", payload)
    if isinstance(error, str):
        return "", "", error
    if not isinstance(error, dict):
        return "", "", ""
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    message = error.get("message") or payload.get("detail") or payload.get("message") or ""
    if not isinstance(message, str):
        message = json.dumps(message, ensure_ascii=False)[:500]
    code = details.get("error_code") or error.get("code") or ""
    return str(error.get("type") or ""), str(code), message


def _raise_http_error(exc: urllib.error.HTTPError, conn: Connection) -> None:
    try:
        if exc.code in (301, 302, 303, 307, 308):
            requested = exc.geturl() or conn.base_url
            try:
                location = urllib.parse.urljoin(requested, (exc.headers.get("Location") if exc.headers else "") or "")
                target = url_origin(location)
            except ValueError:  # Location 寫壞了（例如 http://[::1/…）：當成轉到看不懂的地方
                location, target = "", None
            if target is not None and target == url_origin(requested):
                # 同一個來源：POST 的轉址 urllib 本來就不跟，這是網址的路徑不對，不是 token 的問題
                path = urllib.parse.urlsplit(location).path or "/"
                raise AiError(
                    "bad_url",
                    f"服務要求把請求轉到同一台主機的另一個路徑（{path}），這裡不會跟著轉。請確認網址填到 /v1 這一層，或照服務的文件改成正確的網址。",
                    status=exc.code, secrets=conn.secrets,
                ) from None
            where = f"{target[0]}://{target[1]}:{target[2]}" if target else "別的網址"
            raise AiError(
                "redirected",
                f"服務把請求轉到 {where}，和設定的網址不是同一個來源；為了不讓 token 外流，沒有跟過去。請確認網址有沒有填對。",
                status=exc.code, secrets=conn.secrets,
            ) from None
        try:
            text = exc.read(_MAX_ERROR_BODY).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 讀不到內容只代表沒有原文可附
            text = ""
        try:
            err_type, code, message = _error_fields(json.loads(text))
        except (ValueError, RecursionError):
            err_type, code, message = "", "", text
        cause, plain = classify_error(exc.code, err_type, code, message, effort_sent=bool(conn.effort))
        raise AiError(cause, f"{plain}（HTTP {exc.code}）", detail=short_detail(message or text, conn.secrets),
                      status=exc.code, secrets=conn.secrets) from exc
    finally:
        exc.close()


# --------------------------------------------------------------------------- 連線


def _headers(conn: Connection) -> Dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/event-stream"}
    auth = conn.provider.auth
    if conn.provider.transport == "anthropic":
        headers["anthropic-version"] = ANTHROPIC_VERSION
    if not conn.token:
        return headers
    if auth == "x-api-key":
        headers["x-api-key"] = conn.token
    elif auth == "bearer":
        headers["Authorization"] = f"Bearer {conn.token}"
    elif auth == "api-key":
        headers["api-key"] = conn.token
    return headers


def _url(conn: Connection, path: str, query: Optional[Dict[str, str]] = None) -> str:
    url = conn.base_url.rstrip("/") + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    # 網址一定是「設定的網址 + 固定路徑」，這裡再確認一次來源相同，token 才會跟著送出
    if url_origin(url) is None or url_origin(url) != url_origin(conn.base_url):
        raise AiError("bad_url", "網址的格式不對，要是 http 或 https 的網址。")
    return url


def _open(conn: Connection, url: str, payload: Optional[Dict[str, Any]], cancel: Optional[CancelToken] = None):
    """發出請求並回傳回應（還沒讀內容）。任何失敗一律翻成 :class:`AiError`。

    token 含換行或非 ASCII 字元時，``http.client`` 組標頭會丟出 ``ValueError``／``UnicodeEncodeError``，
    它們的 ``str()`` 或 ``repr()`` 帶著整個標頭（含 token）。這裡在 ``except`` 區塊**外面**丟出新的錯誤，
    新錯誤的 ``__context__`` 是空的，原本那個例外不會被串在後面印出來（需求來源：獨立審查第 3 則）。
    """
    failure = ""
    try:
        return _open_raw(conn, url, payload, cancel)
    except (ValueError, UnicodeError):
        # 只有 token 真的含不能放進標頭的字元時才說是 token 的問題；其他的 ValueError 是回應看不懂（獨立複查第 G 則）
        failure = "header" if conn.token and not _header_safe(conn.token) else "not_http"
    except http.client.HTTPException:
        failure = "not_http"
    host = (url_origin(url) or ("", "（未知）", 0))[1]
    if failure == "header":
        raise AiError("not_configured", "存的 token 含有不能放進請求的字元（例如換行、空白或全形字）。請重新貼一次 token。")
    raise AiError("bad_response", f"{host} 回的不是看得懂的 HTTP 回應：網址或 port 可能填錯了（例如指到了別的服務）。")


def _header_safe(token: str) -> bool:
    """token 能不能原樣放進 HTTP 標頭（只能是可見的 ASCII 字元）。"""
    return all(33 <= ord(ch) <= 126 for ch in token)


def _open_raw(conn: Connection, url: str, payload: Optional[Dict[str, Any]], cancel: Optional[CancelToken]):
    """實際發出請求；HTTP 錯誤與連線錯誤在這裡翻成 :class:`AiError`，其餘的交給 :func:`_open`。"""
    body = None
    headers = _headers(conn)
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST" if payload is not None else "GET")
    handlers: List[Any] = [_SameOriginRedirectHandler()]
    if is_loopback(url):
        handlers.append(urllib.request.ProxyHandler({}))  # 本機的伺服器不要經過 proxy
    opener = urllib.request.build_opener(*handlers)
    try:
        # 等回應標頭也算在整體的逾時裡：整體比閒置短時，用整體的（獨立複查第 F 則）
        return opener.open(request, timeout=min(conn.idle_timeout, conn.timeout) if conn.timeout else conn.idle_timeout)
    except urllib.error.HTTPError as exc:
        _raise_http_error(exc, conn)
        raise  # 不會走到這裡；_raise_http_error 一定會丟出
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if cancel is not None and cancel.cancelled:
            raise cancelled_error(cancel.reason, False) from exc
        host = (url_origin(url) or ("", "（未知）", 0))[1]
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise AiError("timeout", f"連到 {host} 等太久沒有回應。", secrets=conn.secrets) from exc
        hint = "（本機的模型伺服器有沒有開？）" if is_loopback(url) else "（網路、VPN 或 proxy 有沒有問題？）"
        raise AiError("unreachable", f"連不上 {host}{hint}", detail=short_detail(str(reason), conn.secrets),
                      secrets=conn.secrets) from exc


def _interrupt(response: Any) -> None:
    """從別的執行緒打斷正在讀的回應：對底層的 socket 做 shutdown，讀取端會馬上拿到「連線結束」。

    不在別的執行緒直接 ``close()``：緩衝區不是執行緒安全的，關閉交給讀取端的 finally。
    """
    try:
        duplicate = socket.socket(fileno=os.dup(response.fileno()))
    except (OSError, ValueError, AttributeError):
        return
    try:
        duplicate.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        duplicate.close()


def _sse(response: Any) -> Iterator[Tuple[str, str]]:
    """把 SSE 串流拆成 ``(事件名稱, data)``。註解行（``:`` 開頭，例如 keep-alive）會略過。"""
    event, data = "", []
    while True:
        raw = response.readline(_MAX_LINE + 1)
        if not raw:
            break
        if len(raw) > _MAX_LINE:
            raise AiError("bad_response", "服務回的串流有一行長得不合理，已經停止。")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event or "message", "\n".join(data)
            event, data = "", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
    if data:
        yield event or "message", "\n".join(data)


def _stream(conn: Connection, url: str, payload: Dict[str, Any], cancel: Optional[CancelToken],
            handle: Any) -> Iterator[Any]:
    """共用的串流迴圈：送出、登記取消、逐一處理 SSE 事件，最後把斷線、逾時、取消翻成對的錯誤。

    ``handle(event, data, state)`` 回傳要交給呼叫端的事件清單；收到 :class:`Finished` 就結束。
    """
    cancel = cancel or CancelToken()
    state: Dict[str, Any] = {"emitted": False}
    with Deadline(cancel, conn.timeout):
        cancel.raise_if_cancelled()
        response = _open(conn, url, payload, cancel)
        remove = cancel.on_cancel(lambda: _interrupt(response))
        try:
            for event, data in _sse(response):
                try:
                    items = handle(event, data, state)
                except (AttributeError, TypeError, KeyError, IndexError):
                    # 欄位的型別和文件寫的不一樣（例如 delta 是字串、choices 是數字）
                    failure = short_detail(data, conn.secrets)
                    raise AiError("bad_response", "服務回的串流內容不是預期的格式。", detail=failure,
                                  partial=state["emitted"], secrets=conn.secrets) from None
                for item in items:
                    if isinstance(item, TextChunk):
                        state["emitted"] = True
                    yield item
                    if isinstance(item, Finished):
                        return
            cancel.raise_if_cancelled(state["emitted"])
            finished = state.get("finished")
            if finished is not None:  # 有些服務給了結束原因但沒有送最後的結束記號，照樣算完成
                yield finished
                return
            raise AiError("interrupted", "回答到一半連線就結束了。" if state["emitted"] else "服務還沒回答就結束了連線。",
                          partial=state["emitted"], secrets=conn.secrets)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if cancel.cancelled:
                raise cancelled_error(cancel.reason, state["emitted"]) from exc
            if isinstance(exc, (TimeoutError, socket.timeout)):
                raise AiError("timeout", f"服務超過 {int(conn.idle_timeout)} 秒沒有送來任何資料，已經停止。",
                              partial=state["emitted"], secrets=conn.secrets) from exc
            raise AiError("interrupted", "回答到一半連線中斷了。", detail=short_detail(str(exc), conn.secrets),
                          partial=state["emitted"], secrets=conn.secrets) from exc
        finally:
            remove()
            response.close()


def _json_data(data: str, conn: Connection) -> Dict[str, Any]:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None
    if value is None and data.strip() != "null":
        raise AiError("bad_response", "服務回的串流不是預期的格式。", detail=short_detail(data, conn.secrets),
                      secrets=conn.secrets)
    return value if isinstance(value, dict) else {}


def _get_json(conn: Connection, url: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    """讀一個 JSON 回應（給了 ``payload`` 就用 POST 送出）。"""
    response = _open(conn, url, payload)
    try:
        body = response.read(_MAX_JSON_BODY)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise AiError("interrupted", "讀取回應時連線中斷了。", secrets=conn.secrets) from exc
    finally:
        response.close()
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        pass
    raise AiError("bad_response", "服務回的不是看得懂的 JSON（網址可能不是這個服務的 API）。", secrets=conn.secrets)


# --------------------------------------------------------------------------- Anthropic Messages 格式

_ANTHROPIC_STOP = {
    "end_turn": "end_turn", "stop_sequence": "end_turn", "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens", "refusal": "refusal",
}
_CACHE = {"type": "ephemeral"}


def anthropic_payload(conn: Connection, request: ChatRequest) -> Dict[str, Any]:
    """組出 Messages API 的請求內容（拆出來方便測試快取斷點的位置）。"""
    first: List[Dict[str, Any]] = []
    for index, block in enumerate(request.context_blocks):
        item: Dict[str, Any] = {"type": "text", "text": block}
        if index == 0 or index == len(request.context_blocks) - 1:
            item["cache_control"] = dict(_CACHE)
        first.append(item)
    turns = list(request.history) + [(request.question, None)]
    messages: List[Dict[str, Any]] = []
    for number, (question, answer) in enumerate(turns):
        content = (first if number == 0 else []) + [{"type": "text", "text": question}]
        messages.append({"role": "user", "content": content})
        if answer is not None:
            messages.append({"role": "assistant", "content": [{"type": "text", "text": answer}]})
    # 最後一個使用者訊息放一個斷點：下一次追問時，到這裡為止的前綴都能從快取讀
    messages[-1]["content"][-1]["cache_control"] = dict(_CACHE)
    payload: Dict[str, Any] = {
        "model": conn.model,
        "max_tokens": int(conn.max_output_tokens),
        "stream": True,
        "system": [{"type": "text", "text": request.system}],
        "messages": messages,
    }
    _add_effort(conn, payload)
    return payload


def _add_effort(conn: Connection, payload: Dict[str, Any]) -> None:
    """把 Effort 放進請求（照那一列的 ``effort_style``）；照預設（空字串）時什麼都不送，和沒有這個設定時一樣。"""
    if not conn.effort:
        return
    style = conn.provider.effort_style
    if style == "output_config":
        # Anthropic：請求最上層的 output_config.effort（GA，不用 beta 標頭）
        payload["output_config"] = {"effort": conn.effort}
    elif style == "reasoning_effort":
        payload["reasoning_effort"] = conn.effort
    elif style == "reasoning_object":
        # OpenRouter：統一的 reasoning 物件
        payload["reasoning"] = {"effort": conn.effort}


def stream_anthropic(conn: Connection, request: ChatRequest, cancel: Optional[CancelToken] = None) -> Iterator[Any]:
    """用 Anthropic Messages 格式問一次，一段一段回傳 :class:`TextChunk`，最後是 :class:`Finished`。"""
    usage: Dict[str, int] = {}

    def handle(event: str, data: str, state: Dict[str, Any]) -> List[Any]:
        payload = _json_data(data, conn)
        kind = payload.get("type") or event
        if kind == "message_start":
            usage.update(_anthropic_usage(_obj(payload.get("message")).get("usage")))
        elif kind == "content_block_delta":
            delta = _obj(payload.get("delta"))
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
                return [TextChunk(delta["text"])]
        elif kind == "message_delta":
            usage.update(_anthropic_usage(payload.get("usage")))
            reason = _obj(payload.get("delta")).get("stop_reason")
            if isinstance(reason, str) and reason:
                state["finished"] = Finished(_ANTHROPIC_STOP.get(reason, "other"), dict(usage) or None)
        elif kind == "message_stop":
            finished = state.get("finished") or Finished("end_turn", dict(usage) or None)
            return [finished]
        elif kind == "error":
            err_type, code, message = _error_fields(payload)
            cause, plain = classify_error(None, err_type, code, message)
            raise AiError(cause, plain, detail=short_detail(message, conn.secrets),
                          partial=state["emitted"], secrets=conn.secrets)
        return []  # ping、thinking_delta 與不認得的事件都略過

    return _stream(conn, _url(conn, "/messages"), anthropic_payload(conn, request), cancel, handle)


def _obj(value: Any) -> Dict[str, Any]:
    """欄位是物件才用它，否則當成空的（服務回的格式和文件不一樣時不要讓程式掛掉）。"""
    return value if isinstance(value, dict) else {}


def _anthropic_usage(raw: Any) -> Dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return {key: int(raw[key]) for key in keys if isinstance(raw.get(key), int)}


# --------------------------------------------------------------------------- OpenAI Chat Completions 相容格式

_OPENAI_STOP = {"stop": "end_turn", "length": "max_tokens", "content_filter": "content_filter"}


def openai_payload(conn: Connection, request: ChatRequest) -> Dict[str, Any]:
    """組出 Chat Completions 的請求內容。附件與第一個問題放在同一個使用者訊息，前綴固定，服務端的自動快取才吃得到。"""
    context = "\n\n".join(request.context_blocks)
    turns = list(request.history) + [(request.question, None)]
    messages: List[Dict[str, Any]] = [{"role": "system", "content": request.system}]
    for number, (question, answer) in enumerate(turns):
        text = f"{context}\n\n{question}" if number == 0 and context else question
        messages.append({"role": "user", "content": text})
        if answer is not None:
            messages.append({"role": "assistant", "content": answer})
    payload: Dict[str, Any] = {"model": conn.model, "stream": True, "messages": messages}
    if conn.provider.stream_usage:
        payload["stream_options"] = {"include_usage": True}
    _add_effort(conn, payload)
    return payload


def stream_openai(conn: Connection, request: ChatRequest, cancel: Optional[CancelToken] = None) -> Iterator[Any]:
    """用 OpenAI 相容格式問一次，一段一段回傳 :class:`TextChunk`，最後是 :class:`Finished`。"""

    def handle(event: str, data: str, state: Dict[str, Any]) -> List[Any]:
        if data.strip() == "[DONE]":
            finished = state.get("finished") or Finished("end_turn", None)
            if state.get("usage"):
                finished.usage = state["usage"]
            return [finished]
        payload = _json_data(data, conn)
        if payload.get("error"):  # OpenRouter 等服務在串流中途出錯時，HTTP 仍是 200，錯誤放在資料裡
            err_type, code, message = _error_fields(payload)
            status = payload["error"].get("code") if isinstance(payload["error"], dict) else None
            cause, plain = classify_error(status if isinstance(status, int) else None, err_type, code, message,
                                          effort_sent=bool(conn.effort))
            raise AiError(cause, plain, detail=short_detail(message, conn.secrets),
                          partial=state["emitted"], secrets=conn.secrets)
        if isinstance(payload.get("usage"), dict):
            raw = payload["usage"]
            usage = {
                "input_tokens": raw.get("prompt_tokens"), "output_tokens": raw.get("completion_tokens"),
                "cache_read_input_tokens": _obj(raw.get("prompt_tokens_details")).get("cached_tokens"),
            }
            state["usage"] = {key: int(value) for key, value in usage.items() if isinstance(value, int)} or None
            if state.get("finished") is not None:
                state["finished"].usage = state["usage"]
        out: List[Any] = []
        choices = payload.get("choices")
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            content = _obj(choice.get("delta")).get("content")
            if isinstance(content, str) and content:
                out.append(TextChunk(content))
            reason = choice.get("finish_reason")
            if reason == "error":
                raise AiError("server_error", "服務在回答到一半時出錯了。", partial=True, secrets=conn.secrets)
            if isinstance(reason, str) and reason:
                state["finished"] = Finished(_OPENAI_STOP.get(reason, "other"), state.get("usage"))
        return out

    return _stream(conn, _url(conn, "/chat/completions"), openai_payload(conn, request), cancel, handle)


# --------------------------------------------------------------------------- 模型清單


def list_models(conn: Connection) -> List[Dict[str, Any]]:
    """向服務查模型清單，回傳 ``[{"id", "name", "efforts"?}]``（查得到級別的才有 efforts）。失敗時丟出 :class:`AiError`（呼叫端可以改讓使用者自己填）。"""
    models: List[Dict[str, Any]] = []
    if conn.provider.transport == "anthropic":
        after = ""
        for _ in range(10):  # 每頁最多 1000 個，十頁綽綽有餘
            query = {"limit": "1000", **({"after_id": after} if after else {})}
            payload = _get_json(conn, _url(conn, "/models", query))
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, list):
                raise AiError("bad_response", "模型清單的格式看不懂。", secrets=conn.secrets)
            for item in data:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    entry = {"id": item["id"], "name": str(item.get("display_name") or item["id"])}
                    efforts = _anthropic_efforts(item)
                    if efforts is not None:
                        entry["efforts"] = efforts
                    models.append(entry)
            if not (isinstance(payload, dict) and payload.get("has_more") and payload.get("last_id")):
                break
            after = str(payload["last_id"])
        return models
    payload = _get_json(conn, _url(conn, "/models"))
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise AiError("bad_response", "模型清單的格式看不懂。", secrets=conn.secrets)
    read_efforts = _EFFORT_READERS.get(conn.provider.effort_lookup)
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            entry: Dict[str, Any] = {"id": item["id"], "name": str(item.get("name") or item["id"])}
            efforts = read_efforts(item) if read_efforts else None
            if efforts is not None:
                entry["efforts"] = _in_order(efforts, conn.provider.efforts)
            models.append(entry)
    if conn.provider.effort_lookup == "ollama":
        _ollama_efforts(conn, models)
    return sorted(models, key=lambda item: item["id"])


def _anthropic_efforts(item: Dict[str, Any]) -> Optional[List[str]]:
    """Models API 的模型物件裡 ``capabilities.effort``：``{"supported": true, "low": {"supported": true}, …}``。
    回傳支援的級別（不支援 Effort 時是空的）；沒有 capabilities（舊的回應）時回傳 None，頁面改列文件上的全部級別。"""
    capabilities = item.get("capabilities")
    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("effort"), dict):
        return None
    effort = capabilities["effort"]
    if effort.get("supported") is not True:
        return []
    return [level for level in ("low", "medium", "high", "xhigh", "max") if _obj(effort.get(level)).get("supported") is True]


def _strings(value: Any) -> Optional[List[str]]:
    """字串陣列才算數；其他（沒寫、格式不對）回傳 None。"""
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str) and item]


def _xai_efforts(item: Dict[str, Any]) -> Optional[List[str]]:
    """xAI 模型清單的 ``capabilities.reasoning_effort``：模型收的值（``capabilities`` 是選填，沒寫時回傳 None）。"""
    capabilities = item.get("capabilities")
    if not isinstance(capabilities, dict) or "reasoning_effort" not in capabilities:
        return None
    return _strings(capabilities["reasoning_effort"]) or []


def _deepseek_efforts(item: Dict[str, Any]) -> Optional[List[str]]:
    """DeepSeek 模型清單的 ``effort.supported_levels``（不含 none；資訊不明時整個 ``effort`` 會省略）。"""
    effort = item.get("effort")
    return _strings(effort.get("supported_levels")) if isinstance(effort, dict) else None


def _openrouter_efforts(item: Dict[str, Any]) -> Optional[List[str]]:
    """OpenRouter 模型清單的 ``reasoning``：``supported_efforts`` 是 null 代表全部都收（回傳 None，列文件上的全部級別）；
    沒有 ``reasoning`` 或沒有 ``supported_efforts`` 代表不開放選 Effort；``mandatory`` 是 true 的模型不能關推理，不列 none。"""
    reasoning = item.get("reasoning")
    if not isinstance(reasoning, dict) or "supported_efforts" not in reasoning:
        return []
    if reasoning["supported_efforts"] is None:
        return None
    levels = _strings(reasoning["supported_efforts"]) or []
    return [level for level in levels if not (reasoning.get("mandatory") is True and level == "none")]


_EFFORT_READERS = {"xai": _xai_efforts, "deepseek": _deepseek_efforts, "openrouter": _openrouter_efforts}
_OLLAMA_SHOW_LIMIT = 40  # 本機服務，一個模型問一次；模型太多時後面的照文件上的級別


def _ollama_efforts(conn: Connection, models: List[Dict[str, Any]]) -> None:
    """Ollama 的級別名稱由模型自己定義，寫在原生 API ``POST /api/show`` 的 ``thinking.values``（不在 ``/v1`` 底下）。

    - 字串：模型收的名稱（另外有 false 就加上 none）
    - 只有 ``[false]``：不支援思考，選單只剩「照預設」
    - 只有開關（true／false）或沒寫：回傳 None，列文件上的級別（認得的名稱都當成開、none 當成關）
    一個模型查不到不影響其他的。
    """
    base = conn.base_url.rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    url = root + "/api/show"
    if url_origin(url) is None or url_origin(url) != url_origin(conn.base_url):
        return
    for entry in models[:_OLLAMA_SHOW_LIMIT]:
        try:
            shown = _get_json(conn, url, {"model": entry["id"]})
        except AiError:
            continue
        thinking = shown.get("thinking") if isinstance(shown, dict) else None
        values = thinking.get("values") if isinstance(thinking, dict) else None
        if not isinstance(values, list):
            continue
        names = [value for value in values if isinstance(value, str) and value]
        if names:
            entry["efforts"] = (["none"] if False in values and "none" not in names else []) + names
        elif values == [False]:
            entry["efforts"] = []


def _in_order(levels: List[str], known: Tuple[str, ...]) -> List[str]:
    """照供應者表的順序排（由低到高），表上沒有的名稱接在後面；重複的只留一個。"""
    unique = list(dict.fromkeys(levels))
    return sorted(unique, key=lambda level: (known.index(level) if level in known else len(known), unique.index(level)))


STREAMERS = {"anthropic": stream_anthropic, "openai": stream_openai}
