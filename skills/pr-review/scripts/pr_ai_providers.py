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
# 推理強度（Effort）怎麼送：不提供、Anthropic 的 output_config.effort、最上層的 reasoning_effort、
# OpenRouter 的 reasoning: {effort}、命令列工具自己的旗標（寫在 pr_ai_cli 的工具表）
EFFORT_STYLES = ("", "output_config", "reasoning_effort", "reasoning_object", "cli")
# 能不能查出某個模型支援哪幾級：查不出來（空字串，列文件上的全部級別），或用哪一種查法（pr_ai_http／pr_ai_cli 裡各有一個）
EFFORT_LOOKUPS = ("", "anthropic", "xai", "deepseek", "openrouter", "ollama", "codex")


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
    - ``efforts``：文件列出的 Effort 級別（空的代表這一家先不提供 Effort）；``effort_style``：怎麼送（:data:`EFFORT_STYLES`）；
      ``effort_lookup``：怎麼查出某個模型支援哪幾級（:data:`EFFORT_LOOKUPS`，空字串＝查不出來，選單列 ``efforts`` 全部）
    - ``effort_self_downgrade``：模型不收選的那一級時，工具自己降級（Claude Code）；其他的由 ``pr_ai`` 改用預設再問一次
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
    efforts: Tuple[str, ...] = ()
    effort_style: str = ""
    effort_lookup: str = ""
    effort_self_downgrade: bool = False

    @property
    def needs_base_url(self) -> bool:
        """HTTP 的兩種接法都要網址；命令列工具沒有網址。"""
        return self.transport != "cli"


PROVIDERS: Tuple[Provider, ...] = (
    Provider(
        id="anthropic", name="Anthropic（Claude API）", transport="anthropic",
        default_base_url="https://api.anthropic.com/v1", auth="x-api-key", token="required", models="list",
        token_url="https://platform.claude.com/settings/keys",
        efforts=("low", "medium", "high", "xhigh", "max"), effort_style="output_config", effort_lookup="anthropic",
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
        # 各模型收哪幾級只寫在文件的模型頁，Models API 查不到：選單列文件上的全部級別，不收時改用預設再問一次
        efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"), effort_style="reasoning_effort",
        docs=(
            "https://developers.openai.com/api/reference/resources/chat",
            "https://developers.openai.com/api/reference/resources/models",
            "https://developers.openai.com/api/docs/guides/error-codes",
            "https://developers.openai.com/api/docs/guides/reasoning",
        ),
    ),
    Provider(
        id="gemini", name="Google Gemini", transport="openai",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai", auth="bearer", token="required",
        models="list", token_url="https://aistudio.google.com/apikey", stream_usage=True,
        # 相容網址的對照表列 minimal～xhigh；none 只有 2.5 收，所以不列。查不到各模型收哪幾級
        efforts=("minimal", "low", "medium", "high", "xhigh"), effort_style="reasoning_effort",
        docs=("https://aistudio.google.com/docs/openai", "https://aistudio.google.com/docs/api-errors",
              "https://aistudio.google.com/docs/thinking"),
        note="用的是 Google 官方的 OpenAI 相容網址。",
    ),
    Provider(
        id="azure-openai", name="Azure OpenAI", transport="openai",
        base_url_hint="https://<資源名稱>.openai.azure.com/openai/v1", auth="api-key", token="required",
        models="manual", token_url="https://portal.azure.com/", stream_usage=True,
        # v1 的 REST 參考列到 xhigh（說明文章另外寫了 max，兩份不一致，先照 REST 參考）
        efforts=("none", "minimal", "low", "medium", "high", "xhigh"), effort_style="reasoning_effort",
        docs=(
            "https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle",
            "https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/chat",
            "https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/reasoning",
        ),
        note="網址填你的資源的 v1 網址（不用 api-version）；模型欄位填「部署名稱」。key 在 Azure 入口網站該資源的「Keys and Endpoint」。",
    ),
    Provider(
        id="xai", name="xAI（Grok）", transport="openai",
        default_base_url="https://api.x.ai/v1", auth="bearer", token="required", models="list",
        token_url="https://console.x.ai/", stream_usage=True,
        # 模型清單的 capabilities.reasoning_effort 寫出每個模型收哪幾級
        efforts=("none", "low", "medium", "high", "xhigh"), effort_style="reasoning_effort", effort_lookup="xai",
        docs=(
            "https://docs.grok.com/developers/rest-api-reference/inference/chat-completions",
            "https://docs.grok.com/developers/rest-api-reference/inference/models",
            "https://docs.grok.com/developers/model-capabilities/text/reasoning",
        ),
        note="xAI 建議新程式改用它的 Responses API；這裡用的 Chat Completions 仍在文件上、可以使用。",
    ),
    Provider(
        id="deepseek", name="DeepSeek", transport="openai",
        default_base_url="https://api.deepseek.com", auth="bearer", token="required", models="list",
        token_url="https://platform.deepseek.com/api_keys", stream_usage=True,
        # 正式的值是 none（關掉思考）、low、high、max；模型清單的 effort.supported_levels 寫出每個模型收哪幾級
        efforts=("none", "low", "high", "max"), effort_style="reasoning_effort", effort_lookup="deepseek",
        docs=("https://api-docs.deepseek.com/api/create-chat-completion", "https://api-docs.deepseek.com/quick_start/error_codes",
              "https://api-docs.deepseek.com/api/list-models", "https://api-docs.deepseek.com/guides/thinking_mode"),
    ),
    Provider(
        id="openrouter", name="OpenRouter", transport="openai",
        default_base_url="https://openrouter.ai/api/v1", auth="bearer", token="required", models="list",
        token_url="https://openrouter.ai/settings/keys",
        # 送 reasoning: {effort}；模型清單的 reasoning.supported_efforts 寫出每個模型收哪幾級，不收的級別它會自己換成最接近的
        efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"), effort_style="reasoning_object", effort_lookup="openrouter",
        docs=("https://openrouter.ai/docs/api-reference/streaming", "https://openrouter.ai/docs/api-reference/errors",
              "https://openrouter.ai/docs/guides/best-practices/reasoning-tokens",
              "https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties"),
    ),
    Provider(
        id="ollama", name="Ollama（本機模型）", transport="openai",
        default_base_url="http://localhost:11434/v1", auth="none", token="none", models="list", stream_usage=True,
        # 級別名稱由各模型自己定義：用 /api/show 的 thinking.values 查；查不到時列常見的幾級（不收的名稱它會改用模型的預設）
        efforts=("none", "low", "medium", "high"), effort_style="reasoning_effort", effort_lookup="ollama",
        docs=("https://docs.ollama.com/api/openai-compatibility", "https://docs.ollama.com/capabilities/thinking",
              "https://docs.ollama.com/api-reference/show-model-details"),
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
        auth="cli", token="none", models="list",
        efforts=("none", "minimal", "low", "medium", "high", "xhigh", "max"), effort_style="cli",
        docs=(
            "https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-programmatic-reference",
            "https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference",
        ),
        login_hint="在終端機執行 copilot，照畫面登入 GitHub（或執行 copilot login）。",
        note="用這台電腦上的 copilot 命令列工具與它自己的登入；公司的管理員可能關掉這個工具。",
    ),
    Provider(
        id="claude-code", name="Claude Code（命令列工具）", transport="cli", cli="claude",
        auth="cli", token="none", models="list",
        efforts=("low", "medium", "high", "xhigh", "max"), effort_style="cli", effort_self_downgrade=True,
        docs=("https://code.claude.com/docs/en/cli-reference", "https://code.claude.com/docs/en/headless"),
        login_hint="在終端機執行 claude，用 /login 登入。",
        note="用這台電腦上的 claude 命令列工具與它自己的登入。",
    ),
    Provider(
        id="codex", name="Codex（命令列工具）", transport="cli", cli="codex",
        auth="cli", token="none", models="list",
        efforts=("low", "medium", "high", "xhigh", "max"), effort_style="cli", effort_lookup="codex",
        docs=(
            "https://learn.chatgpt.com/docs/non-interactive-mode",
            "https://learn.chatgpt.com/docs/config-file/config-reference",
        ),
        login_hint="在終端機執行 codex login。",
        note="用這台電腦上的 codex 命令列工具與它自己的登入。會略過 codex 的使用者設定檔。",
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
        if provider.effort_style not in EFFORT_STYLES or provider.effort_lookup not in EFFORT_LOOKUPS:
            problems.append(f"{where}：不認得的 Effort 送法或查法")
        if bool(provider.efforts) != bool(provider.effort_style):
            problems.append(f"{where}：有 Effort 級別就要寫怎麼送，反之亦然")
        if (provider.effort_style == "cli") != (provider.transport == "cli" and bool(provider.efforts)):
            problems.append(f"{where}：命令列工具的 Effort 由工具表的旗標送，送法要是 cli")
        if provider.effort_lookup and not provider.effort_style:
            problems.append(f"{where}：查得到 Effort 級別的列一定要提供 Effort")
    return problems
