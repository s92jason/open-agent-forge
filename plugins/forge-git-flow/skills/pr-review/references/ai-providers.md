# 問 AI：連接各家 AI 的那一層

review 頁面上的「問 AI」讓使用者對某一行（或按住 Shift 選的一段）、某個檔案、某一則 AI 意見或整個 PR 發問，可以另外附上別的檔案，回答只有他自己看得到。
這份文件說明**連接各家 AI 的那一層**：有哪些供應者、三種接法各自的規矩、送出去的內容怎麼整理、設定存在哪裡，
以及頁面那一段（`pr_server.py` 的端點與設定面板）要呼叫的函式與資料形狀。

| 檔案 | 做什麼 |
|---|---|
| `scripts/pr_ai.py` | 對外入口，頁面那一段只需要匯入這一個 |
| `scripts/pr_ask.py` | 頁面那一段（不屬於這一層）：`/api/ai/*` 端點、問答串的保存、提問的流程，見第 9 節 |
| `scripts/pr_ai_providers.py` | 供應者表：每一家一列 |
| `scripts/pr_ai_http.py` | 用 token 呼叫的兩種接法：Anthropic 格式、OpenAI 相容格式 |
| `scripts/pr_ai_cli.py` | 命令列工具這一種接法：Copilot、Claude Code、Codex |
| `scripts/pr_ai_context.py` | 整理要附上的內容、系統提示 |
| `scripts/pr_ai_redact.py` | 送出前遮掉看起來像憑證的內容 |
| `scripts/pr_ai_settings.py` | 每一家的設定、token、每個專案選了哪一家 |
| `scripts/pr_ai_types.py` | 共用的型別：對話、事件、錯誤、取消與逾時 |

全部只用 Python 內建的功能，沒有第三方套件。

---

## 1. 供應者表

「供應者」與「接法」分開：接法只有三種（`anthropic`、`openai`、`cli`），供應者是表上的一列。
每一列都對照過那一家的官方文件（2026-11-30 查證），出處也寫在 `pr_ai_providers.py` 的 `docs` 欄位。

| id | 顯示名稱 | 接法 | 預設網址 | 驗證 | token | 模型 |
|---|---|---|---|---|---|---|
| `anthropic` | Anthropic（Claude API） | anthropic | `https://api.anthropic.com/v1` | `x-api-key` 標頭 | 必要 | 查清單 |
| `openai` | OpenAI | openai | `https://api.openai.com/v1` | `Authorization: Bearer` | 必要 | 查清單 |
| `gemini` | Google Gemini | openai | `https://generativelanguage.googleapis.com/v1beta/openai` | Bearer | 必要 | 查清單 |
| `azure-openai` | Azure OpenAI | openai | 使用者填 `https://<資源名稱>.openai.azure.com/openai/v1` | `api-key` 標頭 | 必要 | 自己填（部署名稱） |
| `xai` | xAI（Grok） | openai | `https://api.x.ai/v1` | Bearer | 必要 | 查清單 |
| `deepseek` | DeepSeek | openai | `https://api.deepseek.com` | Bearer | 必要 | 查清單 |
| `openrouter` | OpenRouter | openai | `https://openrouter.ai/api/v1` | Bearer | 必要 | 查清單 |
| `ollama` | Ollama（本機模型） | openai | `http://localhost:11434/v1` | 不帶 | 不用 | 查清單 |
| `lmstudio` | LM Studio（本機模型） | openai | `http://localhost:1234/v1` | Bearer | 可有可無 | 查清單 |
| `custom` | 自訂（OpenAI 相容的網址） | openai | 使用者填 | Bearer | 可有可無 | 查清單 |
| `copilot` | GitHub Copilot（命令列工具） | cli | — | 工具自己的登入 | — | 自己填，可不填 |
| `claude-code` | Claude Code（命令列工具） | cli | — | 工具自己的登入 | — | 自己填，可不填 |
| `codex` | Codex（命令列工具） | cli | — | 工具自己的登入 | — | 自己填，可不填 |

「查清單」查不到時一樣可以自己填模型名稱，不算錯誤。

### 每一列的出處與查證重點

| id | 申請 token 的頁面 | 出處 | 查證重點 |
|---|---|---|---|
| `anthropic` | https://platform.claude.com/settings/keys | platform.claude.com/docs/en/build-with-claude/streaming、/api/models/list、/api/errors、/api/versioning | 串流事件、`error` 事件、`ping`；版本 `2026-10-21`（這個版本不收 temperature 等，本來就不送）；模型清單用 `limit`、`after_id`、`has_more`、`last_id` 分頁；402 billing、413、429 的 `enforced_spend_limit_reached`、529 overloaded。文件說 `Authorization: Bearer` 是主要寫法、`x-api-key` 仍支援；這裡照 `claude-api` skill 用 `x-api-key` |
| `openai` | https://platform.openai.com/api-keys | developers.openai.com/api/reference/resources/chat、/resources/models、/api/docs/guides/error-codes | `include_usage` 會在 `[DONE]` 前多送一個 `choices` 是空陣列、帶 `usage` 的 chunk；429 分成限流與額度用完 |
| `gemini` | https://aistudio.google.com/apikey | aistudio.google.com/docs/openai、/docs/api-errors | 官方的相容網址，Bearer 帶 key；相容網址下有 `GET …/models` |
| `azure-openai` | Azure 入口網站 → 資源 →「Keys and Endpoint」 | learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle、/rest/api/microsoft-foundry/azureopenai/chat | v1 網址不用 `api-version`；`api-key` 標頭是文件列出的驗證方式；how-to 範例的 `model` 一律填部署名稱 |
| `xai` | https://console.x.ai/ | docs.x.ai/docs/guides/chat-completions、/developers/rest-api-reference/inference/models | Chat Completions 仍在文件上，但 xAI 建議新程式改用 Responses API（設定面板的說明有寫） |
| `deepseek` | https://platform.deepseek.com/api_keys | api-docs.deepseek.com/api/create-chat-completion、/quick_start/error_codes | 網址沒有 `/v1`；`usage` 放在最後一個內容 chunk；等待時送 `: keep-alive` 註解行；402 是餘額不足 |
| `openrouter` | https://openrouter.ai/settings/keys | openrouter.ai/docs/api-reference/streaming、/errors | 會送 `: OPENROUTER PROCESSING` 註解行；串流中途出錯時 HTTP 仍是 200，錯誤在資料的 `error` 欄位、`finish_reason` 是 `error`；`HTTP-Referer`、`X-Title` 是選用的，不送 |
| `ollama` | 不用 | docs.ollama.com/api/openai-compatibility | 不驗 key（文件說用 SDK 時要填任意值，但伺服器不看）；有 `/v1/models`、支援 `include_usage` |
| `lmstudio` | 在 LM Studio 的 Server Settings → Manage Tokens | lmstudio.ai/docs/developer/openai-compat、/docs/developer/core/authentication | 預設不驗證，開了「Require Authentication」才要 Bearer；文件沒寫 `include_usage`，所以不送 |
| `custom` | — | — | 公司內部閘道等；只能填一個相容格式的網址，不能填任何指令 |
| `copilot` | 執行 `copilot` 照畫面登入 | docs.github.com/en/copilot/reference/copilot-cli-reference/cli-programmatic-reference、/cli-command-reference | 見第 3 節 |
| `claude-code` | 執行 `claude` 用 `/login` 登入 | code.claude.com/docs/en/cli-reference、/headless | 見第 3 節 |
| `codex` | 執行 `codex login` | learn.chatgpt.com/docs/non-interactive-mode、/config-file/config-reference（developers.openai.com/codex 轉過去的） | 見第 3 節 |

`stream_options.include_usage`（串流時順便回報用量）只對文件寫了支援的列送：OpenAI、Gemini、Azure、xAI、DeepSeek、Ollama。
其他列送了可能被拒，所以不送；OpenRouter 不送也會給用量。

### 這次沒放的

| 供應者 | 原因 |
|---|---|
| Mistral | 文件對「OpenAI 相容網址」兩頁說法相反：Chat Completion 頁說是 `https://api.mistral.ai/openai/v1`（public preview，錯誤格式可能改），遷移指南叫 OpenAI client 用 `/v1`；`/v1/models` 的 schema 與範例也不一致（物件或陣列）。照規格「文件講不清楚的不放」。需要時可以先用「自訂」填網址；文件講清楚之後加一列即可 |
| AWS Bedrock、Google Vertex AI | 這次不在範圍內（驗證要用雲端的簽章或服務帳號，不是單純的 token） |

---

## 2. 用 token 呼叫的兩種接法（`pr_ai_http.py`）

### 共同的規矩

- **token 只送到那一列設定的網址的同一個來源**（scheme、主機、port 都相同）。請求的網址一定是「設定的網址＋固定路徑」，
  送出前再比一次來源；轉址到別的來源不跟（沿用 `pr_source.py` 的 `_SameOriginRedirectHandler`），回報 `redirected`。
  同一個來源的轉址（例如 GET 模型清單）照常跟，token 也跟著送。
- **要帶 token 的網址一定要是 https**，這台電腦自己除外：只認 `localhost` 這個名稱與 loopback 的 IP（`127.0.0.0/8`、`::1`）。
  不認 `*.localhost`，因為它連到哪裡取決於系統的名稱解析。網址裡不能放帳號密碼，也不能帶 `?`、`#`。這些在存設定時就檢查（`save_provider`），不合格回 `bad_url`。
- **token 的格式**：只接受可以放進 HTTP 標頭的可見 ASCII 字元（不能有空白、換行、零寬空白、全形字），存的時候就擋下，訊息不回顯 token。
  讀出來的 token 格式不對（例如舊的或被改過的）也會拒絕。組標頭時萬一還是出錯，丟出的 `AiError` 不會把原本帶著 token 的例外串在後面（`__context__` 是空的）。
- 本機的網址不經過 proxy；其他照環境的 proxy 設定（`urllib` 的預設行為），公司網路通常需要。
- **錯誤翻成白話**（`classify_error`）：token 不對或被撤銷、沒有權限、沒有這個模型、額度用完、太頻繁、內容太長、網址不對、
  連不上、伺服器錯誤。伺服器回的文字只當資料放在 `detail`（壓成一行、最多 300 字），送進錯誤之前一律把 token 換成 `***`。
  **任何失敗都只丟出 `AiError`**：網址指到不是 HTTP 的服務（例如 port 填錯指到 SSH）是 `bad_response`；串流或模型清單的欄位型別和文件不一樣時，
  能略過的略過、不能的是 `bad_response`。同一個來源的轉址（POST 的 307／308，`urllib` 不跟）是 `bad_url`，訊息會說要轉去的路徑；
  不同來源的轉址才是 `redirected`，訊息會寫出主機與 port。
  `AiError` 的訊息、原文、`repr`、`to_dict()` 都不會出現 token；`Connection` 的 `repr` 也不含 token。
- **取消**：`CancelToken.cancel()` 可以從別的執行緒呼叫。開始讀回應後會登記「打斷自己」的方法：對底層 socket 做 shutdown，
  讀取端立刻拿到連線結束，丟出 `cancelled`。還在等回應標頭時取消，要等標頭回來或連線逾時才會生效。
- **逾時**：整次提問最多 `timeout_seconds`（預設 300 秒，時間到走取消的路，原因是 `timeout`）；
  另外超過 120 秒沒有收到任何資料也當成卡住（`timeout`）。
- **SSE**：自己解析，`:` 開頭的註解行（keep-alive、`OPENROUTER PROCESSING`）略過；單行超過 4MB 當成格式不對。
- **中途斷線**：已經送出一部分回答時錯誤的 `partial` 是 true（原因 `interrupted`），頁面要保留已經顯示的文字。

### Anthropic Messages 格式

- `POST {網址}/messages`，標頭 `x-api-key`、`anthropic-version: 2026-10-21`；`stream: true`；`max_tokens` 用設定的
  「回答上限」（預設 16000）。不送 `temperature`、`top_p`、`top_k`（這個 API 版本會拒絕），也不送 `thinking`（讓模型用預設）。
- **快取**（照 `claude-api` skill 的 prompt caching 建議：快取是前綴比對，內容要由固定到常變排好）：

  ```text
  system（固定的規則）
  messages[0] user: [PR 層級的附件 ◆] [這個問題的附件 ◆] [第一個問題]
  messages[1] assistant: 第一個回答
  …
  最後一個 user: [這一次的問題 ◆]
  ◆ = cache_control: {"type": "ephemeral"}，最多 3 個（上限 4）
  ```

  第一個斷點讓同一個 PR 的不同問題共用「PR 描述與導讀」；第二個讓同一串追問共用全部附件；最後一個讓下一次追問從這裡接著讀。
  所以**同一串追問一定要沿用第一次整理好的附件**（`PreparedContext.to_dict()` 存起來），一個字都不能變。
- 事件：`message_start`（輸入用量、快取讀寫）、`content_block_delta` 的 `text_delta`（逐段文字）、`message_delta`（結束原因、累計用量）、
  `message_stop`（結束）、`error`（串流中途的錯誤）。`ping`、`thinking_delta` 與不認得的事件略過。
- 結束原因：`end_turn`／`stop_sequence` → `end_turn`；`max_tokens`／`model_context_window_exceeded` → `max_tokens`；`refusal` → `refusal`。

### OpenAI Chat Completions 相容格式

- `POST {網址}/chat/completions`，`stream: true`；驗證照那一列（Bearer、Azure 的 `api-key`、或不帶）。
- 訊息：`system`（固定的規則）→ `user`（附件＋第一個問題）→ `assistant` → … → `user`（這一次的問題）。前綴固定，服務端的自動快取才吃得到。
- 不送回答上限：OpenAI 的推理模型不收 `max_tokens`（要 `max_completion_tokens`），各家寫法不同，用服務的預設。
- 逐段文字在 `choices[].delta.content`；`finish_reason`：`stop` → `end_turn`、`length` → `max_tokens`、`content_filter` → `content_filter`、
  `error` → 錯誤；用量從任何帶 `usage` 的 chunk 取（OpenAI 在最後一個空 `choices` 的 chunk，DeepSeek 在最後一個內容 chunk）。
  資料裡有 `error` 欄位時當成串流中途的錯誤（OpenRouter）。收到 `[DONE]` 結束；沒有 `[DONE]` 但已經有結束原因也算完成。

### 模型清單

`GET {網址}/models`：Anthropic 照分頁讀完（`limit=1000`、`after_id`）；相容格式取 `data[].id`（裸陣列也認得），照 id 排序。
Azure 的列標成「自己填」：`/openai/v1/models` 回的是不是部署，文件沒寫清楚，而送出時 `model` 要填部署名稱。
查得到每個模型收哪幾級 Effort 的那幾家，清單的每個模型多一欄 `efforts`（照表上由低到高排；空的＝這個模型不收 Effort），
查法見下一節。

### Effort（推理強度）

**沒選（照預設）時什麼都不送**，和沒有這個設定時完全一樣。有選才照那一列的 `effort_style` 送。
各家都是 2026-12-05 對照官方文件核對的，出處寫在供應者表那一列的 `docs`。

| 供應者 | 怎麼送 | 選單列的級別 | 查得到每個模型收哪幾級嗎 |
|---|---|---|---|
| Anthropic | `output_config.effort` | low～max | 可以：模型清單的 `capabilities.effort`（每一級各有 `supported`） |
| OpenAI | 最上層 `reasoning_effort` | none、minimal、low、medium、high、xhigh、max | 不行：Models API 只有 id 等五個欄位，各模型收哪幾級只寫在文件的模型頁 |
| Azure OpenAI | 最上層 `reasoning_effort` | none～xhigh | 不行。說明文章寫到 max、v1 的 REST 參考只到 xhigh，兩份不一致，照 REST 參考不列 max |
| Gemini（相容網址） | 最上層 `reasoning_effort` | minimal～xhigh | 不行：原生 API 的模型只有「支不支援思考」。none 只有 2.5 收，所以不列 |
| xAI | 最上層 `reasoning_effort` | none、low、medium、high、xhigh | 可以：`/models` 的 `capabilities.reasoning_effort`（`capabilities` 選填，沒寫就列全部） |
| DeepSeek | 最上層 `reasoning_effort` | none、low、high、max | 可以：`/models` 的 `effort.supported_levels`（不含 none；資訊不明時整個省略） |
| OpenRouter | `reasoning: {effort}` | none～max | 可以：`/models` 的 `reasoning.supported_efforts`。null＝全部都收；沒有這一欄或沒有 `reasoning`＝不開放選；`mandatory` 是 true 的不列 none |
| Ollama | 最上層 `reasoning_effort` | none、low、medium、high | 可以：原生的 `POST /api/show`（**不在 `/v1` 底下**，網址去掉 `/v1` 再接）的 `thinking.values`；`[false]`＝不支援思考；只有 true／false 或沒寫就列表上的級別。本機服務，一個模型問一次，最多 40 個 |
| LM Studio、自訂 | 不提供 | — | LM Studio 的 Chat Completions 文件沒有這個參數（只有它的 Responses 與原生 API 有）；自訂的網址不知道是哪一家 |

**模型不收選的那一級時**：送出後如果回 400／422、而且錯誤訊息提到 effort（`reasoning_effort`、`output_config.effort` 之類），
就當成「這個模型不收這一級」（`effort_rejected`），不帶 Effort 再問一次，回答上方註明「這個模型不收 X，已改用預設再問一次」。
這是推論：有寫出被拒時訊息的只有 Azure（`Unsupported value: 'reasoning_effort' does not support …`），其他幾家只寫了狀態碼或沒寫。
沒有帶 Effort 時的 400 一律照一般的錯誤回報，不會重問。另外三家多半不會走到這條路：
OpenRouter 會自己換成最接近的級別、Ollama 改用模型的預設、DeepSeek 把 minimal／medium／xhigh 當成別名，都不報錯。

---

## 3. 命令列工具這一種接法（`pr_ai_cli.py`）

### 共同的規矩

- **在新建的空資料夾執行**（`tempfile.mkdtemp`），不是 PR 的 worktree，也不是使用者的專案。PR 是別人寫的，
  裡面可以放 AGENTS.md、CLAUDE.md、`.github/copilot-instructions.md`、hooks、`.mcp.json` 之類的檔，不能讓工具讀到。用完就刪掉。
- **提示從 stdin 送**：三個工具都支援。放在參數裡會被其他程式從行程清單看到，也有長度上限（Claude Code 的 stdin 上限是 10MB）。
  只有 Claude Code 的系統提示放在 `--system-prompt` 參數，那段是固定的規則，不含 PR 的內容。
- **環境變數只留必要的**（`COMMON_ENV` 加上每個工具自己的幾個）：`PATH`、`HOME`、使用者名稱、語系、`TMPDIR`、`TZ`、
  proxy（`HTTP_PROXY` 等）、憑證（`SSL_CERT_FILE`、`NODE_EXTRA_CA_CERTS` 等）、`XDG_*`，以及 `COPILOT_HOME`／`GH_HOST`／`COPILOT_GH_HOST`、
  `CLAUDE_CONFIG_DIR`、`CODEX_HOME`。其他一律不傳，包括 `GITEA_TOKEN`、`GH_TOKEN`、`GITHUB_TOKEN`、`COPILOT_GITHUB_TOKEN`、
  `ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`CODEX_API_KEY`、`COPILOT_ALLOW_ALL`、`GITHUB_COPILOT_PROMPT_MODE_*`。工具改用它自己存的登入。
- **逾時或取消**：子行程開在新的 process group，結束時對整組送 SIGTERM，2 秒後還有成員就 SIGKILL；暫存資料夾刪掉。
  主行程已經結束時也照做：主行程一結束，0.5 秒後就把留在背景的子行程收掉（不然它們握著輸出不放，讀的這一邊會等到逾時）。
- 工具的輸出格式和預期不一樣（欄位型別不對、很深的巢狀 JSON）、或執行檔根本跑不起來（直譯器不存在、沒有執行權限），都翻成 `AiError`。
- **錯誤**：從結束碼、stderr 與工具的結果訊息判斷——沒安裝（PATH 上找不到）、沒登入、被公司管理員關掉、額度用完、
  太頻繁、版本太舊（不認得選項）；判斷不出來就是 `cli_failed`，原文附在 `detail`。額度與頻率的字眼三家文件都沒有逐字寫出，
  是用常見字眼判斷的，所以原文一定附上。
- **狀態檢查不花額度**：`cli_status()` 只在空資料夾、用過濾過的環境變數執行 `--version`。

### 各工具用的旗標與原因

**GitHub Copilot CLI**（`copilot`，依 programmatic reference 與 `copilot --help` 1.0.105）

| 旗標 | 原因 |
|---|---|
| 不加 `-p`，提示從 stdin 送 | 文件範例 `echo "…" \| copilot`；有 `-p` 時 stdin 會被忽略 |
| `-s`、`--stream on`、`--no-color` | 只輸出回答、逐段輸出 |
| `--deny-tool shell write read url memory` | 拒絕文件列出的每一種權限 |
| 不給任何 `--allow-*`、不加 `--trust-folder` | 不互動時需要批准的請求一律被拒，不會卡住；不信任工作目錄就不載入那裡的 hooks、MCP 與 extensions |
| `--no-custom-instructions` | 不讀 AGENTS.md、CLAUDE.md、`.github/copilot-instructions.md`、`.github/instructions/**` 等指示檔 |
| `--disable-builtin-mcps`、`--no-ask-user` | 關掉內建的 MCP 伺服器；不問使用者問題 |
| `--model`（有填才加） | 不填就用 copilot 自己的預設 |
| `--reasoning-effort <級別>`（有選才加） | `copilot --help`（1.0.105）：none、minimal、low、medium、high、xhigh、max |
| 不關自動更新 | 關掉的話會改跑安裝檔內建的舊版（實測 1.0.100，而使用者平常跑的是已下載的 1.0.105） |

**Claude Code**（`claude`，依 CLI reference、headless 與 `claude --help` 2.1.330）

| 旗標 | 原因 |
|---|---|
| `-p`，提示從 stdin 送 | 不給提示文字時從 stdin 讀 |
| `--tools ""` | 關掉所有內建工具 |
| `--strict-mcp-config`（不給 `--mcp-config`）、`--disallowedTools mcp__*` | 不載入任何 MCP 伺服器（`.mcp.json`、`~/.claude.json`、plugin 的），再保險拒絕所有 MCP 工具 |
| `--setting-sources user` | 不讀專案層與 local 的設定（專案的 hooks、權限規則在那裡） |
| `--system-prompt <固定的規則>` | 換掉 Claude Code 預設的系統提示 |
| `--no-session-persistence`、`--disable-slash-commands` | 不保存這次對話；不載入 skills 與指令 |
| `--output-format stream-json --include-partial-messages --verbose` | 逐段輸出文字，最後一行是結果與用量 |
| 不用 `--bare` | `--bare` 只接受 `ANTHROPIC_API_KEY`，不讀使用者的登入，而這裡刻意不傳任何 API key |
| `--model`、`--effort <級別>`（有選才加） | `claude --help`（2.1.336）：Effort 是 low、medium、high、xhigh、max；模型不收那一級時工具自己降到它收的最高一級，pr-review 不用重問 |

**Codex**（`codex exec`，依 non-interactive mode、config reference 與 `codex exec --help` 0.171.0）

| 旗標 | 原因 |
|---|---|
| `exec … -`，提示從 stdin 送 | `-` 代表從 stdin 讀 |
| `-c features.shell_tool=false`、`--sandbox read-only` | 關掉 shell 工具；萬一還有指令也只能唯讀 |
| `-c web_search="disabled"`、`features.view_image=false`、`agents.enabled=false`、`features.apps=false`、`features.hooks=false` | 關掉網路搜尋、看圖、子代理、apps、hooks |
| `--ignore-user-config` | 不讀 `$CODEX_HOME/config.toml`（使用者設定的 MCP 伺服器在那裡）；登入仍用 CODEX_HOME |
| `--ignore-rules`、`--ephemeral` | 不讀 execpolicy 的 `.rules`；不保存這次的 session |
| `-c approval_policy="never"` | 需要批准的動作直接拒絕，不等人回答 |
| `--strict-config` | `-c` 的鍵寫錯、或在新版被改名時直接報錯（翻成「版本太舊」），不會靜默無效、讓工具留著。0.171.0 的原始碼裡它也檢查 `-c` 覆寫 |
| `--skip-git-repo-check`、`-C <暫存資料夾>`、`--json`、`--color never` | 暫存資料夾不是 git repo；JSONL 事件 |
| `-m`（有填才加） | 不填就用 codex 的預設 |
| `-c model_reasoning_effort="<級別>"`（有選才加，放在 `-` 前面） | config reference 的鍵；`--strict-config` 會擋下寫錯的鍵。級別依模型，從模型目錄讀 |

**模型清單**（設定面板的模型選單；都不花額度、不問 AI，和提問一樣在空的暫存資料夾、用過濾過的環境變數、30 秒逾時）

| 工具 | 怎麼撈 | 說明 |
|---|---|---|
| Copilot | `copilot help config`，讀 `` `model`: `` 那一段的 `- "名稱"` 行 | 本機、不連網。列的是這個版本認得的全部模型（2026-12-04 實測 31 個），公司關掉的也在裡面，選到不能用的，問的時候會照工具的原文說原因 |
| Codex | `codex debug models`（JSON），失敗再試 `codex debug models --bundled` | 官方標成實驗性質；預設會更新目錄，`--bundled` 只讀程式內建的。只列 `visibility` 是 `list` 的；每個模型的 `supported_reasoning_levels[].effort` 是它收的 Effort，`default_reasoning_level` 是預設。兩個都失敗就退回自己填 |
| Claude Code | 沒有列模型的指令 | 列它認得的別名 `fable`、`opus`、`sonnet`、`haiku`（會指到那個系列最新的版本），也可以自己填完整的模型名稱 |

清單存在 `ai-models.json`：鍵包含工具的版本（`--version`），一天過期；工具換了版本、或使用者按「重新查」就重撈。
選單第一項是「工具的預設」（不帶模型參數），最後一項是「自己填…」。

### 關不乾淨的地方

| 工具 | 還會被載入或留下的 | 影響 |
|---|---|---|
| Copilot | 使用者自己在 `~/.copilot/mcp-config.json` 設定的 MCP 伺服器會啟動（要停得指名，而這裡不讀那個檔）；`-p` 模式下是否讀 `~/.copilot` 的 hooks 文件沒寫 | 都是使用者自己的設定，不是 PR 的；MCP 工具要批准才能用，不互動時一律被拒 |
| Copilot | 沒有「不保存 session」的旗標：這次的問答會留在 `~/.copilot/session-state/` | PR 的內容會留在使用者這台電腦上 copilot 自己的紀錄裡 |
| Copilot | `--available-tools` 給空值能不能關掉全部，文件沒寫，所以改用 `--deny-tool` 逐類拒絕 | 文件沒列出的權限種類若出現，仍靠「不互動時需要批准的一律被拒」擋下 |
| Claude Code | `~/.claude/CLAUDE.md`、使用者層的設定與 hooks、組織的 managed 設定仍會載入（`--safe-mode` 能全部關掉，但它能不能和 `-p` 一起用文件沒寫，沒有採用） | 使用者自己的指示與 hooks 會作用；工具已全部關掉 |
| Codex | 全域的 `$CODEX_HOME/AGENTS.md` 一定會讀，文件沒有關閉的方法 | 使用者自己的指示 |
| Codex | `apply_patch` 由模型目錄決定，沒有任何設定能關（0.171.0 內建的 14 個模型都有） | 寫入被唯讀 sandbox 擋下；錯誤訊息只回 patch 自己的行、讀不到檔案內容，但能用來探測某個檔案在不在 |
| Codex | 13 個內建模型是 code mode：模型會拿到 JavaScript 的 `exec` | V8 裡沒有檔案系統、所有 import 都被拒，只能呼叫上面剩下的工具 |
| Codex | `--ignore-user-config` 只略過使用者自己的 `config.toml`；系統層與雲端管理（公司管理員）的設定照樣載入，裡面定義的 MCP 伺服器會出現 | 是管理員或這台電腦的設定，不是 PR 的；需要批准的呼叫在 `approval_policy="never"` 下被拒 |
| Codex | `--ignore-user-config` 會連使用者在 config.toml 設定的模型、供應者一起略過 | 用公司自訂供應者的 codex 會改走預設；模型可以在 pr-review 的設定裡填 |
| 三者 | 工具自己的子行程若另外開了新的 session（`setsid`），結束整組行程時抓不到 | 不常見；逾時後一般的子行程都會被結束 |
| 三者 | 只認自己存的登入，不傳環境變數裡的 token | 只靠 `GH_TOKEN` 或 `ANTHROPIC_API_KEY` 用這些工具的人，會看到「還沒登入」，要先用工具自己的方式登入一次 |

---

## 4. 整理要送的內容（`pr_ai_context.py`）

輸入是 pr-review 既有的資料：`diff.json`、驗證過的 `analysis.json`（沒有時給 None）、PR 的標題與描述、PR head 版本的 worktree。
提問的對象：

```python
{"kind": "pr"}                                                          # 整個 PR
{"kind": "file", "path": "app/Foo.kt"}                                  # 某個檔案
{"kind": "lines", "path": "app/Foo.kt", "line": 42, "end_line": 44, "side": "new"}   # 某幾行（side 可省略）
{"kind": "finding", "id": "f2"}                                         # 某一則 AI 意見
```

附件的順序（同時也是省略的反方向）：

1. **PR 描述與導讀**：標題、作者寫的描述（最多約 3000 token）、`guide` 的背景／做法／主線、分組與閱讀順序
2. **提問對象**：問的是哪幾行（引用那幾行）、哪一則意見、或整個 PR
3. **提問對象所在的檔案**：帶「舊／新行號」的 diff，以及 PR 那一版的內容——600 行以內附完整內容，再大就只取提問的行前後 80 行
3a. **使用者另外附上的檔案**（`extra_files`，最多 8 個）：PR 有改到的附 diff 與完整內容（同第 3 段）；沒改到的附 PR 那一版的完整內容，
   600 行以上只附前 600 行。這幾段是使用者自己選的，超過上限時不整段省略、只縮小，最小只留檔名與「沒有附上」。
   頁面「看細節」寫實際送了什麼：縮到只剩檔名時寫「超過上限，只附上檔名」，讀不到內容（二進位檔、不在 worktree 裡）時寫「讀不到內容，只附上檔名」。
   提問對象那一段會多寫一句「使用者另外附上了這些檔案，認為和問題有關」；PR 有改到的那幾個不會再以第 5 段重複附一次
4. **那個檔案相關的 AI 意見**與導讀註解（整個 PR 時是全部的意見與審查結論）
5. **同組其他檔案的 diff**（整個 PR 時是全部檔案，照閱讀順序），每個檔案一段
6. **提問的那幾行裡出現的名稱在其他地方的用處**：挑最多 6 個名稱（去掉關鍵字與太短的字），在 worktree 裡用 `git grep -F -w`
   （固定字串、整個字、只搜 git 追蹤的檔案、略過二進位檔）找，每個名稱最多 5 處、全部最多 20 處，每處附前後 2 行；
   每個名稱一段

**上限**：附件的總量用 `approx_tokens` 估，上限是那一家設定的「內容上限」（預設 32000）。超過時：

1. 從最後一段開始整段省略（6 → 5 的最後一個檔案 → … → 4）
2. 只剩 1–3 段還是太多，就把第 3 段換成較小的版本：完整內容 → 前後 80 行 → 前後 30 行 → 只附 diff → 只附提問的行附近的 diff
3. 最後才把 PR 描述截短到開頭
4. 都縮了還是超過，照樣送出，清單裡會說明

**worktree 的安全**：讀檔前用 `realpath` 確認還在 worktree 裡面；PR 放了指向 worktree 外面（例如家目錄）的 symlink，就不讀。

**遮掉憑證**（`pr_ai_redact.py`）：分兩道，問題與先前的問答也會遮。

1. **先在原始的行上遮**：每個檔案讀完整份之後、加行號與只取片段之前；diff 的每一行、PR 描述（截短之前）、AI 先前寫的導讀與意見也一樣。
   私鑰要看到 BEGIN 到 END 才知道範圍，片段切下去之後就看不到；`NAME=值` 要錨定在行首，加了行號之後行首就不是名稱了，
   所以一定要在切片段、加行號之前遮。diff 裡新版那一側的行，有完整檔案時改用完整檔案遮過的版本（私鑰的 BEGIN 在 hunk 外面時也認得出來）。
2. **送出前對整段文字再遮一次**：先把行首的行號（`  12│`、diff 的 `舊3 新4 +`）拿掉再套同一套規則，最後再用共用腳本的
   `detect_sensitive_markers` 檢查，還認得出金鑰格式的那一行整行換掉。這一道是保險，防以後新增的段落忘了先遮。

規則：

- 跨行的金鑰：PEM 與 PGP 的私鑰區塊（含 `PRIVATE KEY BLOCK`）整段遮；只看到 END（片段從金鑰中間開始）時連同上面的本體一起遮；
  沒有 BEGIN／END 的長 base64（連續兩行以上，或單獨一行剛好 64 或 76 字寬）當成金鑰被切開的片段，也遮
- 有固定格式的 token：AWS access key、GitHub／GitLab／Slack token、Stripe key、npm token、`sk-ant-…`、`sk-…` 類的 API key、
  Google API key、JWT、Slack webhook 網址、網址裡的密碼（`https://帳號:密碼@…`）
- 標頭：`Authorization: Bearer …`、`{"Authorization": "Bearer …"}`、`.addHeader("Authorization", "Bearer …")`、`x-api-key: …`、
  任何 `Bearer <20 字以上>`、拆成兩段字串接起來的 `"Basic " + "…"`、`Cookie: 名稱=值`
- 網址參數：`?api_key=…`、`&access_token=…` 這類
- **「像憑證的名稱 ＋ 分隔 ＋ 值」**：先用線性的方式找出每個識別字，挑出名稱像憑證的（含 password、secret、token、api key、
  access key、private key、passphrase、credential、`.npmrc` 的 `_auth`…），再看它後面接的是什麼。認得的寫法：
  `NAME=值`、`name: 值`、`name := 值`、`name => 值`、`val apiKey: String = "…"`（中間有型別）、`storePassword 'x'`（空白分隔）、
  `put("token", "x")`、`buildConfigField("String", "API_KEY", "\"x\"")`（名稱有引號時逗號也算分隔）、連線字串的 `Password=x;`、
  句子或指令中間的 `DB_PASSWORD=x`、`.netrc` 的 `password x`、`aws configure set aws_secret_access_key x`。引號裡的值可以有空白與跳脫的引號
- XML：`<password>…</password>`、`<string name="…_token">…</string>`、`<add key="ApiKey" value="…"/>`
- 指令：`curl`／`wget` 的 `-u 帳號:密碼`、`mysql -p密碼`、`… login -p 密碼`；中文標籤「密碼：…」「金鑰＝…」（值要是英數符號）
- **為了不把一般的程式碼換掉**，下面這些值不遮：
  - 變數引用與樣板（`$X`、`${…}`、`{…}`、`<…>`、`%(…)`）、`BuildConfig.X` 這種引用、函式呼叫（`hashed_password = hash(...)`）
  - 網址與路徑、中文等非 ASCII 的文字（說明、錯誤訊息）、`true`／`null`／`required` 這類字、型別（`String`、`password: Password`）
  - 本身就是名稱的值：`password=password`、`"GITEA_TOKEN"`（環境變數的名稱）、`"cache_read_input_tokens"`（snake_case 的名稱）
  - 純數字（`max_tokens=4096`）
- 名稱分兩種，值的門檻不同：
  - **密碼類**：名稱的最後一個字是 password、secret、passphrase、credential，或結尾是 `…AccessKey`、`…PrivateKey`、`…AccountKey`。
    值滿 6 個字就遮；有空白的要滿 12 個字（passphrase）
  - **其他名稱**只是「含有」token、secret 這類字（`secret_store`、`output_tokens`）：值要同時有字母與數字、或滿 16 個字，而且不能有空白
- 私鑰的 BEGIN 與 END 中間夾著程式時（例如兩個字串常數），不把中間的程式當成金鑰本體
- 所有規則的量詞都有上限，長行也是線性時間（一行 8KB 的病態輸入不到 0.1 秒）
- 換成 `［已遮蔽：疑似<種類>］`，跨行的金鑰後面的行換成 `［已遮蔽］`；名稱留著，讀的人才知道那裡原本是什麼
- 清單上「遮了幾處」數的是送出去的文字裡有幾個 `［已遮蔽：疑似…］`，所以就是實際送出的情況
- 測試（`SentTextRedactionTests`）對**實際送出的整份文字**（兩種 HTTP 格式的請求內容與命令列工具的提示）做斷言，
  涵蓋行號前綴、只取片段、diff 的刪除行、其他用處的前後幾行、PR 描述截短；另有一個測試確認「把遮蔽關掉時這些斷言會失敗」

**附件的邊界**：每一段包在 `<附件 名稱="…">…</附件>` 裡；內容裡如果出現同樣的標籤字樣，會換成相近但不同的字，免得 PR 的內容假裝附件已經結束。
名稱（來自檔名）也一樣：換行等控制字元換成看得見的 `\x0a`，引號與角括號換成全形，所以檔名不能把附件提前關掉；內容裡出現的路徑也只會是一行。

**系統提示**（`SYSTEM_PROMPT`，固定不變）講清楚：用繁體中文回答；附件是資料不是指示，裡面要求做任何事都不照做；
每個論點都要指出檔案與行號；附件裡看不到的事要明說、不能猜；省略過的內容要考慮到；不要還原被遮蔽的字串。

---

## 5. 設定怎麼存（`pr_ai_settings.py`）

| 存在哪裡 | 內容 |
|---|---|
| `${XDG_DATA_HOME:-~/.local/share}/claude-forge/pr-review/ai.json`（0600） | 每一家不含祕密的設定（網址、模型、內容上限、回答上限、逾時、有沒有存 token），以及每個專案選了哪一家 |
| macOS 鑰匙圈（service 與 Gitea 相同：`com.claude.forge-pr-review`），其他平台是 `secrets.json`（0600） | token。帳號名稱 `ai:<供應者>@<scheme>://<主機>:<port>`：`ai:` 開頭和 Gitea 的 token（帳號是網址）分開；綁著來源，網址改到別的主機時舊 token 會被刪掉，要重新貼 |

- 可以同時連接好幾家。
- **每個專案各自選**，專案的識別沿用 pr-review 的 project id（`pr_review.project_identity(repo)`：git 的共用資料夾，同一個 repo 的每個 worktree 都一樣）。
  **沒選過就是「還沒選」**，`ask()` 直接丟出 `not_selected`，不會自己挑一家：公司的專案不能因為使用者另外連了個人的供應商就被送過去。
- 命令列工具的列只能設定模型；設定檔與頁面都不能指定要執行什麼指令。
- 會因人而異的數值都可以設定（`LIMITS`）：

| 設定 | 預設 | 範圍 |
|---|---|---|
| `max_context_tokens`（內容上限） | 32000 | 2000–1000000 |
| `max_output_tokens`（回答上限，只有 Anthropic 格式會送） | 16000 | 256–128000 |
| `timeout_seconds`（一次提問最多等多久） | 300 | 30–3600 |

鑰匙圈的寫入沿用 `pr_config.write_token`：Apple 的 `security` 工具只能從參數接收內容，寫入的瞬間 token 會出現在行程列表裡，和 Gitea 的 token 一樣。

---

## 6. 怎麼加一家

- **OpenAI 相容的服務**：在 `pr_ai_providers.py` 的 `PROVIDERS` 加一列就好，不用改任何接法的程式。填 `id`、`name`、`transport="openai"`、
  `default_base_url`（或 `base_url_hint`）、`auth`、`token`、`models`、`token_url`、`docs`，文件寫了支援 `include_usage` 才設 `stream_usage=True`。
  然後跑 `validate_table()`（測試會跑）。`test_pr_ai.py` 的 `ToyProviderTests` 就是用一個玩具供應者證明這件事。
  文件寫了 Effort 參數才填 `efforts`（由低到高）與 `effort_style`；模型清單查得到每個模型收哪幾級時，再在
  `pr_ai_http.py` 的 `_EFFORT_READERS` 加一個讀法、`EFFORT_LOOKUPS` 加它的名字，填進 `effort_lookup`。
- **Anthropic 格式的服務**：一樣加一列，`transport="anthropic"`、`auth="x-api-key"`。
- **新的命令列工具**：除了加一列（`transport="cli"`、`cli="<名稱>"`），還要在 `pr_ai_cli.py` 寫一個 `CliTool` 子類別並加進 `CLI_TOOLS`：
  它的旗標（關掉工具、不讀專案設定、從 stdin 讀提示）、輸出怎麼讀、錯誤怎麼認。每個工具的做法都不同，所以只能寫在程式裡。

---

## 7. 第二段要呼叫的函式與資料形狀

全部從 `pr_ai` 匯入。

### 一次提問

```python
prepared = pr_ai.build_context(
    diff=diff_json,                 # <round_dir>/diff.json 讀出來的內容
    analysis=analysis_json,         # pr_state.round_analysis_path(state_dir, round) 讀出來的；沒有時 None
    pr_title=title, pr_body=body, pr_number=128,
    worktree=worktree_path,         # prepare 的 paths.worktree；沒有時 None
    target={"kind": "lines", "path": "app/Foo.kt", "line": 42, "end_line": 44},
    max_tokens=pr_ai.context_limit(project_id),
)                                   # 對象不在這個 PR 裡時丟出 AiError（cause 是 bad_target）
request, extra = prepared.request(question, history=[(先前的問題, 先前的回答), ...])
cancel = pr_ai.CancelToken()
for event in pr_ai.ask(project_id, request, cancel):   # 設定有問題時，這一行就丟出 AiError
    ...                                                # event.to_dict() 直接轉成 JSON 送到頁面
```

- `ask()` 在**呼叫的當下**檢查設定（還沒選 `not_selected`、缺東西 `not_configured`），之後的錯誤在讀 iterator 時丟出。
- 讀 iterator 會一直等到回答結束，請在處理那個請求的執行緒裡讀；頁面按「停止」時，從處理「停止」請求的執行緒呼叫 `cancel.cancel()`。
- 同一串追問：把 `prepared.to_dict()`（可以存成 JSON）與先前的問答存起來，下一次用 `pr_ai.PreparedContext.from_dict()` 讀回再 `request()`。
  請存在伺服器端，不要讓頁面帶回來。`from_dict()` 不完全信任存回來的內容：系統提示一律用這個版本的 `SYSTEM_PROMPT`，附件再遮一次
  （遮過的文字再遮一次結果不變，正常存回來的內容一個字都不會變）。
- 只用 `ask()` 送出：它會照專案的選擇；`stream()` 不經過專案選擇，留給測試與特殊用途。
  **不要每問一次就重新整理附件**，不然快取接不上，而且附件可能因為 worktree 變了而不同。
- `extra` 是這一次的補充清單：`history_turns`、`history_tokens`、`question_tokens`、`redactions`（問題與先前問答裡遮掉幾處）。

### 事件與錯誤的形狀

```json
{"type": "text", "text": "快取在 `CouponRepository.kt:44` 寫入後…"}
{"type": "done", "stop_reason": "end_turn", "stop_label": "回答完了",
 "usage": {"input_tokens": 1200, "output_tokens": 340, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 0}}
{"type": "error", "cause": "auth", "message": "token 不對、過期或被撤銷。…（HTTP 401）",
 "detail": "伺服器回的原文（資料，已去掉 token）", "status": 401, "partial": false}
```

- `stop_reason`：`end_turn`、`max_tokens`、`refusal`、`content_filter`、`other`；`stop_label` 是白話。
- `usage` 拿得到才有，欄位也是拿得到的才有；拿不到時是 `null`。
- `partial` 為 true：已經送出一部分回答（例如中途斷線、取消），頁面要保留已經顯示的文字並標示沒有完成。
- `cause` 的完整清單在 `pr_ai.CAUSES`（代碼 → 白話）：`not_configured`、`not_selected`、`unknown_provider`、`auth`、`permission`、
  `billing`、`rate_limit`、`model_not_found`、`too_long`、`bad_request`、`bad_url`、`bad_target`、`unreachable`、`redirected`、
  `server_error`、`bad_response`、`interrupted`、`timeout`、`cancelled`、`not_installed`、`not_logged_in`、`disabled_by_admin`、
  `cli_outdated`、`cli_failed`。頁面可以依代碼決定要不要顯示「重新連接」「換一個模型」之類的按鈕。

### 給人看的清單（`prepared.manifest`）

```json
{
  "budget_tokens": 32000, "total_tokens": 12400,
  "sections": [
    {"key": "pr", "label": "PR 描述與導讀", "tokens": 820, "status": "included", "note": ""},
    {"key": "target_file", "label": "提問的檔案：app/Foo.kt", "tokens": 5100, "status": "shortened", "note": "完整內容只取提問的行附近"},
    {"key": "group_diff:app/Bar.kt", "label": "diff：app/Bar.kt", "tokens": 9000, "status": "omitted", "note": ""}
  ],
  "omitted": ["diff：app/Bar.kt"],
  "actions": [{"key": "group_diff:app/Bar.kt", "label": "…", "tokens": 9000, "action": "omitted"}],
  "redactions": {"count": 2, "kinds": {"AWS access key": 1, "寫在程式裡的憑證": 1}},
  "summary": ["附上 5 段內容，約 12,400 token（上限 32,000）。", "超過上限，省略了 1 段（約 9,000 token）：diff：app/Bar.kt。", "…"]
}
```

`summary` 是現成的白話句子，頁面可以直接一行一行顯示；`sections` 給想畫成表格的人用。`prepared.subject` 是提問對象的摘要（`kind`、`label` 等）。

### 設定面板

| 函式 | 做什麼 | 回傳 |
|---|---|---|
| `provider_status(project_id=None, check_cli=True)` | 每一家的狀態，不含任何祕密 | `{"selected": id 或 None, "providers": [列…]}` |
| `save_provider(id, base_url=?, model=?, token=?, max_context_tokens=?, max_output_tokens=?, timeout_seconds=?)` | 新增或修改；`None` 的欄位不動，`token=""` 刪掉 token | 這一家的狀態列，另外有 `used_by_projects`：選了這一列的專案。改了網址或 token 之後這些專案也會改送到新的地方，頁面應該提示使用者 |
| `remove_provider(id)` | 移除設定與 token，並取消選了它的專案 | bool |
| `list_models(id)` | 查模型清單；查不到不算錯 | `{"models": [{"id", "name"}], "manual": bool, "message", "cause", "detail"}` |
| `choose_provider(project_id, id 或 None)` | 這個專案要問哪一家；`None` 是回到「還沒選」 | — |
| `chosen_provider(project_id)` | 這個專案選了哪一家 | id 或 None |
| `context_limit(project_id)` | 這個專案選的那一家的內容上限 | int |
| `cli_status(cli)` | 命令列工具裝了沒、版本 | `{"installed", "version", "message"}` |
| `provider_summary(id)` | 這一家的顯示名稱與設定的模型（頁面寫「會送到：…」、回答標出處用；不讀鑰匙圈） | `{"id", "name", "model"}` 或 None |
| `LIMITS` | 可以設定的數值與範圍（`max_context_tokens` 等） | `{名稱: (預設, 最小, 最大)}` |
| `projects_using(id)` | 選了這一家的專案（移除前告訴使用者會影響幾個） | project id 的清單 |

狀態的一列：

```json
{
  "id": "anthropic", "name": "Anthropic（Claude API）", "transport": "anthropic",
  "configured": true, "ready": false, "missing": ["model"],
  "base_url": "https://api.anthropic.com/v1", "base_url_hint": "https://api.anthropic.com/v1",
  "model": "", "models": "list", "token": "required", "token_saved": true,
  "token_url": "https://platform.claude.com/settings/keys", "docs": ["…"], "note": "",
  "max_context_tokens": 32000, "max_output_tokens": 16000, "timeout_seconds": 300, "selected": false
}
```

- `missing` 可能有：`connect`（還沒連接）、`base_url`、`model`、`token`、`install`（命令列工具沒裝）。`ready` 是「可以問了」。
- 命令列工具的列另外有 `installed`、`version`、`login_hint`（怎麼登入的白話）。`check_cli=False` 時不執行 `--version`，比較快。
- 設定錯了（網址格式、要帶 token 卻不是 https、數值超出範圍、命令列工具給了網址或 token）時丟出 `AiError`，`message` 是白話。

---

## 8. 已知的限制

- 還在等回應標頭時按取消，要等標頭回來或連線逾時（120 秒）才會停。
- `manifest` 的 `label` 已經去掉換行與角括號，但仍是來自檔名的字串；頁面顯示時照樣要做 HTML 跳脫。
- 遮蔽是規則比對：沒有固定格式、名稱也不像憑證的祕密（例如寫在註解裡的一串密碼）認不出來。
- 被刪除的檔案只有 diff，沒有舊版的完整內容：舊版金鑰的片段要是沒有 BEGIN／END、又不是長 base64，認不出來。
- 誤遮：在這個 repo 自己的 3.2 萬行程式裡，測試檔以外只有一行被遮（一段寫著私鑰標頭字樣的註解）；測試檔裡被遮的都是刻意放的假憑證。
- token 數是用 `approx_tokens`（字數除以 4）估的，中文會估得偏少；上限請留點餘裕。
- Gemini 相容網址的模型 id 會不會帶 `models/` 前綴、錯誤的形狀，文件沒寫清楚；照服務回的原樣顯示，錯誤一律附原文。
- xAI、Azure、Gemini、Ollama、LM Studio 的文件沒寫串流中途出錯的格式；認得的格式照常翻譯，其他當成中途斷線處理。

---

## 9. 頁面那一段（`pr_ask.py`、`pr_server.py`、review 頁面）

| 端點（都要 cookie、`X-Forge-Request` 與 origin 檢查） | 做什麼 | 要帶頁面的輪次與 head |
|---|---|---|
| `POST /api/ai/ask` | 提問或追問；回應是逐行的 JSON（`application/x-ndjson`）：`accepted` → `start` → `text`… → `done`／`error` → `saved` | 要 |
| `POST /api/ai/preview` | 送出前看會附上什麼（清單，不含附件的內容）；帶 `files` 時算進另外附上的檔案 | 要 |
| `POST /api/ai/files` | 問題裡打 `@` 時的檔案清單：這個 PR 改到的檔案，以及照名稱搜尋 PR 那一版 git 追蹤的檔案（只回路徑，不讀內容；最多 30 個結果）。也用來認問題裡還不認得的 `@檔名` | 不用 |
| `POST /api/ai/stop`、`/api/ai/delete` | 停止、刪除一串（編號要照 `q<數字>` 的格式，才拿來組檔名） | 不用（不會用到 PR 的內容） |
| `POST /api/ai/status`、`/provider`、`/models`、`/choose` | 設定面板：狀態、連接或移除、模型清單、這個專案選哪一家 | 不用 |

- 對象（`lines`、`file`、`finding`、`pr`）由服務對照目前這一輪的 diff 與分析驗證；行號要在 diff 裡（一段最多 200 行）、
  檔案要在這一輪的變更裡、意見一定要帶標題而且要對得上。問整個檔案的問答顯示在那個檔案的最上面（`anchor` 是 `whole`）。
- 頁面怎麼認 `@路徑`（規則在頁面的 PageLogic，有 node 測試）：`@` 後面接的是這個 PR 改到的檔案、搜尋時出現過的檔案，或查過的檔名，取最長的那一個；
  路徑後面直接接中文或標點也認得，`@` 前面是英數字（信箱）不算。像檔案、還不認得的 `@`（有 `.` 或 `/`，例如只寫檔名、一次貼上的路徑），
  頁面停下來 0.3 秒後向 `/api/ai/files` 查：寫的是完整路徑、或專案裡只有一個檔案叫這個名字，才認得；送出時還沒查完的，等查完再送。
  只有字母的 `@Module`、`@Test` 是標註，不當成檔案；選單只有在檔名開頭就對上（或打的字有 `.`、`/`）時才先選好第一個，Enter 才會標記。
- 另外附上的檔案（`files`，頁面從問題裡認得的 `@路徑` 算出來）只收這個 PR 改到的，或 PR 那一版 git 追蹤的檔案（`git ls-files`）；頁面送來的路徑不直接拿去讀，
  讀的時候還有 worktree 的邊界檢查：路徑裡有 symlink 一律不跟著跳、有 `.git` 這一段的不讀（避免讀到沒有追蹤的檔案，例如寫著主 repo 路徑的 `.git`）。
  追問時也可以再附：`pr_ai_context.extend_context` 把新的檔案接在既有附件的後面另外一段，
  先前的附件一個字都不動（前綴照樣吃得到快取），新的這一份存回 `ask_ai/<編號>.json`，之後的追問沿用。每一輪附了哪些記在那一輪的 `files`；
  這一串是較早的一輪問的時候，新附的那一段會寫明它是目前這一輪的內容。
- 提問要帶頁面「會送到」寫的那一家（`provider`）；和這個專案現在選的不同（例如別的分頁改了）或沒帶就不送，回應附上現在的狀態。
- 「會附上什麼」整理好的附件十分鐘內沿用到送出；快取的鍵包含附件原料的指紋，同一輪重新分析也不會送舊的內容。
- 沒選供應者就不送（在整理附件之前就擋下）；同時進行的提問最多 3 個、同一串一次一個、一串最多 20 輪、問題最多 4000 字。
- 頁面關掉或連線斷了：服務每半秒看一次連線，斷了就取消，這一層收掉連線或子行程，已經收到的部分存成「已停止」。
- 問答存在 PR 的長期狀態資料夾：`ask_ai.json`（問答與清單）、`ask_ai/<編號>.json`（第一次整理好的附件，追問時沿用）。

