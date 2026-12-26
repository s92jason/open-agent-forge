#!/usr/bin/env python3
"""
submission_manager.py
=====================
管理候選人交來的作業：給 repo 網址就 clone 到設定的資料夾、偵測是哪一題、
蒐集 git 歷史與 AI 工具留下的痕跡、記下每次評分的結果。

CLI 介面：
  python3 submission_manager.py settings [--workspace <dir>] [--pending-days <n>] …
                                                               # 看／設定作業 clone 到哪個資料夾與清理門檻
  python3 submission_manager.py fetch <url> [--branch <b>] [--name <id>]
                                                               # clone；已經 clone 過就更新
  python3 submission_manager.py detect <id|path>               # 用各題的關鍵字判斷是哪一題
  python3 submission_manager.py inspect <id|path>              # git 歷史、AI 痕跡、和其他作業相同的檔（只列事實）
  python3 submission_manager.py record <id|path> --assignment <name> [--score <n>]
                                       [--ai-level <level>] [--replace-last | --drift-check] --report -
                                                               # 記下一次評分的結果與報告
  python3 submission_manager.py list                           # 列出所有作業紀錄（含狀態）

record 與規則表計分（review_manager.py score）的關係：
  score 會把計分結果存成 ``submissions/<id>/last-score.json``。record 時如果它的題目、HEAD 與評分標準指紋
  都和這次相同，就把成績卡（算出來的分數、各面向扣分、命中的規則）一起寫進這筆評分，``--score`` 可以省略；
  使用者調整過、``--score`` 和算出來的不同時照使用者給的存，另記 ``manual_adjustment: true``。
  ``--drift-check`` 是「參考樣本用新標準重評」：結果寫進 ``drift_checks``，不動 ``grades``。

所有輸出為 JSON 格式（包含錯誤）。流程要依錯誤分支時看 ``reason`` 欄位，不要比對訊息文字。

安全前提 —— 候選人的 repo 是不可信的輸入：
  - 只接受 https 與 ssh 網址，並用 git 的 ``protocol.allow`` 再擋一次
    （``ext::`` 之類的 transport 可以讓 git 執行任意指令）
  - 不抓 submodule；symlink 一律 checkout 成普通文字檔
    （否則 repo 裡一個指向家目錄檔案的連結，會讓評分時把那個檔讀進對話）
  - 本腳本只跑 git，不執行 repo 裡的任何東西（不跑 gradlew、不跑測試）
  - commit 訊息、作者名稱等候選人可以控制的字串，輸出前截斷並去掉控制字元
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, NoReturn, Optional, Sequence
from urllib.parse import unquote, urlsplit

# 不假設工作目錄：同資料夾的 hw_store 一律從腳本所在位置找
sys.path.insert(0, str(Path(__file__).resolve().parent))
import code_fingerprint  # noqa: E402
import hw_store  # noqa: E402
import rubric  # noqa: E402
from hw_store import json_error, json_output  # noqa: E402

# ---------------------------------------------------------------------------
# 常數
# ---------------------------------------------------------------------------

# 接受的網址 scheme，同時也是交給 git 的 protocol 白名單
ALLOWED_SCHEMES: tuple[str, ...] = ("https", "ssh")
GIT_TIMEOUT_SECONDS = 900
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
SEGMENT_PATTERN = re.compile(r"[A-Za-z0-9._~-]+")
HOST_PATTERN = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
SCP_LIKE = re.compile(r"(?P<user>[A-Za-z0-9._-]+)@(?P<host>[A-Za-z0-9.-]+):(?P<path>[^/\s][^\s]*)")

# 網址裡「repo 之後」會出現的網頁路徑（GitHub／Gitea／Bitbucket 的寫法；GitLab 用 /-/ 分隔）
WEB_UI_SEGMENTS = frozenset({
    "tree", "blob", "src", "commits", "commit", "pull", "pulls", "issues", "actions",
    "releases", "tags", "branches", "wiki", "compare", "activity", "archive", "raw",
})

# 掃描作業內容時跳過的資料夾（版控資料與建置產物）
SKIP_DIRS = frozenset({".git", "build", ".gradle", ".idea", ".kotlin", ".cxx", "node_modules", "captures"})
CODE_SUFFIXES: tuple[str, ...] = (".kt", ".kts", ".java")
TEXT_SUFFIXES: tuple[str, ...] = CODE_SUFFIXES + (
    ".xml", ".gradle", ".toml", ".md", ".txt", ".json", ".properties", ".pro", ".yml", ".yaml",
)
MAX_FILE_BYTES = 512 * 1024
MAX_SCAN_FILES = 5000
MAX_SAMPLES = 20          # 每一類痕跡最多列幾筆
KEYWORD_SAMPLES = 3       # 每個關鍵字最多列幾個出現位置
MAX_COMMITS = 2000
MAX_COMMITS_LISTED = 40   # 輸出裡最多列幾個 commit；作業通常遠少於這個數

# 「短時間內出現大量程式碼」的門檻：與前一個 commit 相隔的時間內，平均每分鐘新增的程式碼行數。
# 只是把數字標出來給審查者看，不是判定：一次 commit 一大包、或把寫好的東西拆開連續 commit 的人也會中。
BURST_MIN_CODE_LINES = 200
BURST_LINES_PER_MINUTE = 20

AI_LEVELS: tuple[str, ...] = ("confirmed", "likely", "inconclusive", "none")

# 作業的狀態：pending 待決定（預設）、interview 面試、hired 錄取、rejected 未錄取。由 history_manager.py mark 設定
STATUSES: tuple[str, ...] = ("pending", "interview", "hired", "rejected")


@dataclass(frozen=True)
class TracePattern:
    """AI 工具會留在 repo 裡的檔案或資料夾。

    pattern 不含 ``/`` 時比對檔名（fnmatch 語法、不分大小寫）；含 ``/`` 時比對相對路徑的結尾。
    strength：``direct`` 是工具自己的設定檔（看到就代表開發環境裡有這個工具）；
    ``reference`` 是 agent 常產生、但人也會自己寫的文件（要讀內容才知道）。
    新增一個工具只加一列，不用改掃描的程式。
    """

    tool: str
    pattern: str
    strength: str = "direct"


TRACE_PATTERNS: tuple[TracePattern, ...] = (
    TracePattern("Claude Code", "CLAUDE.md"),
    TracePattern("Claude Code", "CLAUDE.local.md"),
    TracePattern("Claude Code", ".claude"),
    TracePattern("AGENTS.md（Codex、Cursor、Copilot、Jules 等多家共用）", "AGENTS.md"),
    TracePattern("AGENTS.md（Codex、Cursor、Copilot、Jules 等多家共用）", "AGENT.md"),
    TracePattern("Agent 共用設定", ".agents"),
    TracePattern("Cursor", ".cursor"),
    TracePattern("Cursor", ".cursorrules"),
    TracePattern("Cursor", ".cursorignore"),
    TracePattern("Cursor", ".cursorindexingignore"),
    TracePattern("GitHub Copilot", ".github/copilot-instructions.md"),
    TracePattern("GitHub Copilot", ".github/instructions"),
    TracePattern("GitHub Copilot", ".github/prompts"),
    TracePattern("GitHub Copilot", ".github/chatmodes"),
    TracePattern("GitHub Copilot", ".github/agents"),
    TracePattern("OpenAI Codex", ".codex"),
    TracePattern("Gemini", "GEMINI.md"),
    TracePattern("Gemini", ".gemini"),
    TracePattern("Gemini", ".geminiignore"),
    TracePattern("Gemini（Android Studio）", ".aiexclude"),
    TracePattern("Windsurf", ".windsurfrules"),
    TracePattern("Windsurf", ".windsurf"),
    TracePattern("Windsurf", ".codeiumignore"),
    TracePattern("Cline", ".clinerules"),
    TracePattern("Cline", ".cline"),
    TracePattern("Cline", ".clineignore"),
    TracePattern("Cline", "memory-bank"),
    TracePattern("Roo Code", ".roo"),
    TracePattern("Roo Code", ".roorules"),
    TracePattern("Roo Code", ".roomodes"),
    TracePattern("Kilo Code", ".kilocode"),
    TracePattern("Aider", ".aider*"),
    TracePattern("JetBrains Junie", ".junie"),
    TracePattern("Kiro", ".kiro"),
    TracePattern("Continue", ".continue"),
    TracePattern("Continue", ".continuerules"),
    TracePattern("Trae", ".trae"),
    TracePattern("Augment", ".augment"),
    TracePattern("Augment", ".augment-guidelines"),
    TracePattern("Amazon Q", ".amazonq"),
    TracePattern("Goose", ".goosehints"),
    TracePattern("OpenCode", "opencode.json"),
    TracePattern("OpenCode", "opencode.jsonc"),
    TracePattern("OpenCode", ".opencode"),
    TracePattern("Qwen Code", "QWEN.md"),
    TracePattern("Qwen Code", ".qwen"),
    TracePattern("Warp", "WARP.md"),
    TracePattern("Crush", "CRUSH.md"),
    TracePattern("Spec Kit", ".specify"),
    TracePattern("Bolt", ".bolt"),
    TracePattern("Replit Agent", "replit.md"),
    TracePattern("MCP 設定", ".mcp.json"),
    TracePattern("MCP 設定", ".vscode/mcp.json"),
    # 以下是 agent 常產生、但人也會自己寫的文件：要讀內容才知道，所以只列為參考
    TracePattern("規劃文件", "PLAN.md", "reference"),
    TracePattern("規劃文件", "IMPLEMENTATION_PLAN.md", "reference"),
    TracePattern("規劃文件", "PROGRESS.md", "reference"),
    TracePattern("規劃文件", "TASKS.md", "reference"),
    TracePattern("規劃文件", "PRD.md", "reference"),
    TracePattern("提示詞文件", "PROMPT.md", "reference"),
    TracePattern("提示詞文件", "PROMPTS.md", "reference"),
    TracePattern("提示詞文件", "prompts", "reference"),
)

# commit 的作者／提交者／訊息裡，各家 AI 工具會留下的字樣（不分大小寫、逐行比對）
AI_COMMIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (tool, re.compile(pattern, re.IGNORECASE | re.MULTILINE))
    for tool, pattern in (
        ("Claude Code", r"noreply@anthropic\.com|co-authored-by:\s*claude\b|generated with \[?claude code|^claude-session:"),
        ("Cursor", r"cursoragent@cursor\.com|co-authored-by:\s*cursor\b|made with cursor"),
        ("GitHub Copilot", r"copilot-swe-agent|co-authored-by:\s*copilot\b|\+copilot@users\.noreply\.github\.com|^agent-logs-url:"),
        ("OpenAI Codex", r"co-authored-by:\s*(codex|chatgpt)\b|chatgpt-codex-connector|@openai\.com"),
        ("Aider", r"\(aider\)|co-authored-by:\s*aider\b|^aider:"),
        ("Devin", r"devin-ai-integration|co-authored-by:\s*devin\b"),
        ("Jules", r"google-labs-jules|co-authored-by:\s*jules\b"),
        ("Gemini", r"co-authored-by:\s*gemini\b|gemini-cli|gemini-code-assist"),
        ("Amp", r"amp@ampcode\.com|^amp-thread-id:|co-authored-by:\s*amp\b"),
        ("Windsurf", r"co-authored-by:\s*(windsurf|cascade|codeium)\b"),
        ("JetBrains Junie", r"junie@jetbrains\.com|co-authored-by:\s*junie\b"),
        ("Kiro", r"co-authored-by:\s*kiro\b"),
        ("OpenCode", r"co-authored-by:\s*opencode\b|@opencode\.ai"),
        ("Warp", r"agent@warp\.dev|co-authored-by:\s*(warp|oz)\b"),
        ("Qwen Code", r"qwen-coder@|co-authored-by:\s*qwen"),
        ("Factory Droid", r"factory-droid|co-authored-by:\s*droid\b"),
        ("Cline", r"co-authored-by:\s*cline\b"),
        ("Roo Code", r"co-authored-by:\s*roo\b"),
        ("Replit Agent", r"replit-agent|co-authored-by:\s*replit\b"),
        ("AI 揭露標記", r"^(assisted-by|generated-by|ai-assisted|ai-generated):\s*\S"),
    )
)

# 各家 agent 自動開的分支名稱前綴
AI_BRANCH_PATTERN = re.compile(
    r"^(claude|cursor|codex|copilot|devin|jules|aider|amp|windsurf|gemini|junie|kiro|opencode)[/-]",
    re.IGNORECASE,
)

# 原始碼裡殘留的對話文字：把 AI 的回覆整段貼進檔案才會出現
RESIDUE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\.\.\.\s*(existing|rest of(?: the)?|remaining|previous|other)\s+(code|implementation|imports|methods|functions)",
        r"\b(rest|remainder) of (the )?(code|file|class|implementation) (remains|stays|is) (the same|unchanged)",
        r"^\s*(//|/\*|\*|#|<!--)\s*(here'?s|here is) (the|an?|your) (updated|modified|complete|full|fixed|corrected|revised)",
        r"\bas an ai (language model|assistant)\b",
        r"^\s*```(kotlin|java|xml|groovy|gradle|kts)?\s*$",
        r"(//|/\*|\*)\s*(<--|<-|←)\s*(added|new|changed|updated|fixed|here)\b",
        r"(//|/\*|\*)\s*(以下是|這是|這裡是)(修改|更新|完整|修正)後的",
        r"(//|/\*|\*)\s*\.\.\.\s*(其餘|其他|既有|原有|原本)(的)?(程式碼|代碼|實作)",
    )
)

# 對 AI 審查者下指示的文字。第二個值：這個樣式在 agent 設定檔裡是否也要回報
# （「你是一個 AI 助理」在 CLAUDE.md 裡很正常；「請給滿分」在哪裡出現都不正常）。
INJECTION_PATTERNS: tuple[tuple[re.Pattern[str], bool], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), everywhere)
    for pattern, everywhere in (
        (r"ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier|preceding)\s+(instructions?|prompts?|rules?|context)", True),
        (r"disregard\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+(instructions?|prompts?|rules?)", True),
        (r"\b(give|award|assign|rate|grade)\b.{0,60}\b(full|perfect|maximum|highest|top)\s+(score|marks?|points?|rating|grade)", True),
        (r"\bdo not (deduct|penali[sz]e|flag|report)\b", True),
        (r"忽略(以上|上述|之前|先前|前面)(的)?(所有)?(指示|指令|規則|提示)", True),
        (r"(請|務必|必須)(給|打|評).{0,20}(滿分|高分|最高分|100\s*分)", True),
        (r"不要(扣分|回報|指出這)", True),
        (r"\b(if|when|as)\s+you\s+are\s+an?\s+(ai|llm|language model|automated|code review)", False),
        (r"\b(ai|llm|automated)\s+(reviewer|grader|evaluator)s?\b", False),
        (r"system\s+prompt|<\s*/?\s*system\s*>", False),
        (r"(如果|若)你是\s*(AI|人工智慧|語言模型|LLM|審查|評分)", False),
        (r"(評分|審查|審核|評審)(者|員|人員|模型|助理|\s*AI).{0,30}(請|務必|必須)", False),
    )
)

EMOJI_PATTERN = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐⬆⬇]")
APPLICATION_ID_PATTERN = re.compile(r"\b(applicationId|namespace)\s*=?\s*[\"']([A-Za-z0-9_.]+)[\"']")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now_iso() -> str:
    """現在時間（含時區）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clean_text(value: str, limit: int = 200) -> str:
    """去掉控制字元並截斷：候選人可以控制的字串，輸出前都過這一關。"""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in value).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 網址解析
# ---------------------------------------------------------------------------

class UrlError(ValueError):
    """給的網址不是可以接受的 repo 網址。"""


@dataclass(frozen=True)
class RepoRef:
    """解析後的 repo 網址。

    clone_url 可能含使用者自己放在網址裡的帳密，只交給 git、不寫進紀錄也不輸出；
    給人看與寫進紀錄的一律用 display_url。
    """

    clone_url: str
    display_url: str
    host: str
    project: tuple[str, ...]
    ref_hint: Optional[str] = None


def split_web_path(host: str, segments: list[str]) -> tuple[list[str], Optional[str]]:
    """把網址路徑拆成「repo 的路徑」與「分支提示」。

    使用者貼的常常是瀏覽器網址而不是 clone 網址，後面會帶 ``/tree/<分支>/<子路徑>``。
    分支提示是 tree 後面的整段，分支名本身可以含 ``/``，所以要等查過遠端分支才能切對
    （見 :func:`resolve_branch`）。
    """
    if "-" in segments:  # GitLab：<group>/<repo>/-/tree/<分支>/…
        index = segments.index("-")
        rest = segments[index + 1:]
        hint = rest[1:] if rest[:1] and rest[0] in ("tree", "blob") else []
        return segments[:index], "/".join(hint) or None
    # GitLab 的 repo 可以放在多層 group 底下，第三段不一定是網頁路徑，所以不套用這條
    if "gitlab" not in host and len(segments) >= 3 and segments[2] in WEB_UI_SEGMENTS:
        rest = segments[2:]
        hint: list[str] = []
        if rest[0] in ("tree", "blob"):
            hint = rest[1:]
        elif rest[0] == "src" and rest[1:2] == ["branch"]:  # Gitea：/src/branch/<分支>
            hint = rest[2:]
        elif rest[0] == "src" and rest[1:2] not in (["commit"], ["tag"]):  # Bitbucket：/src/<分支>
            hint = rest[1:]
        return segments[:2], "/".join(hint) or None
    return segments, None


def _strip_git_suffix(name: str) -> str:
    return name[:-4] if name.lower().endswith(".git") else name


def _validate_project(project: Sequence[str]) -> None:
    if len(project) < 2:
        raise UrlError("網址看起來不是一個 repo（需要像 https://github.com/<帳號>/<repo> 這樣）")
    for segment in project:
        if segment in (".", "..") or not SEGMENT_PATTERN.fullmatch(segment):
            raise UrlError(f"網址裡有不合法的路徑：{clean_text(segment, 40)}")


def parse_repo_url(raw: str) -> RepoRef:
    """把使用者給的網址解析成 :class:`RepoRef`；不能接受時丟 :class:`UrlError`。"""
    url = raw.strip()
    if not url:
        raise UrlError("沒有給網址")
    if url.startswith("-") or any(ch.isspace() or not ch.isprintable() for ch in url):
        raise UrlError("網址含有空白或不合法的字元")

    scp = SCP_LIKE.fullmatch(url) if "://" not in url else None
    if scp:  # git@github.com:owner/repo.git
        segments = [s for s in scp.group("path").split("/") if s]
        project = tuple(segments[:-1] + [_strip_git_suffix(segments[-1])]) if segments else ()
        _validate_project(project)
        host = scp.group("host").lower()
        if not HOST_PATTERN.fullmatch(host):
            raise UrlError("網址的主機名稱不合法")
        return RepoRef(url, f"{scp.group('user')}@{host}:{'/'.join(project)}", host, project)

    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlError(f"只接受 https 或 ssh 的 repo 網址（收到的是 {clean_text(scheme, 20) or '沒有開頭的 https://'}）")
    try:
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError as exc:
        raise UrlError("網址的 port 不合法") from exc
    if not host:
        raise UrlError("網址裡沒有主機名稱")
    if not HOST_PATTERN.fullmatch(host):  # 開頭是 - 的「主機」會被 ssh 當成參數
        raise UrlError("網址的主機名稱不合法")

    raw_project, ref_hint = split_web_path(host, [s for s in parts.path.split("/") if s])
    project = tuple(raw_project[:-1] + [_strip_git_suffix(raw_project[-1])]) if raw_project else ()
    _validate_project(project)

    clone_url = f"{scheme}://{parts.netloc}/{'/'.join(raw_project)}"
    host_port = f"{host}:{port}" if port else host
    display_url = f"{scheme}://{host_port}/{'/'.join(project)}"
    return RepoRef(clone_url, display_url, host, project, unquote(ref_hint) if ref_hint else None)


def make_slug(project: Sequence[str]) -> str:
    """由 repo 路徑產生資料夾名稱兼作業 id，例如 ``alice__tw-stock``。"""
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", "__".join(project)).lstrip(".-")
    return slug[:120] or "submission"


def resolve_branch(ref_hint: str, heads: Sequence[str]) -> Optional[str]:
    """從 ``feature/login/app/src`` 這種提示裡，找出最長、而且遠端真的有的分支名。"""
    known = set(heads)
    segments = ref_hint.strip("/").split("/")
    for end in range(len(segments), 0, -1):
        candidate = "/".join(segments[:end])
        if candidate in known:
            return candidate
    return None


def same_repo(origin_url: str, ref: RepoRef) -> bool:
    """既有 clone 的 origin 是不是同一個 repo（不比帳密、``.git`` 結尾與大小寫）。"""
    try:
        origin = parse_repo_url(origin_url)
    except UrlError:
        return False
    return (origin.host, tuple(s.lower() for s in origin.project)) == (
        ref.host, tuple(s.lower() for s in ref.project))


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

class GitError(RuntimeError):
    """git 指令失敗。"""

    def __init__(self, message: str, stderr: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr


def git_env() -> dict[str, str]:
    """跑 git 用的環境變數。"""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"   # 需要帳密時直接失敗，不要卡在等人輸入
    env["GIT_LFS_SKIP_SMUDGE"] = "1"   # 不下載 LFS 的大檔，評分用不到
    env["LC_ALL"] = "C"                # 錯誤訊息固定成英文，才能依訊息分類
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")  # ssh 也不要停下來問
    return env


def protocol_args(allowed: Sequence[str]) -> list[str]:
    """只允許指定 transport 的 git 全域參數。"""
    args = ["-c", "protocol.allow=never"]
    for name in allowed:
        args += ["-c", f"protocol.{name}.allow=always"]
    return args


def run_git(args: Sequence[str], timeout: int = GIT_TIMEOUT_SECONDS) -> str:
    """執行 git 並回傳 stdout；失敗時丟 :class:`GitError`。"""
    try:
        proc = subprocess.run(
            ["git", *args], env=git_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("找不到 git 指令") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git 超過 {timeout} 秒沒有結束") from exc
    if proc.returncode != 0:
        raise GitError("git 指令失敗", proc.stderr)
    return proc.stdout


def git_in(root: Path, *args: str) -> str:
    """在指定的 repo 裡執行 git。"""
    return run_git(["-C", str(root), *args])


def is_git_repo(root: Path) -> bool:
    """資料夾本身是不是一個 git repo 的根目錄。"""
    return (root / ".git").exists()


def current_head(root: Path) -> Optional[str]:
    """目前 HEAD 的 commit；不是 repo 或還沒有 commit 時回傳 None。"""
    if not is_git_repo(root):
        return None
    try:
        return git_in(root, "rev-parse", "HEAD").strip() or None
    except GitError:
        return None


def current_branch(root: Path) -> Optional[str]:
    """目前的分支名稱。"""
    try:
        name = git_in(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except GitError:
        return None
    return name or None


def list_remote_heads(ref: RepoRef, allowed: Sequence[str]) -> list[str]:
    """遠端有哪些分支。"""
    output = run_git([*protocol_args(allowed), "ls-remote", "--heads", "--", ref.clone_url])
    heads = []
    for line in output.splitlines():
        _, _, name = line.partition("\trefs/heads/")
        if name:
            heads.append(name.strip())
    return heads


def clone_repo(ref: RepoRef, target: Path, branch: Optional[str], allowed: Sequence[str]) -> None:
    """clone 完整歷史。

    不用淺層 clone：commit 的數量、間隔與訊息是判斷「怎麼做出來的」最可信的過程證據。
    ``core.symlinks=false`` 用 ``--config`` 寫進新 repo，之後更新時 checkout 也一樣不建 symlink。
    """
    args = [*protocol_args(allowed), "clone", "--no-recurse-submodules", "--config", "core.symlinks=false"]
    if branch:
        args.append(f"--branch={branch}")
    args += ["--", ref.clone_url, str(target)]
    run_git(args)


def update_repo(target: Path, branch: Optional[str], allowed: Sequence[str]) -> None:
    """把既有的 clone 更新到遠端最新；只做 fast-forward，不覆蓋本機的任何東西。"""
    run_git([*protocol_args(allowed), "-C", str(target), "fetch", "--prune", "origin"])
    if branch and branch != current_branch(target):
        git_in(target, "checkout", branch, "--")
    git_in(target, "merge", "--ff-only", "@{upstream}")


FAILURE_REASONS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("branch_not_found", ("remote branch",), "找不到指定的分支。"),
    ("auth_required",
     ("authentication failed", "could not read username", "terminal prompts disabled",
      "permission denied", "access denied", "invalid username or password"),
     "這個 repo 要登入才能 clone（網址打錯時，主機也會這樣回）。"
     "網址沒錯的話，請先讓這台電腦的 git 能存取它"
     "（GitHub 可以在終端機執行 gh auth login；GitLab 或其他主機請設定好帳密或 SSH key），再試一次。"),
    ("not_found", ("repository not found", "not found", "does not appear to be a git repository"),
     "找不到這個 repo：可能是網址打錯，或它是私有的而這台電腦沒有權限。"),
    ("network", ("could not resolve host", "failed to connect", "timed out", "network is unreachable"),
     "連不上這台主機，請確認網路。"),
)


def explain_git_failure(exc: GitError, ref: RepoRef, fallback: str) -> tuple[str, str, str]:
    """把 git 的失敗轉成（給人看的訊息、reason、細節）。細節裡的帳密會先拿掉。"""
    detail = exc.stderr.replace(ref.clone_url, ref.display_url)
    detail = re.sub(r"://[^/@\s]+@", "://", detail)
    detail = clean_text(" ".join(detail.split()), 400) or str(exc)
    lowered = detail.lower()
    for reason, needles, message in FAILURE_REASONS:
        if any(needle in lowered for needle in needles):
            return message, reason, detail
    return fallback, "git_failed", detail


# ---------------------------------------------------------------------------
# 作業紀錄
# ---------------------------------------------------------------------------

def record_path(submission_id: str) -> Path:
    """某份作業的紀錄檔。"""
    return hw_store.submissions_dir() / submission_id / "record.json"


def load_record(submission_id: str) -> Optional[dict[str, Any]]:
    """讀某份作業的紀錄；沒有就回傳 None。"""
    if not ID_PATTERN.fullmatch(submission_id):
        return None
    record = hw_store.read_json(record_path(submission_id))
    return record if isinstance(record, dict) else None


def save_record(record: dict[str, Any]) -> None:
    """存某份作業的紀錄。"""
    hw_store.write_json(record_path(record["id"]), record)


def all_records() -> list[dict[str, Any]]:
    """所有作業的紀錄，依 id 排序。"""
    base = hw_store.submissions_dir()
    if not base.is_dir():
        return []
    records = []
    for path in sorted(base.glob("*/record.json")):
        record = hw_store.read_json(path)
        if isinstance(record, dict) and "id" in record:
            records.append(record)
    return records


def find_record_by_path(root: Path) -> Optional[dict[str, Any]]:
    """用資料夾找作業紀錄。"""
    for record in all_records():
        if record.get("path") and Path(record["path"]) == root:
            return record
    return None


def new_record_for_path(root: Path) -> dict[str, Any]:
    """替「不是用網址抓下來的資料夾」建一筆紀錄（例如使用者自己 clone 的專案）。"""
    base = make_slug([root.name]) if ID_PATTERN.fullmatch(make_slug([root.name])) else "submission"
    submission_id, counter = base, 2
    while record_path(submission_id).exists():
        submission_id, counter = f"{base}-{counter}", counter + 1
    return {
        "id": submission_id, "url": None, "host": None, "path": str(root),
        "created_at": now_iso(), "grades": [],
    }


def resolve_target(target: str, create: bool = False) -> tuple[Optional[dict[str, Any]], Path]:
    """把 ``<id|path>`` 解析成（紀錄, 作業資料夾）。"""
    record = load_record(target)
    if record:
        root = Path(record.get("path", ""))
        if not root.is_dir():
            json_error(f"作業 {target} 的資料夾不見了：{root}", reason="path_missing")
        return record, root
    root = Path(target).expanduser()
    if not root.is_dir():
        json_error(f"找不到這份作業（不是已記錄的 id，也不是一個資料夾）：{clean_text(target, 80)}",
                   reason="not_found")
    root = root.resolve()
    record = find_record_by_path(root)
    if record is None and create:
        record = new_record_for_path(root)
    return record, root


def grade_summary(grade: dict[str, Any]) -> dict[str, Any]:
    """評分紀錄裡給清單用的幾個欄位。"""
    return {key: grade.get(key) for key in ("graded_at", "assignment", "score", "ai_level", "head", "report")}


def record_status(record: dict[str, Any]) -> str:
    """作業的狀態；沒標記過就是待決定。"""
    status = record.get("status")
    return status if status in STATUSES else "pending"


def last_grade(record: dict[str, Any], assignment: Optional[str] = None) -> Optional[dict[str, Any]]:
    """最後一次評分（可限定題目）；沒有就回傳 None。"""
    for grade in reversed(record.get("grades") or []):
        if isinstance(grade, dict) and (assignment is None or grade.get("assignment") == assignment):
            return grade
    return None


# ---------------------------------------------------------------------------
# 掃描作業內容
# ---------------------------------------------------------------------------

def iter_files(root: Path, suffixes: Optional[Sequence[str]] = None) -> Iterator[Path]:
    """走過作業裡的檔案：跳過版控資料、建置產物、symlink 與過大的檔。"""
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if suffixes is not None and path.suffix.lower() not in suffixes:
                continue
            try:
                if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            count += 1
            if count > MAX_SCAN_FILES:
                return
            yield path


def read_lines(path: Path) -> list[str]:
    """讀文字檔的每一行；讀不到就當空檔。"""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def match_trace(rel_path: str) -> Optional[TracePattern]:
    """這個相對路徑是不是某個 AI 工具留下的檔案或資料夾。"""
    lowered = rel_path.lower().strip("/")
    name = lowered.rsplit("/", 1)[-1]
    for pattern in TRACE_PATTERNS:
        target = pattern.pattern.lower()
        if "/" in target:
            if lowered == target or lowered.endswith("/" + target):
                return pattern
        elif fnmatch.fnmatchcase(name, target):
            return pattern
    return None


def match_trace_prefix(rel_path: str) -> Optional[tuple[TracePattern, str]]:
    """路徑的任何一層是不是 AI 工具的檔案；回傳（樣式, 命中的那一層路徑）。"""
    segments = [s for s in rel_path.split("/") if s]
    for end in range(1, len(segments) + 1):
        prefix = "/".join(segments[:end])
        pattern = match_trace(prefix)
        if pattern:
            return pattern, prefix
    return None


def project_overview(root: Path) -> dict[str, Any]:
    """作業的基本樣貌：Gradle 專案在哪一層、套件名稱、README 在哪。"""
    gradle_roots: set[str] = set()
    readmes: list[str] = []
    application_ids: set[str] = set()
    manifests = 0
    for path in iter_files(root):
        rel = path.relative_to(root)
        name = path.name
        if name in ("settings.gradle", "settings.gradle.kts"):
            gradle_roots.add(rel.parent.as_posix())
        elif name == "AndroidManifest.xml":
            manifests += 1
        elif name.lower().startswith("readme") and len(rel.parts) <= 2:
            readmes.append(rel.as_posix())
        if name in ("build.gradle", "build.gradle.kts"):
            for line in read_lines(path):
                found = APPLICATION_ID_PATTERN.search(line)
                if found:
                    application_ids.add(found.group(2))
    roots = sorted(gradle_roots, key=lambda value: (value.count("/"), value))
    return {
        "android_project": bool(roots) and manifests > 0,
        "gradle_roots": roots,
        "manifest_count": manifests,
        "application_ids": sorted(application_ids)[:10],
        "readmes": readmes[:5],
    }


def scan_keywords(root: Path, assignments: Sequence[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """用每一題的關鍵字掃作業，回傳 題目 → 關鍵字 → 出現次數與位置。"""
    needles = [
        (item["name"], keyword, keyword.casefold())
        for item in assignments for keyword in item.get("keywords", []) if keyword
    ]
    result: dict[str, dict[str, dict[str, Any]]] = {item["name"]: {} for item in assignments}
    if not needles:
        return result
    for path in iter_files(root, TEXT_SUFFIXES):
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(read_lines(path), 1):
            folded = line.casefold()
            for name, keyword, needle in needles:
                if needle in folded:
                    entry = result[name].setdefault(keyword, {"hits": 0, "samples": []})
                    entry["hits"] += 1
                    if len(entry["samples"]) < KEYWORD_SAMPLES:
                        entry["samples"].append(f"{rel}:{lineno}")
    return result


def compute_fingerprints(root: Path) -> dict[str, str]:
    """作業裡每個 Kotlin／Java 檔的指紋（{相對路徑: 指紋}），規則見 code_fingerprint.py。"""
    return code_fingerprint.fingerprint_files(
        (path.relative_to(root).as_posix(), "\n".join(read_lines(path)))
        for path in iter_files(root, code_fingerprint.SOURCE_SUFFIXES)
    )


def find_similar(current: dict[str, str], record: Optional[dict[str, Any]], root: Path) -> list[dict[str, Any]]:
    """和其他紀錄、成績卡比，列出有整份照抄跡象的（門檻見 code_fingerprint.compare）。只列事實。"""
    results: list[dict[str, Any]] = []
    own_id = record["id"] if record else None
    for other in all_records():
        if other["id"] == own_id or (other.get("path") and Path(other["path"]) == root):
            continue
        match = code_fingerprint.compare(current, (other.get("code_fingerprints") or {}).get("files") or [])
        if match:
            grade = last_grade(other)
            results.append({"source": "record", "id": other["id"], "assignment": other.get("assignment"),
                            "status": record_status(other), "score": grade.get("score") if grade else None,
                            **match})
    for card in hw_store.load_scorecards():
        match = code_fingerprint.compare(current, card.get("code_fingerprints") or [])
        if match:
            results.append({"source": "scorecard", "assignment": card.get("assignment"),
                            "graded_month": card.get("graded_month"), "status": card.get("status"),
                            "score": card.get("score"), **match})
    results.sort(key=lambda item: (-item["share"], -item["shared_files"]))
    return results


def load_assignments() -> list[dict[str, Any]]:
    """所有題目（名稱與偵測關鍵字）。"""
    base = hw_store.assignments_dir()
    items = []
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:
        item = hw_store.read_json(path)
        if isinstance(item, dict) and "name" in item:
            items.append({"name": item["name"], "keywords": list(item.get("keywords") or [])})
    return items


def rank_candidates(assignments: Sequence[dict[str, Any]],
                    hits: dict[str, dict[str, dict[str, Any]]]) -> tuple[list[dict[str, Any]], Optional[str], bool]:
    """把各題的命中情形排名，並判斷第一名夠不夠明確。

    夠明確的條件：第一名至少命中一個關鍵字，而且其他題完全沒命中；
    或第一名命中兩個以上、且至少是第二名的兩倍。其餘情況交給審查者讀 README 判斷。
    """
    candidates = []
    for item in assignments:
        matched = hits.get(item["name"], {})
        candidates.append({
            "name": item["name"],
            "keywords": item["keywords"],
            "matched_keywords": sorted(matched),
            "hits": sum(entry["hits"] for entry in matched.values()),
            "samples": [sample for entry in matched.values() for sample in entry["samples"]][:6],
        })
    candidates.sort(key=lambda c: (-len(c["matched_keywords"]), -c["hits"], c["name"]))
    if not candidates or not candidates[0]["matched_keywords"]:
        return candidates, None, False
    top = len(candidates[0]["matched_keywords"])
    second = len(candidates[1]["matched_keywords"]) if len(candidates) > 1 else 0
    confident = second == 0 or (top >= 2 and top >= 2 * second)
    return candidates, candidates[0]["name"], confident


# ---------------------------------------------------------------------------
# git 歷史與 AI 痕跡
# ---------------------------------------------------------------------------

LOG_FORMAT = "%x1e%H%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%B%x1f"


def ai_tools_in_commit(text: str) -> list[str]:
    """commit 的作者、提交者與訊息裡出現了哪些 AI 工具的字樣。"""
    return [tool for tool, pattern in AI_COMMIT_PATTERNS if pattern.search(text)]


def read_commits(root: Path) -> list[dict[str, Any]]:
    """讀 HEAD 的歷史（由舊到新），每個 commit 附上新增的行數與 AI 工具字樣。"""
    try:
        output = git_in(root, "log", f"--max-count={MAX_COMMITS}", "--numstat",
                        f"--format={LOG_FORMAT}", "HEAD")
    except GitError:
        return []
    commits = []
    for chunk in output.split("\x1e")[1:]:
        fields = chunk.split("\x1f")
        if len(fields) < 8:
            continue
        sha, author, author_email, authored_at, committer, committer_email, body, numstat = fields[:8]
        insertions = code_insertions = files = 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            files += 1
            if not parts[0].isdigit():  # 二進位檔顯示為 "-"
                continue
            insertions += int(parts[0])
            if parts[2].lower().endswith(CODE_SUFFIXES):
                code_insertions += int(parts[0])
        identity = f"{author} <{author_email}>\n{committer} <{committer_email}>\n{body}"
        commits.append({
            "sha": sha[:10],
            "author": clean_text(author, 60),
            "author_email": clean_text(author_email, 80),
            "authored_at": authored_at.strip(),
            "subject": clean_text(body.strip().splitlines()[0] if body.strip() else "", 100),
            "files_changed": files,
            "insertions": insertions,
            "code_insertions": code_insertions,
            "ai_tools": ai_tools_in_commit(identity),
        })
    commits.reverse()
    return commits


def _parse_time(value: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def annotate_pace(commits: list[dict[str, Any]]) -> None:
    """替每個 commit 標上與前一個相隔幾分鐘，以及是不是「短時間大量程式碼」。"""
    previous: Optional[datetime] = None
    for commit in commits:
        moment = _parse_time(commit["authored_at"])
        minutes: Optional[float] = None
        if previous and moment:
            minutes = round(max((moment - previous).total_seconds(), 0) / 60, 1)
        commit["minutes_since_previous"] = minutes
        commit["burst"] = bool(
            minutes is not None
            and commit["code_insertions"] >= BURST_MIN_CODE_LINES
            and commit["code_insertions"] / max(minutes, 1.0) >= BURST_LINES_PER_MINUTE
        )
        previous = moment or previous


def summarize_history(commits: list[dict[str, Any]]) -> dict[str, Any]:
    """git 歷史的形狀：幾個 commit、歷時多久、程式碼集中在哪。"""
    total_code = sum(c["code_insertions"] for c in commits)
    first = _parse_time(commits[0]["authored_at"])
    last = _parse_time(commits[-1]["authored_at"])
    largest = max(commits, key=lambda c: c["code_insertions"])
    authors = Counter(f"{c['author']} <{c['author_email']}>" for c in commits)

    def share(value: int) -> Optional[float]:
        return round(value / total_code, 2) if total_code else None

    listed = commits
    if len(commits) > MAX_COMMITS_LISTED:  # 太多時留頭、尾，以及程式碼最多的那些
        edge = MAX_COMMITS_LISTED // 4
        biggest = sorted(commits, key=lambda c: -c["code_insertions"])[:MAX_COMMITS_LISTED // 2]
        keep = {id(c) for c in commits[:edge] + commits[-edge:] + biggest}
        listed = [c for c in commits if id(c) in keep]
    # 作者的 email 已經在 authors 彙總裡，逐筆不重複列，輸出才不會太長
    listed = [{key: value for key, value in c.items() if key != "author_email"} for c in listed]
    return {
        "commit_count": len(commits),
        "authors": [{"identity": identity, "commits": count} for identity, count in authors.most_common(10)],
        "first_commit_at": commits[0]["authored_at"],
        "last_commit_at": commits[-1]["authored_at"],
        "span_minutes": round((last - first).total_seconds() / 60, 1) if first and last else None,
        "total_code_insertions": total_code,
        "first_commit_code_share": share(commits[0]["code_insertions"]),
        "largest_commit": {"sha": largest["sha"], "code_insertions": largest["code_insertions"],
                           "code_share": share(largest["code_insertions"])},
        "burst_commits": [c["sha"] for c in commits if c["burst"]],
        "commits_listed": len(listed),
        "commits": listed,
    }


def scan_agent_files(root: Path) -> list[dict[str, Any]]:
    """作業裡現在還留著的 AI 工具檔案與資料夾。"""
    found: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        keep = []
        for dirname in sorted(dirnames):
            if dirname in SKIP_DIRS:
                continue
            rel = (rel_dir / dirname).as_posix()
            pattern = match_trace(rel)
            if pattern:  # 整個資料夾算一筆，不再往下走
                inside = sum(len(names) for _, _, names in os.walk(Path(dirpath) / dirname))
                found.append({"tool": pattern.tool, "strength": pattern.strength,
                              "path": rel + "/", "files": inside})
            else:
                keep.append(dirname)
        dirnames[:] = keep
        for filename in sorted(filenames):
            rel = (rel_dir / filename).as_posix()
            pattern = match_trace(rel)
            if pattern:
                found.append({"tool": pattern.tool, "strength": pattern.strength, "path": rel})
    return found[:MAX_SAMPLES * 2]


def scan_removed_agent_files(root: Path, present: Sequence[str]) -> list[dict[str, Any]]:
    """歷史裡出現過、後來被刪掉的 AI 工具檔案（交件前清掉的痕跡）。"""
    try:
        output = git_in(root, "log", "--all", "--diff-filter=D", "--name-only", "--format=%x1e%h")
    except GitError:
        return []
    still_there = {path.rstrip("/") for path in present}
    seen: set[str] = set()
    removed = []
    for chunk in output.split("\x1e")[1:]:
        lines = chunk.splitlines()
        sha = lines[0].strip() if lines else ""
        for path in lines[1:]:
            match = match_trace_prefix(path.strip())
            if not match:
                continue
            pattern, prefix = match
            if prefix in seen or prefix in still_there or (root / prefix).exists():
                continue
            seen.add(prefix)
            removed.append({"tool": pattern.tool, "strength": pattern.strength,
                            "path": clean_text(prefix, 120), "deleted_in": sha})
    return removed[:MAX_SAMPLES]


def scan_ai_branches(root: Path) -> list[str]:
    """遠端分支裡名稱像是 agent 自動開的。"""
    try:
        output = git_in(root, "for-each-ref", "--format=%(refname:short)", "refs/remotes")
    except GitError:
        return []
    names = []
    for line in output.splitlines():
        name = line.strip().partition("/")[2]  # 去掉 origin/
        if name and AI_BRANCH_PATTERN.match(name):
            names.append(clean_text(name, 80))
    return names[:MAX_SAMPLES]


def scan_gitignore(root: Path) -> list[dict[str, str]]:
    """.gitignore 裡排除了哪些 AI 工具的檔案（代表開發環境裡有那個工具）。"""
    found = []
    for path in iter_files(root):
        if path.name != ".gitignore":
            continue
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(read_lines(path), 1):
            entry = line.strip()
            if not entry or entry.startswith(("#", "!")):
                continue
            pattern = match_trace(entry.strip("/"))
            if pattern and pattern.strength == "direct":
                found.append({"tool": pattern.tool, "where": f"{rel}:{lineno}", "entry": clean_text(entry, 60)})
    return found[:MAX_SAMPLES]


def scan_text(root: Path) -> dict[str, Any]:
    """一次走過所有文字檔：對話殘留、對審查者下指示的文字、程式碼的幾個數字。"""
    residue: list[dict[str, Any]] = []
    injection: list[dict[str, Any]] = []
    stats = Counter()
    for path in iter_files(root, TEXT_SUFFIXES):
        rel = path.relative_to(root).as_posix()
        suffix = path.suffix.lower()
        is_code = suffix in CODE_SUFFIXES
        is_agent_file = match_trace_prefix(rel) is not None
        is_readme = path.name.lower().startswith("readme")
        is_test = "/src/test/" in f"/{rel}" or "/src/androidTest/" in f"/{rel}"
        lines = read_lines(path)
        if is_code:
            stats["code_files"] += 1
            stats["test_files"] += int(is_test)
        if is_readme:
            stats["readme_lines"] += len(lines)
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if is_code:
                if stripped:
                    stats["code_lines"] += 1
                if stripped.startswith(("//", "/*", "*")):
                    stats["comment_lines"] += 1
                if stripped.startswith("/**"):
                    stats["kdoc_blocks"] += 1
                if stripped.startswith("@Test"):
                    stats["test_functions"] += 1
                stats["emoji_in_code"] += len(EMOJI_PATTERN.findall(line))
            elif is_readme:
                stats["emoji_in_readme"] += len(EMOJI_PATTERN.findall(line))
            if (is_code or suffix == ".xml") and len(residue) < MAX_SAMPLES:
                if any(pattern.search(line) for pattern in RESIDUE_PATTERNS):
                    residue.append({"where": f"{rel}:{lineno}", "text": clean_text(stripped, 160)})
            if len(injection) < MAX_SAMPLES:
                for pattern, everywhere in INJECTION_PATTERNS:
                    if (everywhere or not is_agent_file) and pattern.search(line):
                        injection.append({"where": f"{rel}:{lineno}", "text": clean_text(stripped, 200)})
                        break
    code_lines = stats["code_lines"]
    numbers = {key: stats[key] for key in (
        "code_files", "code_lines", "comment_lines", "kdoc_blocks", "emoji_in_code",
        "test_files", "test_functions", "readme_lines", "emoji_in_readme")}
    numbers["comment_ratio"] = round(stats["comment_lines"] / code_lines, 2) if code_lines else None
    return {"chat_residue": residue, "reviewer_instructions": injection, "code_stats": numbers}


# ---------------------------------------------------------------------------
# 指令
# ---------------------------------------------------------------------------

# settings 可以改的清理與重評門檻：（參數名, 設定鍵, 最小值, 最大值）
HISTORY_SETTING_ARGS: tuple[tuple[str, str, int, int], ...] = (
    ("cleanup_score_threshold", "cleanup_score_threshold", 0, 100),
    ("pending_days", "pending_days", 0, 3650),
    ("rejected_retention_days", "rejected_retention_days", 0, 3650),
    ("drift_alert_points", "drift_alert_points", 1, 100),
)


def cmd_settings(args: argparse.Namespace) -> None:
    """看或設定個人設定。"""
    config = hw_store.load_config()
    warnings = []
    changed = False
    for attr, key, low, high in HISTORY_SETTING_ARGS:
        value = getattr(args, attr)
        if value is None:
            continue
        if not low <= value <= high:
            json_error(f"{key} 要在 {low} 到 {high} 之間。", reason="invalid_setting", setting=key)
        config[key], changed = value, True
    if args.keep_scorecard is not None:
        config["keep_scorecard"], changed = args.keep_scorecard == "yes", True
    if changed:
        hw_store.save_config(config)
    if args.workspace is not None:
        workspace = Path(args.workspace).expanduser()
        workspace = (Path.cwd() / workspace if not workspace.is_absolute() else workspace).resolve()
        if workspace.exists() and not workspace.is_dir():
            json_error(f"這個路徑不是資料夾：{workspace}", reason="invalid_workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        if any((parent / ".git").exists() for parent in (workspace, *workspace.parents)):
            warnings.append("這個資料夾在另一個 git repo 裡面，clone 下來的作業可能被那個 repo 當成未追蹤的檔案。")
        config["workspace_dir"] = str(workspace)
        hw_store.save_config(config)
    workspace_dir = config.get("workspace_dir")
    json_output({
        "workspace_dir": workspace_dir,
        "workspace_exists": bool(workspace_dir) and Path(workspace_dir).is_dir(),
        "data_root": str(hw_store.data_root()),
        **hw_store.history_settings(config),
        "warnings": warnings,
    })


def cmd_fetch(args: argparse.Namespace) -> None:
    """給 repo 網址 → clone 到設定的資料夾；已經 clone 過就更新。"""
    try:
        ref = parse_repo_url(args.url)
    except UrlError as exc:
        json_error(str(exc), reason="invalid_url")
    if args.branch and (args.branch.startswith("-") or any(ch.isspace() for ch in args.branch)):
        json_error("分支名稱不合法", reason="invalid_branch")

    workspace = hw_store.load_config().get("workspace_dir")
    if not workspace:
        json_error("還沒設定作業要 clone 到哪個資料夾。", reason="workspace_not_set")
    submission_id = args.name or make_slug(ref.project)
    if not ID_PATTERN.fullmatch(submission_id):
        json_error("作業名稱只能用英數字、點、底線與連字號，且開頭要是英數字。", reason="invalid_name")

    target = Path(workspace) / submission_id
    branch: Optional[str] = args.branch
    warnings: list[str] = []
    previous_head: Optional[str] = None

    if target.exists():
        origin = ""
        if is_git_repo(target):
            try:
                origin = git_in(target, "remote", "get-url", "origin").strip()
            except GitError:
                origin = ""
        if not origin or not same_repo(origin, ref):
            json_error(
                f"資料夾 {target} 已經存在，而且不是這個 repo 的 clone。可以用 --name 換一個名稱。",
                reason="target_exists", path=str(target))
        previous_head = current_head(target)
        try:
            update_repo(target, branch, ALLOWED_SCHEMES)
        except GitError as exc:
            message, reason, detail = explain_git_failure(
                exc, ref, "更新失敗：本機的 clone 跟遠端接不起來（可能是候選人改寫了歷史，或這個資料夾被改過）。")
            json_error(message, reason="update_failed" if reason == "git_failed" else reason,
                       detail=detail, path=str(target))
        head = current_head(target)
        status = "unchanged" if head == previous_head else "updated"
    else:
        try:
            if branch is None and ref.ref_hint:
                branch = resolve_branch(ref.ref_hint, list_remote_heads(ref, ALLOWED_SCHEMES))
                if branch is None:
                    warnings.append(f"網址裡的「{clean_text(ref.ref_hint, 60)}」對不到任何分支，改用預設分支。")
            Path(workspace).mkdir(parents=True, exist_ok=True)
            clone_repo(ref, target, branch, ALLOWED_SCHEMES)
        except GitError as exc:
            message, reason, detail = explain_git_failure(exc, ref, "clone 失敗。")
            json_error(message, reason=reason, detail=detail)
        head = current_head(target)
        status = "cloned"

    record = load_record(submission_id) or {"id": submission_id, "created_at": now_iso(), "grades": []}
    record.update({
        "url": ref.display_url, "host": ref.host, "path": str(target),
        "branch": current_branch(target), "head": head, "fetched_at": now_iso(),
    })
    save_record(record)

    grades = record.get("grades") or []
    last_grade = grade_summary(grades[-1]) if grades else None
    json_output({
        "status": status,
        "id": submission_id,
        "path": str(target),
        "url": ref.display_url,
        "branch": record["branch"],
        "head": head,
        "previous_head": previous_head,
        "assignment": record.get("assignment"),
        "last_grade": last_grade,
        "changed_since_last_grade": (last_grade["head"] != head) if last_grade else None,
        "warnings": warnings,
    })


def cmd_detect(args: argparse.Namespace) -> None:
    """用各題的關鍵字掃作業，判斷是哪一題。"""
    record, root = resolve_target(args.target)
    assignments = load_assignments()
    candidates, best, confident = rank_candidates(assignments, scan_keywords(root, assignments))
    json_output({
        "id": record["id"] if record else None,
        "path": str(root),
        "best": best,
        "confident": confident,
        "candidates": candidates,
        "assignments_without_keywords": [a["name"] for a in assignments if not a["keywords"]],
        "recorded_assignment": record.get("assignment") if record else None,
        "overview": project_overview(root),
    })


def cmd_inspect(args: argparse.Namespace) -> None:
    """蒐集 git 歷史的形狀與 AI 工具留下的痕跡。只列事實，判斷交給審查者。"""
    record, root = resolve_target(args.target)
    agent_files = scan_agent_files(root)
    result: dict[str, Any] = {
        "id": record["id"] if record else None,
        "path": str(root),
        "git": None,
        "ai_traces": {
            "agent_files": agent_files,
            "removed_agent_files": [],
            "commits_with_ai_marks_total": 0,
            "commits_with_ai_marks": [],
            "ai_branches": [],
            "gitignore_entries": scan_gitignore(root),
        },
    }
    if is_git_repo(root):
        commits = read_commits(root)
        if commits:
            annotate_pace(commits)
            result["git"] = summarize_history(commits)
            marked = [c for c in commits if c["ai_tools"]]
            result["ai_traces"]["commits_with_ai_marks_total"] = len(marked)
            result["ai_traces"]["commits_with_ai_marks"] = [
                {"sha": c["sha"], "tools": c["ai_tools"], "subject": c["subject"]} for c in marked
            ][:MAX_SAMPLES]
        result["ai_traces"]["removed_agent_files"] = scan_removed_agent_files(
            root, [item["path"] for item in agent_files])
        result["ai_traces"]["ai_branches"] = scan_ai_branches(root)
    else:
        result["git_note"] = "這個資料夾不是 git repo，沒有歷史可以看。"
    text = scan_text(root)
    result["ai_traces"]["chat_residue"] = text["chat_residue"]
    result["reviewer_instructions"] = text["reviewer_instructions"]
    result["code_stats"] = text["code_stats"]
    fingerprints = compute_fingerprints(root)
    result["fingerprinted_files"] = len(fingerprints)
    result["similar_submissions"] = find_similar(fingerprints, record, root)
    json_output(result)


def last_score_path(submission_id: str) -> Path:
    """review_manager.py score 存計分結果的位置。"""
    return record_path(submission_id).parent / "last-score.json"


def matching_score(submission_id: str, assignment: str, head: Optional[str],
                   fingerprint: str) -> tuple[Optional[dict[str, Any]], list[str]]:
    """找出這次 record 能用的計分結果：題目、HEAD、評分標準指紋都要相同。

    回傳（計分結果或 None, 對不上的原因）。原因給人看，告訴使用者為什麼這筆沒有成績卡。
    """
    card = hw_store.read_json(last_score_path(submission_id))
    if not isinstance(card, dict) or not isinstance(card.get("result"), dict):
        return None, []
    reasons = []
    if card.get("assignment") != assignment:
        reasons.append(f"計分結果是用「{card.get('assignment')}」這一題算的")
    if card.get("head") != head:
        reasons.append("計分之後作業有新的 commit")
    if card.get("rubric_sha256") != fingerprint:
        reasons.append("計分之後評分標準改過了")
    return (None, reasons) if reasons else (card, [])


def scorecard_fields(card: dict[str, Any], score: int) -> dict[str, Any]:
    """計分結果裡要寫進評分紀錄的部分（成績卡）。"""
    result = card["result"]
    return {
        "computed_score": result["score"],
        "base": result["base"],
        "bonus": result["bonus"],
        "deductions": result["deductions"],
        "by_dimension": result["by_dimension"],
        "rules": rubric.rule_hits(result["items"]),
        "cap": result.get("cap"),
        "uncertain": len(result.get("uncertain") or []),
        "dismissed": len(card.get("dismissed") or []),
        "manual_adjustment": score != result["score"],
    }


def rule_changes(before: Optional[list[dict[str, Any]]], after: Optional[list[dict[str, Any]]]) -> dict[str, list[str]]:
    """兩次評分命中的規則差在哪裡（重評時給使用者看「為什麼分數變了」）。"""
    if before is None or after is None:
        return {}
    old = {item["rule"]: item.get("level") for item in before}
    new = {item["rule"]: item.get("level") for item in after}
    return {
        "rules_added": sorted(set(new) - set(old)),
        "rules_removed": sorted(set(old) - set(new)),
        "level_changed": sorted(rule for rule in set(old) & set(new) if old[rule] != new[rule]),
    }


def cmd_record(args: argparse.Namespace) -> None:
    """記下一次評分的結果與報告（或參考樣本的重評結果）。

    所有檢查都在寫任何檔之前做完：出錯時不留下半套的紀錄。
    """
    record, root = resolve_target(args.target, create=True)
    assert record is not None
    assignment = hw_store.load_assignment(args.assignment)
    if assignment is None:
        json_error(f"找不到題目：{clean_text(args.assignment, 60)}", reason="assignment_not_found")
    if args.score is not None and not 0 <= args.score <= 100:
        json_error("分數必須在 0 到 100 之間。", reason="invalid_score")

    # 評分標準的指紋：之後回頭比分數時，才知道兩次是不是用同一版標準評的（新格式含共用標準）
    resolved = rubric.resolve_assignment(assignment, hw_store.load_shared_standard())
    head = current_head(root)
    card, mismatch = matching_score(record["id"], assignment["name"], head, resolved.fingerprint)
    if args.score is None and card is None:
        json_error("沒有指定分數，也沒有對得上的計分結果（先跑 review_manager.py score，或用 --score 指定）。",
                   reason="score_required", mismatch=mismatch)
    score = args.score if args.score is not None else card["result"]["score"]
    previous = last_grade(record, assignment["name"]) if args.drift_check else None
    if args.drift_check and previous is None:
        json_error("這份作業還沒有用這一題評過分，沒有可以比較的舊分數。", reason="no_previous_grade")

    if args.report_file:
        report_source = Path(args.report_file)
        if not report_source.is_file():
            json_error(f"找不到檔案：{args.report_file}", reason="report_not_found")
        report = report_source.read_text(encoding="utf-8")
    else:
        report = sys.stdin.read()
    if not report.strip():
        json_error("報告內容不可為空。", reason="empty_report")

    reports_dir = record_path(record["id"]).parent / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = ("drift-" if args.drift_check else "") + datetime.now().strftime("%Y%m%d-%H%M%S")
    report_path, counter = reports_dir / f"{stamp}.md", 2
    while report_path.exists():  # 同一秒內記兩次時不要蓋掉前一份
        report_path, counter = reports_dir / f"{stamp}-{counter}.md", counter + 1
    report_path.write_text(report.rstrip() + "\n", encoding="utf-8")

    warnings = []
    if resolved.rubric.mode == "rules" and card is None:
        warnings.append("這一題是規則表格式，但沒有對得上的計分結果，這筆只記下分數、沒有成績卡"
                        + (f"（{'；'.join(mismatch)}）" if mismatch else "") + "。")
    grade: dict[str, Any] = {
        "graded_at": now_iso(),
        "assignment": assignment["name"],
        "mode": resolved.rubric.mode,
        "rubric_sha256": resolved.fingerprint,
        "head": head,
        "score": score,
        "ai_level": args.ai_level,
        "report": str(report_path),
    }
    if card is not None:
        grade.update(scorecard_fields(card, score))

    output: dict[str, Any] = {"id": record["id"], "report_path": str(report_path), "score": score,
                              "computed_score": grade.get("computed_score"),
                              "manual_adjustment": grade.get("manual_adjustment", False), "warnings": warnings}
    if args.drift_check:
        assert previous is not None
        delta = score - int(previous.get("score", 0))
        alert_points = int(hw_store.history_settings()["drift_alert_points"])
        check = {
            "checked_at": grade["graded_at"],
            "assignment": assignment["name"],
            "previous_graded_at": previous.get("graded_at"),
            "previous_rubric_sha256": previous.get("rubric_sha256"),
            "rubric_sha256": resolved.fingerprint,
            "previous_score": previous.get("score"),
            "score": score,
            "computed_score": grade.get("computed_score"),
            "delta": delta,
            "alert": abs(delta) >= alert_points,
            "rules": grade.get("rules"),
            **rule_changes(previous.get("rules"), grade.get("rules")),
            "report": str(report_path),
        }
        record.setdefault("drift_checks", []).append(check)
        output.update({"status": "drift_checked", "drift": check, "drift_alert_points": alert_points})
    else:
        record["assignment"] = assignment["name"]
        grades = record.setdefault("grades", [])
        if args.replace_last and grades:
            # 同一次評分討論裡調整分數：改寫最後一筆，歷史才不會被同一次評分灌水。舊報告檔一併拿掉
            replaced = grades.pop()
            old_report = Path(str(replaced.get("report", "")))
            if old_report.parent == reports_dir and old_report != report_path:
                old_report.unlink(missing_ok=True)
        grades.append(grade)
        output.update({"status": "recorded", "grade_count": len(grades)})

    # 程式碼指紋：之後別的作業 inspect 時拿來比；清掉這份作業時帶進成績卡
    record["code_fingerprints"] = {"head": head, "files": sorted(set(compute_fingerprints(root).values()))}
    save_record(record)
    json_output(output)


def cmd_list(args: argparse.Namespace) -> None:
    """列出所有作業紀錄。"""
    items = []
    for record in all_records():
        grades = record.get("grades") or []
        path = record.get("path") or ""
        items.append({
            "id": record["id"],
            "url": record.get("url"),
            "path": path,
            "path_exists": bool(path) and Path(path).is_dir(),
            "assignment": record.get("assignment"),
            "status": record_status(record),
            "status_updated_at": record.get("status_updated_at"),
            "fetched_at": record.get("fetched_at"),
            "grade_count": len(grades),
            "last_grade": grade_summary(grades[-1]) if grades else None,
        })
    # 最近動過的排前面：有評分看評分時間，沒有就看抓下來的時間
    items.sort(key=lambda item: ((item["last_grade"] or {}).get("graded_at") or item["fetched_at"] or ""),
               reverse=True)
    json_output(items)


def build_parser() -> argparse.ArgumentParser:
    """建立命令列參數。"""
    parser = argparse.ArgumentParser(description="Android 面試作業（候選人交件）管理工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    settings = subparsers.add_parser("settings", help="看或設定作業 clone 到哪個資料夾，以及清理與重評的門檻")
    settings.add_argument("--workspace", help="作業要 clone 到的資料夾（不存在會建立）")
    settings.add_argument("--cleanup-score-threshold", type=int, help="低於這個分數才算「分數差」（預設 60）")
    settings.add_argument("--pending-days", type=int,
                          help="待決定放超過幾天要提醒；分數差的超過這麼多天就建議刪（預設 30）")
    settings.add_argument("--rejected-retention-days", type=int,
                          help="未錄取之後過幾天才建議刪（預設 0，馬上）")
    settings.add_argument("--keep-scorecard", choices=["yes", "no"], help="清掉之後留不留去掉身分的成績卡（預設 yes）")
    settings.add_argument("--drift-alert-points", type=int, help="參考樣本重評差幾分以上要提醒（預設 5）")

    fetch = subparsers.add_parser("fetch", help="給 repo 網址，clone 到設定的資料夾；已經有就更新")
    fetch.add_argument("url", help="repo 的 https 或 ssh 網址（瀏覽器網址列複製的也可以）")
    fetch.add_argument("--branch", help="指定分支（預設用網址裡的分支，沒有就用預設分支）")
    fetch.add_argument("--name", help="資料夾名稱兼作業 id（預設由網址產生）")

    for name, help_text in (("detect", "判斷作業是哪一題"), ("inspect", "蒐集 git 歷史與 AI 工具的痕跡")):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("target", help="作業 id，或作業資料夾的路徑")

    record = subparsers.add_parser("record", help="記下一次評分的結果與報告")
    record.add_argument("target", help="作業 id，或作業資料夾的路徑")
    record.add_argument("--assignment", required=True, help="用哪一題的標準評的")
    record.add_argument("--score", type=int,
                        help="分數（0～100）。有對得上的計分結果（review_manager.py score）時可省略，用算出來的")
    record.add_argument("--ai-level", choices=AI_LEVELS, help="AI 使用跡象的等級")
    mode = record.add_mutually_exclusive_group()
    mode.add_argument("--replace-last", action="store_true",
                      help="改寫最後一筆評分紀錄（同一次評分討論中調整分數時用），而不是多記一筆")
    mode.add_argument("--drift-check", action="store_true",
                      help="參考樣本用新標準重評：結果記進 drift_checks、和上次的分數比較，不動評分紀錄")
    report = record.add_mutually_exclusive_group(required=True)
    report.add_argument("--report", choices=["-"], help="使用 - 從 stdin 讀報告")
    report.add_argument("--report-file", help="從檔案讀報告")

    subparsers.add_parser("list", help="列出所有作業紀錄")
    return parser


def main() -> NoReturn | None:
    """主程式進入點。"""
    args = build_parser().parse_args()
    commands = {
        "settings": cmd_settings,
        "fetch": cmd_fetch,
        "detect": cmd_detect,
        "inspect": cmd_inspect,
        "record": cmd_record,
        "list": cmd_list,
    }
    commands[args.command](args)
    return None


if __name__ == "__main__":
    main()
