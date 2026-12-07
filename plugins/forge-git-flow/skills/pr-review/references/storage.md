# 暫存與自動清理（pr-review）

`SKILL.md` 的「暫存與自動清理」只留要照做的規則；這份是完整的規則、指令與使用者說法對照。

`prepare` 會在 `<repo>/.ai-artifacts/pr-review/` 底下放這個 PR 那一版的完整檔案（worktree，大的專案一個約 0.4 GB）。
這些都能重建（每一輪的 commit 有私有 ref 留住，不用連網），所以會自動清，**不用問使用者**；有清的時候照 Step 6 第 7 點說一句。

| 情況 | 動作 | 預設 | 可選 |
|---|---|---|---|
| PR 已合併或關閉 | 移除整份暫存（worktree、chunks、頁面） | 知道之後 3 天 | 1、3、7、14 天、不自動清 |
| PR 還開著但很久沒開 | 只移除 worktree | 14 天沒開 | 7、14、30 天、不自動清 |
| 一個專案的 worktree 太多 | 從最久沒開的開始移除 worktree | 最多留 5 個 | 3、5、10、不限 |

- 什麼時候清：`prepare` 結束、`serve` 開頁面、`prerun-plan` 排好之後。前兩個只清目前的專案，`prerun-plan` 清所有用過的專案。
- 不會動：長期狀態（輪次、分析、待送出的留言、問 AI 的問答）、私有 ref、review 服務還在跑的 PR、一小時內剛準備好的 PR、這一次預跑要分析的 PR，
  以及使用者 repo 裡 pr-review 以外的 worktree。
- 「已合併或關閉」從已經讀到的資料知道（`prepare`、review 頁面、`pending`／`prerun-plan` 的開著的清單），不另外發請求；「多久沒開」看 `prepare`、`serve` 與頁面最後一次被使用的時間。
- 被清掉的 PR 再開時，`serve` 與問 AI 會自動重建 worktree。

**不建立完整檔案**：每個專案可以設定成不建立 worktree（預設建立）。幾乎不佔空間，但有三個代價，使用者要這樣設時先照實說一次：
1. AI 審查只能一個檔一個檔取出來讀，容易漏看「誰呼叫了它」。
2. 問 AI 只附 diff，沒有完整檔案，也沒有「名稱在別處的用處」。
3. 問 AI 的 `@` 只能標這個 PR 改到的檔案。

設成不建立之後，那個專案既有的 worktree 在下一次清理時移除；review 頁面最上方會固定一行說明。

```bash
python3 "$SKILL_DIR/scripts/pr_review.py" storage                       # 這個專案的暫存佔多少、每個 PR 照規則會怎麼處理（不連網、不改任何檔）
python3 "$SKILL_DIR/scripts/pr_review.py" storage --clean               # 現在照規則清一次（設定關掉自動清理時也會清）
python3 "$SKILL_DIR/scripts/pr_review.py" storage --closed-days 7       # 已合併或關閉的 PR 保留 7 天；none 是不自動清
python3 "$SKILL_DIR/scripts/pr_review.py" storage --idle-days 30        # 還開著的 PR 30 天沒開才移除完整檔案；none 是不自動清
python3 "$SKILL_DIR/scripts/pr_review.py" storage --max-worktrees 10    # 一個專案最多留 10 個 PR 的完整檔案；none 是不限
python3 "$SKILL_DIR/scripts/pr_review.py" storage --auto off            # 不要順手清（只有說「清理」才清）；on 是恢復
python3 "$SKILL_DIR/scripts/pr_review.py" storage --worktree off        # 這個專案不要建立完整檔案；on 是恢復
```

| 使用者說 | 做法 |
|---|---|
| 「清理 pr-review 的暫存」「暫存清一下」 | `storage --clean`，用一句白話轉述 `cleanup.summary`（是 null 就說「照目前的規則沒有要清的」） |
| 「暫存佔多少」 | `storage`，回報 `total_bytes`、有幾個 PR 有完整檔案（`worktrees`），以及 `would_free_bytes`（現在清會釋出多少） |
| 「暫存保留改成 7 天」「已合併的 PR 暫存留久一點」 | `storage --closed-days 7`（使用者沒說幾天時問他，可選 1、3、7、14 天或不自動清） |
| 「這個專案不要建立完整檔案」 | 先用一句話說上面三個代價，再 `storage --worktree off` |
| 「不要自動清」 | `storage --auto off` |

`storage` 也會在 review 頁面右上角「設定」的「暫存空間」分頁看得到、改得到；指令的輸出有 `settings`（目前的規則）、`worktree`（這個專案建不建立）、
`pulls`（每個 PR 的 `number`、`used_at`、`closed_at`、`bytes`、`action`：`all` 整份清掉／`worktree` 只移除完整檔案／null 留著、`protected`：`serving` 頁面開著／`recent` 剛準備好）。
