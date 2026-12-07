#!/usr/bin/env python3
"""第三種接法：在本機執行 AI 的命令列工具（GitHub Copilot、Claude Code、Codex），用它們自己的登入。

為什麼這樣做（需求來源：「問 AI」規格第 2 節）：

- **在新建的空資料夾執行**，不是 PR 的 worktree，也不是使用者的專案：PR 是別人寫的，裡面可以放給 AI 工具讀的
  指示檔（AGENTS.md、CLAUDE.md…）、hooks 與 MCP 設定，不能讓工具讀到。用完就刪掉這個資料夾。
- **工具全部關掉**（讀寫檔案、shell、網路、MCP），不載入專案層的指示檔、hooks 與 MCP 設定。每個工具能關到什麼程度
  不一樣，寫在 :data:`CLI_TOOLS` 各自的選項與 ``references/ai-providers.md``。
- **提示從 stdin 送**：放在參數裡會被其他程式從行程清單看到，也有長度上限。三個工具都支援從 stdin 讀。
  Claude Code 的系統提示用 ``--system-prompt`` 參數送，那段是這個 skill 固定的文字，不含 PR 的內容。
- **子行程的環境變數只留必要的**（:func:`child_env`）：``GITEA_TOKEN``、各家的 API key、讓工具自動允許所有工具的變數
  （例如 ``COPILOT_ALLOW_ALL``）一律不傳下去。工具改用它自己存的登入。
- **逾時或取消時把整組行程結束掉**（新的 process group，先 SIGTERM 再 SIGKILL），暫存資料夾刪掉。
- 設定檔與頁面都不能指定要執行什麼指令：要跑的程式只會是這張表上寫死的名稱，在 PATH 上找。
"""
from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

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
    short_detail,
)

# 每個工具都需要的環境變數：找得到程式與家目錄、語系、暫存資料夾，以及公司網路常見的 proxy 與憑證設定。
# 刻意不含任何 token 或 API key（包含 GITEA_TOKEN、GH_TOKEN、ANTHROPIC_API_KEY、OPENAI_API_KEY…）。
COMMON_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TMPDIR", "TZ",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
    "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "USERPROFILE",
)
_KILL_GRACE = 2.0
_ORPHAN_GRACE = 0.5   # 主行程結束後，留在背景、還握著輸出的子行程最多再等多久
_MAX_STDERR = 64 * 1024
_MAX_LINE = 4 * 1024 * 1024
_VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)?")
# Effort 的值只會是小寫英文字（設定存檔時已經對過那一家的級別）；組參數前再擋一次，不讓任何別的字進到命令列
_EFFORT_RE = re.compile(r"[a-z]{2,16}")
_MODELS_TIMEOUT = 30.0


class CliTool:
    """一個命令列工具怎麼呼叫。子類別定義選項、提示怎麼送、輸出怎麼讀、錯誤怎麼認。"""

    command = ""
    env_keep: Tuple[str, ...] = ()
    env_set: Dict[str, str] = {}
    install_hint = ""
    # (正規式, 原因代碼, 白話)；依序比對，第一個中的算數。比不到的一律附原文。
    error_patterns: Tuple[Tuple[str, str, str], ...] = ()

    # 列模型：依序試這幾個指令（都不花額度、不問 AI），第一個列得出模型的算數；沒有列模型的指令時用 alias_models
    models_args: Tuple[Tuple[str, ...], ...] = ()
    alias_models: Tuple[Tuple[str, str], ...] = ()
    models_note = ""

    def args(self, conn: Connection, workdir: str, request: ChatRequest) -> List[str]:
        raise NotImplementedError

    def effort_args(self, effort: str) -> List[str]:
        """把 Effort 交給工具的參數；不支援時是空的。"""
        return []

    def _effort(self, conn: Connection) -> List[str]:
        return self.effort_args(conn.effort) if conn.effort and _EFFORT_RE.fullmatch(conn.effort) else []

    def parse_models(self, text: str) -> List[Dict[str, Any]]:
        """從列模型指令的輸出讀出 ``[{"id", "name", "efforts"?, "default_effort"?}]``。"""
        return []

    def prompt(self, request: ChatRequest) -> str:
        return request.plain_prompt(include_system=True)

    def parse(self, stdout: Any, state: Dict[str, Any]) -> Iterator[Any]:
        """預設：純文字，讀到多少就送多少。"""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            chunk = stdout.read1(65536)
            if not chunk:
                break
            text = decoder.decode(chunk)
            if text:
                yield TextChunk(text)
        tail = decoder.decode(b"", final=True)
        if tail:
            yield TextChunk(tail)


# 三個工具共用、文件沒有逐字寫出來的情況（額度、頻率）：用常見的字眼判斷，原文一定附在後面讓使用者自己看。
_GENERIC_PATTERNS: Tuple[Tuple[str, str, str], ...] = (
    (r"(?i)unknown option|unexpected argument|unrecognized (?:option|argument)|invalid value for '--"
     r"|unknown configuration field|unknown feature flag",
     "cli_outdated", "命令列工具不認得需要的選項，版本可能太舊。請先更新這個工具。"),
    (r"(?i)(?:reasoning[ _-]?effort|effort(?: level)?)\b.{0,80}\b(?:not supported|unsupported|not available|invalid)",
     "effort_rejected", "這個模型不收選的那一級 Effort。"),
    (r"(?i)rate.?limit", "rate_limit", "請求太頻繁，被限流了。等一下再問。"),
    (r"(?i)quota|usage limit|limit reached|credit balance|out of credits|insufficient",
     "billing", "額度看起來用完了（判斷依據是工具的訊息，原文附在後面）。"),
)


class CopilotTool(CliTool):
    """GitHub Copilot CLI（``copilot``）。

    依據 docs.github.com 的「GitHub Copilot CLI programmatic reference」與 ``copilot --help``（1.0.105）：

    - 提示從 stdin 送（文件範例 ``echo "…" | copilot``；有 ``-p`` 時 stdin 會被忽略，所以不加 ``-p``）
    - ``-s`` 只輸出回答；``--stream on`` 逐段輸出
    - ``--deny-tool`` 拒絕文件列出的每一種權限（shell、write、read、url、memory）；不給任何 ``--allow-*``，
      需要批准的請求在不互動模式下一律被拒，不會卡住
    - ``--no-custom-instructions`` 不讀 AGENTS.md、``.github/copilot-instructions.md`` 等指示檔；
      ``--disable-builtin-mcps`` 關掉內建的 MCP 伺服器；``--no-ask-user`` 不問使用者問題
    - 不加 ``--trust-folder``：不互動模式預設不載入工作目錄的 hooks、MCP 與 extensions
    - 不關自動更新：關掉的話 copilot 會改跑安裝檔內建的舊版（實測 1.0.100，而使用者平常跑的是已下載的 1.0.105），
      旗標與登入狀態可能和使用者平常用的不一樣
    """

    command = "copilot"
    env_keep = ("COPILOT_HOME", "GH_HOST", "COPILOT_GH_HOST")
    env_set = {"NO_COLOR": "1"}
    install_hint = "安裝方式見 GitHub 的 Copilot CLI 文件；裝好後在終端機執行 copilot 登入。"
    error_patterns = (
        (r"No authentication information found|not (?:logged|signed) in|copilot login",
         "not_logged_in", "copilot 還沒有登入。請在終端機執行 copilot，照畫面登入 GitHub。"),
        (r"Authentication failed|Classic Personal Access Tokens",
         "not_logged_in", "copilot 的登入失效了。請在終端機執行 copilot 重新登入。"),
        (r"Access denied by policy settings|disabled by (?:your )?(?:organization|enterprise)",
         "disabled_by_admin", "公司的管理員沒有開放這個帳號使用 Copilot CLI（或沒有 Copilot 授權）。請洽管理員，或改用別家。"),
    )

    # 模型清單：``copilot help config`` 的 ``model`` 那一段列出這個版本認得的全部模型（本機、不連網、不花額度）。
    # 公司關掉的模型也在裡面，選到不能用的，問的時候 copilot 會回錯誤（照原文附在後面）
    models_args = (("help", "config"),)
    models_note = "列的是這個版本認得的全部模型，公司關掉的也在裡面。選到不能用的，問的時候會寫原因。"

    def args(self, conn: Connection, workdir: str, request: ChatRequest) -> List[str]:
        args = [
            "-s", "--stream", "on", "--no-color",
            "--no-custom-instructions", "--no-ask-user", "--disable-builtin-mcps",
            "--deny-tool", "shell", "write", "read", "url", "memory",
        ]
        if conn.model:
            args += ["--model", conn.model]
        return args + self._effort(conn)

    def effort_args(self, effort: str) -> List[str]:
        # ``copilot --help``（1.0.105）：--reasoning-effort <level>，none、minimal、low、medium、high、xhigh、max
        return ["--reasoning-effort", effort]

    def parse_models(self, text: str) -> List[Dict[str, Any]]:
        models: List[Dict[str, Any]] = []
        inside = False
        for line in text.splitlines():
            if re.match(r"^\s*`model`\s*:", line):
                inside = True
                continue
            if not inside:
                continue
            item = re.match(r'^\s*-\s*"([^"\s]{1,200})"\s*$', line)
            if item:
                models.append({"id": item.group(1), "name": item.group(1)})
            elif models and (not line.strip() or re.match(r"^\s*`", line)):
                break  # 這一段結束（空行，或下一個設定）
        return models


class ClaudeTool(CliTool):
    """Claude Code（``claude``）。

    依據 code.claude.com/docs 的 CLI reference 與 headless 文件、``claude --help``（2.1.330）：

    - ``-p`` 不給提示文字時從 stdin 讀（上限 10MB）
    - ``--tools ""`` 關掉所有內建工具；``--strict-mcp-config``（沒有給 ``--mcp-config``）不載入任何 MCP 伺服器，
      ``--disallowedTools mcp__*`` 再保險一次
    - ``--setting-sources user``：不讀專案層與 local 的設定（專案的 hooks、權限規則都在那裡）
    - ``--system-prompt``：換掉 Claude Code 預設的系統提示，改用 pr-review 固定的那一段
    - ``--no-session-persistence``：不保存這次對話；``--disable-slash-commands``：不載入 skills 與指令
    - 不用 ``--bare``：它只接受 ``ANTHROPIC_API_KEY``，不讀使用者的登入，而這裡刻意不傳任何 API key
    - ``--output-format stream-json --include-partial-messages --verbose``：逐段輸出文字，最後一行是結果與用量
    """

    command = "claude"
    env_keep = ("CLAUDE_CONFIG_DIR",)
    env_set = {"NO_COLOR": "1"}
    install_hint = "安裝方式見 code.claude.com 的 Claude Code 文件；裝好後在終端機執行 claude 並用 /login 登入。"
    error_patterns = (
        (r"Not logged in|Please run /login", "not_logged_in", "claude 還沒有登入。請在終端機執行 claude，用 /login 登入。"),
        (r"Invalid API key|OAuth token has expired|token (?:has )?expired",
         "not_logged_in", "claude 的登入失效了。請在終端機執行 claude，用 /login 重新登入。"),
        (r"organization has been disabled|has disabled Claude",
         "disabled_by_admin", "公司的管理員關掉了這個帳號使用 Claude 的權限。請洽管理員，或改用別家。"),
        (r"session limit|weekly limit|usage limit|Credit balance is too low",
         "billing", "Claude 的用量額度用完了，要等額度重置，或改用別家。"),
    )

    # 沒有列模型的指令：列它認得的別名，會自動指到那個系列最新的版本（code.claude.com 的 model configuration）
    alias_models = (("fable", "fable"), ("opus", "opus"), ("sonnet", "sonnet"), ("haiku", "haiku"))
    models_note = "這個工具沒有列模型的指令，列的是它認得的別名，會自動指到最新的版本。"

    def args(self, conn: Connection, workdir: str, request: ChatRequest) -> List[str]:
        args = [
            "-p", "--output-format", "stream-json", "--include-partial-messages", "--verbose",
            "--tools", "", "--strict-mcp-config", "--disallowedTools", "mcp__*",
            "--setting-sources", "user", "--no-session-persistence", "--disable-slash-commands",
            "--system-prompt", request.system,
        ]
        if conn.model:
            args += ["--model", conn.model]
        return args + self._effort(conn)

    def effort_args(self, effort: str) -> List[str]:
        # ``claude --help``（2.1.336）：--effort <level>，low、medium、high、xhigh、max；模型不收時工具自己降級
        return ["--effort", effort]

    def prompt(self, request: ChatRequest) -> str:
        return request.plain_prompt(include_system=False)

    def parse(self, stdout: Any, state: Dict[str, Any]) -> Iterator[Any]:
        streamed = False
        for item in _json_lines(stdout):
            kind = item.get("type")
            if kind == "stream_event":
                event = _obj(item.get("event"))
                delta = _obj(event.get("delta"))
                if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta" and delta.get("text"):
                    streamed = True
                    yield TextChunk(delta["text"])
            elif kind == "assistant" and not streamed:
                # 沒有逐段輸出時（例如舊版不支援），改用完整的訊息
                content = _obj(item.get("message")).get("content")
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                        streamed = True
                        yield TextChunk(block["text"])
            elif kind == "result":
                if item.get("is_error") or str(item.get("subtype", "")).startswith("error"):
                    state["error_text"] = str(item.get("result") or item.get("subtype") or "")
                    return
                if not streamed and item.get("result"):
                    yield TextChunk(str(item["result"]))
                usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
                keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                state["finished"] = Finished(
                    "max_tokens" if item.get("stop_reason") == "max_tokens" else "end_turn",
                    {key: int(usage[key]) for key in keys if isinstance(usage.get(key), int)} or None,
                )


class CodexTool(CliTool):
    """OpenAI Codex CLI（``codex exec``）。

    依據 learn.chatgpt.com 的 non-interactive mode 與 config reference（developers.openai.com/codex 轉過去的）、
    ``codex exec --help``（0.171.0）：

    - ``codex exec -``：從 stdin 讀提示；不在 git repo 裡要加 ``--skip-git-repo-check``
    - ``--sandbox read-only`` 加上 ``-c features.shell_tool=false``：關掉 shell 工具，而不只是唯讀
    - ``-c web_search="disabled"``、``features.view_image=false``、``agents.enabled=false``、``features.apps=false``、
      ``features.hooks=false``：關掉網路搜尋、看圖、子代理、apps 與 hooks
    - ``--ignore-user-config``：不讀 ``$CODEX_HOME/config.toml``（使用者設定的 MCP 伺服器在那裡）；登入仍用 CODEX_HOME
    - ``--ignore-rules``：不讀 execpolicy 的 ``.rules``；``--ephemeral``：不保存這次的 session
    - ``-c approval_policy="never"``：需要批准的動作直接拒絕，不會等人回答
    - ``--strict-config``：``-c`` 的鍵寫錯或在新版被改名時直接報錯，而不是靜默無效、讓工具留著
      （依 0.171.0 原始碼 ``config/src/loader/mod.rs``：它也檢查 ``-c`` 覆寫）
    - ``--json``：JSONL 事件；回答在 ``item.*`` 的 ``agent_message``，用量在 ``turn.completed``

    這組設定鍵在 0.171.0 的原始碼裡都找得到、拼法正確（``features.shell_tool``、``features.view_image``、
    ``features.apps``、``features.hooks``、頂層的 ``web_search``、``[agents].enabled``）；``read_file``／``list_dir``／
    ``grep_files`` 這類實驗工具在 0.120～0.129 已經移除。關不掉的：``apply_patch``（由模型目錄決定，寫入被唯讀 sandbox 擋下）、
    code mode 的 ``exec``（V8 裡沒有檔案系統，只能呼叫剩下的工具），以及系統層或雲端管理的設定裡定義的 MCP 伺服器。
    """

    command = "codex"
    env_keep = ("CODEX_HOME",)
    env_set = {"NO_COLOR": "1"}
    install_hint = "安裝方式見 OpenAI 的 Codex CLI 文件；裝好後在終端機執行 codex login。"
    error_patterns = (
        (r"(?i)not logged in|codex login|401 Unauthorized|unauthorized|authentication",
         "not_logged_in", "codex 還沒有登入或登入失效。請在終端機執行 codex login。"),
        (r"(?i)disabled by (?:your )?(?:workspace|organization|admin)|admin has disabled",
         "disabled_by_admin", "公司的管理員關掉了這個帳號使用 Codex 的權限。請洽管理員，或改用別家。"),
    )

    def args(self, conn: Connection, workdir: str, request: ChatRequest) -> List[str]:
        args = [
            "exec", "--json", "--color", "never", "--skip-git-repo-check", "--ephemeral", "--strict-config",
            "--ignore-user-config", "--ignore-rules", "--sandbox", "read-only", "-C", workdir,
            "-c", "features.shell_tool=false", "-c", 'web_search="disabled"', "-c", "features.view_image=false",
            "-c", "agents.enabled=false", "-c", "features.apps=false", "-c", "features.hooks=false",
            "-c", 'approval_policy="never"',
        ]
        if conn.model:
            args += ["-m", conn.model]
        return args + self._effort(conn) + ["-"]

    # 模型目錄：``codex debug models``（JSON，官方標成實驗性質）。先試預設（會更新目錄），不行再試 --bundled（只讀程式內建的）。
    # 只列 visibility 是 list 的；每個模型有自己支援的 Effort（supported_reasoning_levels）與預設（default_reasoning_level）
    models_args = (("debug", "models"), ("debug", "models", "--bundled"))
    models_note = "列的是 codex 的模型目錄裡給人選的那幾個；Effort 只列那個模型支援的級別。"

    def effort_args(self, effort: str) -> List[str]:
        # config reference：model_reasoning_effort（-c 覆寫；--strict-config 會擋下寫錯的鍵）
        return ["-c", f'model_reasoning_effort="{effort}"']

    def parse_models(self, text: str) -> List[Dict[str, Any]]:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return []
        items = data.get("models") if isinstance(data, dict) else data
        models: List[Dict[str, Any]] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("visibility") != "list" or not isinstance(item.get("slug"), str):
                continue
            levels = [
                str(level.get("effort")) for level in item.get("supported_reasoning_levels") or []
                if isinstance(level, dict) and isinstance(level.get("effort"), str) and _EFFORT_RE.fullmatch(level["effort"])
            ]
            default = item.get("default_reasoning_level")
            models.append({
                "id": item["slug"], "name": str(item.get("display_name") or item["slug"]),
                "efforts": levels, "default_effort": default if isinstance(default, str) else "",
            })
        return models

    def parse(self, stdout: Any, state: Dict[str, Any]) -> Iterator[Any]:
        sent: Dict[str, int] = {}
        for item in _json_lines(stdout):
            kind = str(item.get("type") or "")
            if kind.startswith("item."):
                body = _obj(item.get("item"))
                if body.get("type") != "agent_message" or not isinstance(body.get("text"), str):
                    continue
                key = str(body.get("id") or "")
                text = body["text"]
                already = sent.get(key, 0)
                if len(text) > already:
                    sent[key] = len(text)
                    yield TextChunk(text[already:])
            elif kind == "turn.completed":
                usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
                mapped = {
                    "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                    "cache_read_input_tokens": usage.get("cached_input_tokens"),
                }
                state["finished"] = Finished(
                    "end_turn", {key: int(value) for key, value in mapped.items() if isinstance(value, int)} or None
                )
                return
            elif kind == "turn.failed":
                error = item.get("error")
                state["error_text"] = str(error.get("message") if isinstance(error, dict) else error)
                return
            elif kind == "error":
                # 可能只是重新連線的通知，真的失敗時後面會有 turn.failed 或非 0 的結束碼
                state.setdefault("notices", []).append(str(item.get("message") or ""))


CLI_TOOLS: Dict[str, CliTool] = {"copilot": CopilotTool(), "claude": ClaudeTool(), "codex": CodexTool()}


def _obj(value: Any) -> Dict[str, Any]:
    """欄位是物件才用它，否則當成空的（工具的輸出格式和預期不一樣時不要讓程式掛掉）。"""
    return value if isinstance(value, dict) else {}


def _json_lines(stdout: Any) -> Iterator[Dict[str, Any]]:
    while True:
        raw = stdout.readline(_MAX_LINE + 1)
        if not raw:
            return
        try:
            value = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue  # 不是 JSON 的行（例如工具印的提示）略過
        if isinstance(value, dict):
            yield value


def child_env(tool: CliTool, source: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """子行程的環境變數：只留 :data:`COMMON_ENV` 與這個工具自己需要的，再加上固定的設定。"""
    source = dict(os.environ if source is None else source)
    keep = set(COMMON_ENV) | set(tool.env_keep)
    env = {key: value for key, value in source.items() if key in keep}
    env.update(tool.env_set)
    return env


def find_executable(tool: CliTool) -> Optional[str]:
    """在 PATH 上找這個工具；找不到回傳 None。"""
    return shutil.which(tool.command, path=os.environ.get("PATH"))


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    """結束整組行程：先請它結束（SIGTERM），過一下還有成員就強制結束（SIGKILL）。

    主行程已經結束時也照做：它留在背景的子行程（例如還握著輸出的那種）一樣要收掉（需求來源：獨立複查第 D 則）。
    行程開在新的 session 裡，group id 就是主行程的 pid，主行程結束後只要還有成員，這個 group 就還在。
    """
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return
    deadline = time.monotonic() + _KILL_GRACE
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _group_alive(pgid):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=_KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass


def _reap_when_done(proc: "subprocess.Popen[bytes]") -> None:
    """主行程一結束，就把留在背景的子行程收掉：不然它們握著輸出不放，讀的這一邊會一直等到逾時。"""
    proc.wait()
    time.sleep(_ORPHAN_GRACE)
    _kill_group(proc)


def _classify(tool: CliTool, text: str) -> Tuple[str, str]:
    for pattern, cause, message in tool.error_patterns + _GENERIC_PATTERNS:
        if re.search(pattern, text):
            return cause, message
    return "cli_failed", f"{tool.command} 執行失敗了（原文附在後面）。"


def stream_cli(conn: Connection, request: ChatRequest, cancel: Optional[CancelToken] = None) -> Iterator[Any]:
    """執行命令列工具問一次，一段一段回傳 :class:`TextChunk`，最後是 :class:`Finished`。"""
    tool = CLI_TOOLS.get(conn.provider.cli)
    if tool is None:
        raise AiError("unknown_provider", "不認得這個命令列工具。")
    cancel = cancel or CancelToken()
    executable = find_executable(tool)
    if not executable:
        raise AiError("not_installed", f"這台電腦找不到 {tool.command}。{tool.install_hint}")
    cancel.raise_if_cancelled()

    workdir = tempfile.mkdtemp(prefix="pr-review-ai-")
    stderr_chunks: List[bytes] = []
    state: Dict[str, Any] = {}
    emitted = False
    proc: Optional["subprocess.Popen[bytes]"] = None
    remove: Callable[[], None] = lambda: None
    try:
        with Deadline(cancel, conn.timeout):
            failure = ""
            try:
                proc = subprocess.Popen(
                    [executable, *tool.args(conn, workdir, request)],
                    cwd=workdir, env=child_env(tool), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True,
                )
            except OSError as exc:  # 例如執行檔壞了、沒有執行權限、指到不存在的直譯器
                failure = short_detail(f"{type(exc).__name__}: {exc.strerror or exc}")
            if proc is None:
                raise AiError("cli_failed", f"這台電腦上的 {tool.command} 跑不起來，可能沒有裝好。請在終端機執行 {tool.command} --version 確認。",
                              detail=failure)
            running = proc
            threading.Thread(target=_reap_when_done, args=(running,), daemon=True).start()
            remove = cancel.on_cancel(lambda: _kill_group(running))
            prompt = tool.prompt(request).encode("utf-8")
            threading.Thread(target=_feed, args=(running, prompt), daemon=True).start()
            reader = threading.Thread(target=_drain, args=(running, stderr_chunks), daemon=True)
            reader.start()
            malformed = False
            try:
                for event in tool.parse(running.stdout, state):
                    emitted = True
                    yield event
            except (AttributeError, TypeError, KeyError, IndexError):
                malformed = True
            if malformed:
                raise AiError("bad_response", f"{tool.command} 的輸出格式和預期的不一樣，可能是版本改了。", partial=emitted)
            try:
                running.wait(timeout=30)
            except subprocess.TimeoutExpired:
                _kill_group(running)
            reader.join(timeout=5)
        cancel.raise_if_cancelled(emitted)
        stderr = b"".join(stderr_chunks).decode("utf-8", "replace")
        if state.get("error_text") or proc.returncode != 0:
            raw = "\n".join(part for part in (state.get("error_text", ""), *state.get("notices", []), stderr) if part)
            cause, message = _classify(tool, raw)
            if cause == "effort_rejected" and not conn.effort:
                cause, message = "cli_failed", f"{tool.command} 執行失敗了（原文附在後面）。"
            if proc.returncode not in (0, None) and cause == "cli_failed":
                message = f"{tool.command} 執行失敗了（結束碼 {proc.returncode}，原文附在後面）。"
            raise AiError(cause, message, detail=short_detail(raw or "（沒有任何輸出）"), partial=emitted)
        yield state.get("finished") or Finished("end_turn", None)
    finally:
        remove()
        if proc is not None:
            _kill_group(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
        shutil.rmtree(workdir, ignore_errors=True)


def _feed(proc: "subprocess.Popen[bytes]", data: bytes) -> None:
    """把提示寫進 stdin 再關掉（另開執行緒，免得提示很長時和讀 stdout 互相卡住）。"""
    try:
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.close()
    except (OSError, ValueError):
        pass


def _drain(proc: "subprocess.Popen[bytes]", chunks: List[bytes]) -> None:
    """收集 stderr（最多 64KB），判斷錯誤原因時用。"""
    size = 0
    try:
        assert proc.stderr is not None
        while True:
            chunk = proc.stderr.read1(8192)
            if not chunk:
                break
            if size < _MAX_STDERR:
                chunks.append(chunk[: _MAX_STDERR - size])
                size += len(chunk)
    except (OSError, ValueError):
        pass


def list_cli_models(cli: str) -> Dict[str, Any]:
    """這個命令列工具能選的模型：``{"models": [{"id", "name", "efforts"?, "default_effort"?}], "source", "note"}``。

    只執行不花額度的指令（``copilot help config``、``codex debug models``），和提問一樣在空的暫存資料夾、用過濾過的環境變數、有逾時。
    沒有列模型的指令（Claude Code）時回傳它認得的別名。列不出來時丟出 :class:`AiError`（頁面改讓使用者自己填）。
    """
    tool = CLI_TOOLS.get(cli)
    if tool is None:
        raise AiError("unknown_provider", "不認得這個命令列工具。")
    if tool.alias_models:
        return {"models": [{"id": alias, "name": name} for alias, name in tool.alias_models], "source": "aliases", "note": tool.models_note}
    executable = find_executable(tool)
    if not executable:
        raise AiError("not_installed", f"這台電腦找不到 {tool.command}。{tool.install_hint}")
    problem = ""
    for args in tool.models_args:
        workdir = tempfile.mkdtemp(prefix="pr-review-ai-")
        try:
            result = subprocess.run(
                [executable, *args], cwd=workdir, env=child_env(tool), capture_output=True,
                stdin=subprocess.DEVNULL, timeout=_MODELS_TIMEOUT, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problem = short_detail(f"{type(exc).__name__}: {exc}")
            continue
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        if result.returncode == 0:
            models = tool.parse_models(result.stdout.decode("utf-8", "replace"))
            if models:
                return {"models": models, "source": " ".join(args), "note": tool.models_note}
        problem = short_detail(result.stderr.decode("utf-8", "replace") or f"結束碼 {result.returncode}")
    raise AiError("bad_response", f"{tool.command} 沒有列出模型（這個指令可能改了）。可以直接填模型名稱。", detail=problem)


def cli_status(cli: str, check_version: bool = True) -> Dict[str, Any]:
    """不花額度的狀態檢查：有沒有安裝、版本（只執行 ``--version``，在空的暫存資料夾、用過濾過的環境變數）。"""
    tool = CLI_TOOLS.get(cli)
    if tool is None:
        return {"installed": False, "version": "", "message": "不認得這個命令列工具。"}
    executable = find_executable(tool)
    if not executable:
        return {"installed": False, "version": "", "message": f"這台電腦找不到 {tool.command}。{tool.install_hint}"}
    if not check_version:
        return {"installed": True, "version": "", "message": ""}
    workdir = tempfile.mkdtemp(prefix="pr-review-ai-")
    try:
        result = subprocess.run(
            [executable, "--version"], cwd=workdir, env=child_env(tool), capture_output=True,
            stdin=subprocess.DEVNULL, timeout=20, check=False,
        )
        text = (result.stdout or result.stderr).decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return {"installed": True, "version": "", "message": f"找到 {tool.command}，但讀不到它的版本。"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    match = _VERSION_RE.search(text)
    return {"installed": True, "version": match.group(0) if match else "", "message": ""}
