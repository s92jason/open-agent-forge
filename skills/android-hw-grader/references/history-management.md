# 審核過的作業：狀態、清理、歷史分析、重評

> 使用者標記結果、要清理、問統計、或更新了評分標準時讀這份文件。
> 腳本是 `scripts/history_manager.py`；清理與重評的門檻用 `submission_manager.py settings` 看與改。

## 狀態（`mark`）

| 狀態 | 意思 |
|---|---|
| `pending` | 待決定（還沒標記過的都是） |
| `interview` | 進面試 |
| `hired` | 錄取 |
| `rejected` | 未錄取 |

使用者用一句話講時（「alice 那份進面試了」「bob 沒錄取」「carol 錄取了」）：

1. `submission_manager.py list`，找 id 或網址含那個名字的作業。
2. 只對到一份 → 直接標記，一行回報「已把 〈id〉 標成面試」。對到好幾份或對不到 → 列出來請他選。
3. `python3 "$SKILL_DIR/scripts/history_manager.py" mark <id> <interview|hired|rejected|pending>`

面試與錄取的作業是**參考樣本**：之後評同一題時拿來對齊輕重、換標準時拿來重評。

## 清理（`cleanup`）

```bash
python3 "$SKILL_DIR/scripts/history_manager.py" cleanup
```

只列建議，不刪任何東西。分三類：

| 欄位 | 是什麼 |
|---|---|
| `suggest_delete` | 建議刪：未錄取的（過了 `rejected_retention_days`）；或待決定、分數低於 `cleanup_score_threshold`、評完超過 `pending_days` 天的 |
| `keep_as_reference` | 留作參考：面試與錄取的 |
| `remind_to_mark` | 提醒去標記：待決定超過 `pending_days` 天的（不是建議刪） |

每一筆附 `reason`、會不會刪資料夾（`folder_will_be_deleted`、`folder_note`）與報告份數（`reports`）。

給使用者看的寫法：

```
建議清掉 2 份：
| 作業 | 題目 | 分數 | 原因 | 會刪掉 |
|------|------|------|------|--------|
| bob__tw-stock | tw-stock | 48 | 未錄取 | 作業資料夾 /…/bob__tw-stock、報告 2 份 |
| dave__tw-stock | tw-stock | 52 | 待決定，52 分低於 60 分，評完已 41 天 | 只刪紀錄（資料夾不在作業資料夾底下，不刪） |

要清掉哪幾份？（例如「都清」「只清 bob」）清掉之後會留一張不含身分的成績卡，給之後的統計與相似比對用。
```

另外各一行帶過：留作參考的有幾份、該去標記的有哪幾份。

使用者確認後才清，**只清他點名的**（「都清」= 這次列出的 `suggest_delete` 全部，逐一列在指令上）：

```bash
python3 "$SKILL_DIR/scripts/history_manager.py" cleanup --apply <id> <id>
```

- 面試或錄取的要另外加 `--include-reference`，而且要**再確認一次**：「〈id〉 是〈面試／錄取〉的參考樣本，清掉之後重評時就少一份比較對象。確定要清嗎？(y/n)」
- 結果逐筆回報：資料夾刪了沒（沒刪就轉告 `folder_note`）、留了成績卡沒、紀錄刪了沒。`done` 是 false 的轉告原因。
- 刪資料夾不可復原：腳本只刪「設定的作業資料夾底下、那筆紀錄自己的資料夾」，其他情況只清紀錄。

### 成績卡

清掉之後留在 `scorecards/` 的只有：題目、評分標準指紋、評分月份、分數、各面向扣分、命中的規則與輕重、
AI 使用跡象等級、狀態、程式碼指紋。沒有網址、名字、資料夾、commit、報告。設定 `keep_scorecard` 是 no 時不留。

## 歷史分析（`insights`）

```bash
python3 "$SKILL_DIR/scripts/history_manager.py" insights [--assignment <題目>]
```

資料來源：每份紀錄的最後一次評分，加上成績卡。每一項都有樣本數 `n`。

| 項目 | 欄位 |
|---|---|
| 份數與來源 | `n`、`sources`（還在的紀錄／成績卡） |
| 分數分布 | `scores`：最低、中位數、最高、各分段份數 |
| 各狀態份數 | `status.counts` |
| 規則命中 | `rules`：最常被扣的（`most_deducted`）、人人都中的（`always_hit`）、沒人中過的（`never_hit`）——只算用規則表評過的 |
| AI 使用跡象 | `ai_levels`：各等級份數、每月的趨勢 |
| 評分標準各版本 | `rubric_versions`：每版幾份、平均分、哪一版是現在的 |

報告數字的規則：

- **每個數字都帶樣本數**：「12 份裡有 9 份被扣 ARCH-1」，不要只寫「75%」。
- **不替數字下因果結論**。不要說「被扣 ARCH-1 的人比較容易不錄取」——每題十幾份時這沒有統計意義。
- 人人都中的規則：可能是題目本身的陷阱，或規則太嚴；沒人中過的：可能沒人犯，或審查時漏看。兩種解讀都講，讓使用者判斷。
- 不同版本的標準評出來的分數不能直接比，混在一起時提醒一句。

## 標準換版後重評參考樣本（`drift`）

題目或共用標準更新之後（`update`、`standard`、討論迴圈的選項 [2]），跑：

```bash
python3 "$SKILL_DIR/scripts/history_manager.py" drift --assignment <題目>
```

`needs_recheck_count` 大於 0 時問一次（重評很花時間，使用者同意才做）：

```
有 2 份參考樣本是用舊標準評的。要用新標準重評，看分數差多少嗎？(y/n)
```

同意 → 對每一份 `needs_recheck` 的樣本照評分流程的 Step 1～8 重跑一次（含驗證、`score`），
最後用 `record --drift-check` 記錄（不會改到原本的評分）：

```bash
python3 "$SKILL_DIR/scripts/submission_manager.py" record "<id>" --assignment <題目> --drift-check --report - <<'REPORT_EOF'
<完整報告>
REPORT_EOF
```

回傳的 `drift` 有新舊分數、差距（`delta`）、多中與少中的規則（`rules_added`、`rules_removed`、`level_changed`）。
`alert` 是 true（差距達到 `drift_alert_points`）時特別提出：

```
⚠️ 用新標準重評，carol__tw-stock 從 78 分變成 66 分（差 12 分）：多中了 ARCH-2（重）。
這份是面試過的作業，請確認新標準是不是比你預期的嚴。
```

只是想看現況、不重評時，`drift` 的 `samples` 也列出過去重評的結果。

## 相似的作業（整份照抄）

`inspect` 的 `similar_submissions`：和其他紀錄（含已清掉、只剩成績卡的）比，
相同的 Kotlin／Java 檔至少 3 個、而且佔這份作業三成以上才列出。比的是去掉註解、空白、套件名稱之後的內容。

寫進報告時**只列事實**，不下「抄襲」的結論：大家都用 AI 做同一題時，結構相似是常態；這裡只抓幾乎原樣的複製。
寫法見 `output-format-template.md` 的「🔁 和其他作業相同的檔案」。

## 設定

`python3 "$SKILL_DIR/scripts/submission_manager.py" settings` 看目前的值；改的時候加對應的參數：

| 設定 | 參數 | 預設 | 意思 |
|---|---|---|---|
| `cleanup_score_threshold` | `--cleanup-score-threshold` | 60 | 低於這個分數才算「分數差」 |
| `pending_days` | `--pending-days` | 30 | 待決定放超過幾天要提醒；分數差的超過這麼多天就建議刪 |
| `rejected_retention_days` | `--rejected-retention-days` | 0 | 未錄取之後過幾天才建議刪（0 = 馬上） |
| `keep_scorecard` | `--keep-scorecard yes\|no` | yes | 清掉之後留不留去掉身分的成績卡 |
| `drift_alert_points` | `--drift-alert-points` | 5 | 參考樣本重評差幾分以上要提醒 |

使用者用一句話講（「未錄取的保留 90 天」「低於 50 分才算差」）就直接改，改完一行回報新的值。
