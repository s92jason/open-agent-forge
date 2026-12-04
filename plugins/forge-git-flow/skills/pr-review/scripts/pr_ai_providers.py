#!/usr/bin/env python3
"""「問 AI」的供應者表：每一家是一列資料，接法只有三種。

供應者與接法分開：

- ``anthropic``：Anthropic Messages 格式（``POST {base}/messages``）
- ``openai``：OpenAI Chat Completions 相容格式（``POST {base}/chat/completions``）
- ``cli``：在本機執行命令列工具（工具的選項寫在 ``pr_ai_cli.py``，只能寫在程式裡）

**加一家相容格式的服務只要在 :data:`PROVIDERS` 加一列**，不用改任何接法的程式（``test_pr_ai.py`` 用一個玩具供應者證明這件事）。
加一個命令列工具則要在 ``pr_ai_cli.py`` 的 ``CLI_TOOLS`` 寫好它的選項，因為每個工具關掉工具、讀提示的方式都不同；
設定檔與頁面都**不能**指定要執行什麼指令，只能從這張表裡挑。

每一列的網址、驗證方式與格式都對照過那一家的官方文件（``docs`` 欄位），查證日期 2026-11-30。
Mistral 這次沒有放：它的文件對「OpenAI 相容網址是 ``/v1`` 還是 ``/openai/v1``」兩頁說法相反，
需要時可以先用「自訂」填網址。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

TRANSPORTS = ("anthropic", "openai", "cli")
# 身分驗證怎麼帶：x-api-key 標頭、Authorization: Bearer、Azure 的 api-key 標頭、不帶、或命令列工具自己的登入
AUTH_STYLES = ("x-api-key", "bearer", "api-key", "none", "cli")
# token：一定要、可以有可以沒有、不用
TOKEN_RULES = ("required", "optional", "none")
# 模型怎麼來：向服務查清單（查不到時一樣可以自己填），或只能自己填
MODEL_SOURCES = ("list", "manual")


@dataclass(frozen=True)
class Provider:
    """供應者表的一列。

    - ``id``：識別名稱，存設定與鑰匙圈時用，不要改
    - ``name``：顯示名稱
    - ``transport``：接法（:data:`TRANSPORTS`）
    - ``default_base_url``：預設網址，使用者可以改；空字串代表一定要使用者自己填（例如 Azure 的資源網址）
    - ``base_url_hint``：網址欄位的提示
    - ``auth``：身分驗證怎麼帶（:data:`AUTH_STYLES`）
    - ``token``：要不要 token（:data:`TOKEN_RULES`）
    - ``models``：模型怎麼來（:data:`MODEL_SOURCES`）
    - ``token_url``：申請 token 的頁面
    - ``docs``：出處（官方文件的網址）
    - ``note``：設定時要讓使用者知道的事（白話）
    - ``stream_usage``：串流時要不要送 ``stream_options.include_usage``（只在文件寫了支援的那幾家送，其餘送了可能被拒）
    - ``cli``：命令列工具的名稱（``pr_ai_cli.CLI_TOOLS`` 的 key），只有 ``transport == "cli"`` 才有
    """

    id: str
    name: str
    transport: str
    auth: str
    token: str
    models: str
    default_base_url: str = ""
    base_url_hint: str = ""
    token_url: str = ""
    docs: Tuple[str, ...] = ()
    note: str = ""
    stream_usage: bool = False
    cli: str = ""
    login_hint: str = ""

    @property
    def needs_base_url(self) -> bool:
        """HTTP 的兩種接法都要網址；命令列工具沒有網址。"""
        return self.transport != "cli"


PROVIDERS: Tuple[Provider, ...] = (
    Provider(
        id="anthropic", name="Anthropic（Claude API）", transport="anthropic",
        default_base_url="https://api.anthropic.com/v1", auth="x-api-key", token="required", models="list",
        token_url="https://platform.claude.com/settings/keys",
        docs=(
            "https://platform.claude.com/docs/en/build-with-claude/streaming",
            "https://platform.claude.com/docs/en/api/models/list",
            "https://platform.claude.com/docs/en/api/errors",
            "https://platform.claude.com/docs/en/api/versioning",
        ),
    ),
    Provider(
        id="openai", name="OpenAI", transport="openai",
        default_base_url="https://api.openai.com/v1", auth="bearer", token="required", models="list",
        token_url="https://platform.openai.com/api-keys", stream_usage=True,
        docs=(
            "https://developers.openai.com/api/reference/resources/chat",
            "https://developers.openai.com/api/reference/resources/models",
            "https://developers.openai.com/api/docs/guides/error-codes",
        ),
    ),
    Provider(
        id="gemini", name="Google Gemini", transport="openai",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai", auth="bearer", token="required",
        models="list", token_url="https://aistudio.google.com/apikey", stream_usage=True,
        docs=("https://aistudio.google.com/docs/openai", "https://aistudio.google.com/docs/api-errors"),
        note="用的是 Google 官方的 OpenAI 相容網址。",
    ),
    Provider(
        id="azure-openai", name="Azure OpenAI", transport="openai",
        base_url_hint="https://<資源名稱>.openai.azure.com/openai/v1", auth="api-key", token="required",
        models="manual", token_url="https://portal.azure.com/", stream_usage=True,
        docs=(
            "https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle",
            "https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/chat",
        ),
        note="網址填你的資源的 v1 網址（不用 api-version）；模型欄位填「部署名稱」。key 在 Azure 入口網站該資源的「Keys and Endpoint」。",
    ),
    Provider(
        id="xai", name="xAI（Grok）", transport="openai",
        default_base_url="https://api.x.ai/v1", auth="bearer", token="required", models="list",
        token_url="https://console.x.ai/", stream_usage=True,
        docs=("https://docs.x.ai/docs/guides/chat-completions", "https://docs.x.ai/developers/rest-api-reference/inference/models"),
        note="xAI 建議新程式改用它的 Responses API；這裡用的 Chat Completions 仍在文件上、可以使用。",
    ),
    Provider(
        id="deepseek", name="DeepSeek", transport="openai",
        default_base_url="https://api.deepseek.com", auth="bearer", token="required", models="list",
        token_url="https://platform.deepseek.com/api_keys", stream_usage=True,
        docs=("https://api-docs.deepseek.com/api/create-chat-completion", "https://api-docs.deepseek.com/quick_start/error_codes"),
    ),
    Provider(
        id="openrouter", name="OpenRouter", transport="openai",
        default_base_url="https://openrouter.ai/api/v1", auth="bearer", token="required", models="list",
        token_url="https://openrouter.ai/settings/keys",
        docs=("https://openrouter.ai/docs/api-reference/streaming", "https://openrouter.ai/docs/api-reference/errors"),
    ),
    Provider(
        id="ollama", name="Ollama（本機模型）", transport="openai",
        default_base_url="http://localhost:11434/v1", auth="none", token="none", models="list", stream_usage=True,
        docs=("https://docs.ollama.com/api/openai-compatibility",),
        note="不用 token；Ollama 要先在這台電腦上執行，模型要先下載。",
    ),
    Provider(
        id="lmstudio", name="LM Studio（本機模型）", transport="openai",
        default_base_url="http://localhost:1234/v1", auth="bearer", token="optional", models="list",
        docs=("https://lmstudio.ai/docs/developer/openai-compat", "https://lmstudio.ai/docs/developer/core/authentication"),
        note="預設不用 token；在 LM Studio 開了「Require Authentication」才要填。要先在 LM Studio 開啟本機伺服器。",
    ),
    Provider(
        id="custom", name="自訂（OpenAI 相容的網址）", transport="openai",
        base_url_hint="https://llm-gateway.example.com/v1", auth="bearer", token="optional", models="list",
        note="公司內部的閘道或其他相容的服務：填它的 OpenAI 相容網址（後面會自動接 /chat/completions）。",
    ),
    Provider(
        id="copilot", name="GitHub Copilot（命令列工具）", transport="cli", cli="copilot",
        auth="cli", token="none", models="manual",
        docs=(
            "https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-programmatic-reference",
            "https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference",
        ),
        login_hint="在終端機執行 copilot，照畫面登入 GitHub（或執行 copilot login）。",
        note="用這台電腦上的 copilot 命令列工具與它自己的登入；公司的管理員可能關掉這個工具。模型可以不填（用 copilot 的預設）。",
    ),
    Provider(
        id="claude-code", name="Claude Code（命令列工具）", transport="cli", cli="claude",
        auth="cli", token="none", models="manual",
        docs=("https://code.claude.com/docs/en/cli-reference", "https://code.claude.com/docs/en/headless"),
        login_hint="在終端機執行 claude，用 /login 登入。",
        note="用這台電腦上的 claude 命令列工具與它自己的登入。模型可以不填（用 claude 的預設）。",
    ),
    Provider(
        id="codex", name="Codex（命令列工具）", transport="cli", cli="codex",
        auth="cli", token="none", models="manual",
        docs=(
            "https://learn.chatgpt.com/docs/non-interactive-mode",
            "https://learn.chatgpt.com/docs/config-file/config-reference",
        ),
        login_hint="在終端機執行 codex login。",
        note="用這台電腦上的 codex 命令列工具與它自己的登入。會略過 codex 的使用者設定檔，模型可以不填（用 codex 的預設）。",
    ),
)


def all_providers() -> List[Provider]:
    """表上的每一列，照表的順序。每次都重新讀 :data:`PROVIDERS`，所以測試可以暫時加一列。"""
    return list(PROVIDERS)


def get_provider(provider_id: str) -> Optional[Provider]:
    """用識別名稱找一列；不在表上時回傳 None。"""
    return next((provider for provider in PROVIDERS if provider.id == provider_id), None)


def validate_table(providers: Optional[List[Provider]] = None) -> List[str]:
    """檢查表的每一列是否自洽（給測試與加新列的人用），回傳發現的問題。"""
    problems: List[str] = []
    seen: set = set()
    for provider in providers if providers is not None else all_providers():
        where = provider.id or "（沒有 id）"
        if not provider.id or provider.id in seen:
            problems.append(f"{where}：id 是空的或重複")
        seen.add(provider.id)
        if provider.transport not in TRANSPORTS:
            problems.append(f"{where}：不認得的接法 {provider.transport}")
        if provider.auth not in AUTH_STYLES:
            problems.append(f"{where}：不認得的驗證方式 {provider.auth}")
        if provider.token not in TOKEN_RULES:
            problems.append(f"{where}：不認得的 token 規則 {provider.token}")
        if provider.models not in MODEL_SOURCES:
            problems.append(f"{where}：不認得的模型來源 {provider.models}")
        if (provider.transport == "cli") != bool(provider.cli):
            problems.append(f"{where}：只有命令列工具的列才有 cli，而且一定要有")
        if provider.transport == "cli" and (provider.auth != "cli" or provider.token != "none"):
            problems.append(f"{where}：命令列工具用自己的登入，不存 token")
        if provider.transport != "cli" and not (provider.default_base_url or provider.base_url_hint):
            problems.append(f"{where}：沒有預設網址時要給網址的提示")
        if provider.token == "none" and provider.auth != "none" and provider.transport != "cli":
            problems.append(f"{where}：不用 token 的列，驗證方式要是 none")
    return problems
