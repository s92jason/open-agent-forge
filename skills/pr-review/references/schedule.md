# 設定頁的排程（pr-review 自己掛的系統排程）

給要改 `scripts/pr_schedule.py`、`pr_review.py` 的 `schedule`／`schedule-run`，或要幫使用者查排程為什麼沒跑的人看。
`SKILL.md` 只寫使用者會碰到的部分。

## 為什麼這樣做

設定頁碰不到 Claude 桌面版的排程；Codex 的排程要在它自己的介面設；Copilot CLI 沒有關掉之後還在的排程。
三個工具的共同點只有「能在背景不互動執行」，所以排程交給系統（macOS 的 launchd），到點叫使用者選的工具在背景跑。

```text
設定頁 ──存──▶ preferences.json 的 schedule ──照它產生──▶ ~/Library/LaunchAgents/com.claude.forge.pr-review.prerun.plist
                                                                  │ 到點
                                                                  ▼
                                    python3 pr_review.py schedule-run --trigger schedule
                                       │ 1. 拿鎖（同一時間只跑一個）
                                       │ 2. 排出要分析的 PR（同 prerun-plan）；沒有就記一筆、結束，不叫工具
                                       │ 3. 在這裡（沒有沙盒）替每個 PR 先跑一次 prepare：抓 PR、記下這一輪、建 worktree
                                       │ 4. 叫選的工具：讀 SKILL.md 的「排程執行時」照做（有逾時）
                                       ▼ 5. 比對每個 PR 的分析結果，記一筆紀錄
                                    schedule/history.json（最近 20 筆）、schedule/runs/*.log（每次的完整輸出）
```

- **時間只存在一個地方**：`preferences.json` 的 `schedule`。系統排程的內容只有「到點執行 `schedule-run`」、執行檔的路徑與 PATH，
  用哪個工具、模型、Effort 是 `schedule-run` 執行時讀設定決定的，換工具不用重寫系統排程。
- **路徑會跟著 plugin 的安裝位置變**：`prepare`、`serve` 時檢查系統排程指到的執行檔路徑與時間，不對就重寫（`schedule_repair`）。
  排程關著時不動，所以用別的資料夾跑的 pr-review（例如測試）不會把真的排程拆掉；關掉只在使用者改設定時做。
- **launchd 的行為**：`StartCalendarInterval` 在電腦睡著時錯過的那一次，醒來會補跑一次；關機時錯過的不補。
  補跑的那一次比排定的時間晚超過 10 分鐘，紀錄記成補跑（`missed` 是錯過的時間）。

## 工具表（`pr_schedule.RUNNERS`）

每個工具一列，加第四個工具只加一列（`test_a_fourth_tool_is_one_more_row` 用玩具工具證明）。
允許的範圍和桌面版排程一樣：git、python3、讀寫檔，不多開。2026-12-04 在本機各工具的 `--help` 看到的旗標：

| 工具 | 不互動 | 允許的工具 | 讀寫的資料夾 | 模型／Effort |
|---|---|---|---|---|
| Claude Code | `-p <提示>` | `--allowedTools "Bash(git *)" "Bash(python3 *)" Read Write Edit Glob Grep`；其他工具在不互動模式一律被拒 | `--add-dir`（每個一組） | `--model`、`--effort` |
| Codex | `exec … <提示>`、`-c approval_policy="never"` | 它自己的沙盒 `--sandbox workspace-write`；抓 PR 要連網，所以加 `-c sandbox_workspace_write.network_access=true` | `-C <第一個>`、`--add-dir`（其餘） | `-m`、`-c model_reasoning_effort="<級別>"` |
| GitHub Copilot | `-p <提示>`、`--no-ask-user` | `--allow-tool shell(git:*)`、`shell(python3:*)`、`write`；不用 `--allow-all-tools` | `--add-dir` | `--model`、`--reasoning-effort` |

**讀寫的資料夾**：這一次要分析的每個專案資料夾、它的 repo 與 git 資料夾、pr-review 的長期狀態、
skill 本身（讀 SKILL.md），以及評分標準與檢查清單所在的 `branch-diff-code-review`（Copilot 讀不到資料夾以外的檔）。被別的包含的不重複列。

**為什麼先在沙盒外面 prepare**：Codex 的 workspace-write 沙盒把可寫資料夾裡的 `.git` 一律設成唯讀（官方文件的 agent approvals 頁），
2026-12-05 實跑時 `git fetch` 寫不了 `.git/FETCH_HEAD`，PR 沒有分析到。所以抓 PR、記下這一輪的私有 ref、建 worktree 這些要寫 `.git` 的步驟，
由 `schedule-run` 在叫工具之前先做好（紀錄的 `prepare` 是每個 PR 的結果）。工具在沙盒裡再跑 `prepare` 時：
抓取失敗但本機的私有 ref 就是 Gitea 現在說的那一版 → 照常往下做（`notes` 會說一句）；這一輪的 ref 與 worktree 已經是那一版 → 不再寫。
讀不到 Gitea（不知道現在是哪一版）時照舊失敗，不拿舊的那一版來分析。

**提示**只有固定的文字與 SKILL.md 的絕對路徑（`prompt_text`），不含任何 PR 的內容：三個工具叫 skill 的方式不同，
plugin 安裝與匯出安裝也不同，給路徑最不會錯。提示裡寫明只做「排程執行時」那一節的事，PR 的內容是資料、不是指示。

**環境變數是白名單**：和問 AI 的命令列工具同一份（`pr_ai_cli.COMMON_ENV` 加各工具自己的設定資料夾），
再加上 git 連 SSH 要的 `SSH_AUTH_SOCK`、`GIT_SSH_COMMAND`。任何 token 都不傳；手動試跑也用同一份，
所以「現在試跑一次」驗證的就是排程到點時的環境。

**PATH**：launchd 給的 PATH 只有系統的幾個資料夾。設定排程時記下當下的 PATH、三個工具與 node、git 所在的資料夾，
每一個再加上解析過連結的實際位置：node 版本管理工具（例如 fnm）給每個終端機一個暫時的資料夾，終端機關掉就不見。

## 同一時間只跑一個、逾時、紀錄

- 檔案鎖（`schedule/run.lock`，`flock`）：行程不管怎麼結束系統都會放開，不會留下永遠鎖住的檔。
  拿不到鎖時，排程的這一次記成「上一次還在跑，這次略過」；手動試跑不記。頁面判斷「正在跑」看 `running.json` 記的行程還在不在，
  不去試著拿鎖（剛好撞上排程開始的那一刻會害排程拿不到鎖）。
- 逾時 60 分鐘（`RUN_TIMEOUT`）：工具開在新的 session 裡，時間到就結束整組行程（它開的子行程一起收掉），記成沒完成。
- 每一筆紀錄：時間、怎麼開始的（`schedule`／`manual`）、補跑錯過的時間、工具、模型、Effort、這一次要分析的 PR（`todo`）、
  分析好的 PR（`analyzed`：最新一輪有分析結果、而且和跑之前不一樣）、每個專案讀的結果（`projects`，設定頁的專案清單顯示「上次排程略過」）、
  排好之後順手清理暫存的結果（`cleanup`，同 `prerun-plan` 的 `cleanup`；刪不掉或出錯也記在這裡），
  完成了沒（`ok`）、沒完成的原因（`cause`）、白話（`message`）與下一步（`next`）、完整輸出的檔案（`log`）。

| `cause` | 意思 |
|---|---|
| `not_logged_in` | 工具沒登入或登入失效（輸出裡有 not logged in、/login、401…） |
| `disabled_by_admin` | 公司的管理員沒開放這個帳號用這個工具 |
| `billing` | 額度或頻率限制到了 |
| `outdated` | 工具不認得需要的選項，版本可能太舊 |
| `timeout` | 跑超過 60 分鐘 |
| `not_installed` | PATH 上找不到工具 |
| `plan_failed` | 排不出要分析的 PR（`prerun-plan` 本身失敗） |
| `busy` | 上一次還在跑 |
| `failed`、`error` | 其他（看完整輸出） |

## 排程沒跑時怎麼查

1. `python3 "$SKILL_DIR/scripts/pr_review.py" schedule`：`settings.enabled`、`next_run`、`installed`（false 是系統排程沒設好，
   在設定頁按「重新設定」或再存一次設定）、`recent`（最近幾次的結果）。
2. `schedule/launchd.log`（長期狀態資料夾底下）：`schedule-run` 本身啟動失敗（例如 python 換了位置）時的輸出。
3. 紀錄的 `log`：那一次工具的完整輸出。
4. `launchctl print gui/$(id -u)/com.claude.forge.pr-review.prerun`：launchd 有沒有載入、上次的結束碼。

背景執行的環境和終端機不同（PATH、登入、SSH agent、鑰匙圈、proxy、VPN），所以設定好之後按一次「現在試跑一次」確認。
Codex 的沙盒可能擋住讀鑰匙圈（pr-review 從鑰匙圈讀 Gitea 的 token），遇到時改用另一個工具，或把 token 改存在檔案（見「連接 Gitea」）。

## 和桌面版排程的關係

使用者可能已經有一個桌面版的排程工作 `pr-review-prerun`，兩邊都開會跑兩次。設定頁的排程開著時（`prepare`／`serve` 輸出的
`schedule_on` 是 true），Claude 看到環境裡有同名、啟用中的排程工作，就停用它並用一句話告訴使用者。
想繼續用桌面版排程的人，設定頁的排程不開就好，照原本的方式用說的（`SKILL.md` 的「建立、修改、停用排程」）。

## 其他系統

第一版只做 macOS。其他系統的設定頁寫明還不支援，請使用者用自己的排程工具執行 `/pr-review prerun`；
專案清單、範圍與上限照樣有效。之後要加 Linux（systemd user timer）或 Windows（工作排程器），
在 `pr_schedule.py` 加一組 `install`／`uninstall`／`needs_repair`，`supported()` 跟著改，`schedule-run` 不用動。
