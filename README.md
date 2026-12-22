# moodle-mcp

讓 Claude 透過遠端 MCP(streamable HTTP)**唯讀**存取成大 Moodle 的課程、講義、作業與行事曆。

每個人用**自己的** Moodle 金鑰、部署在**自己的** Render 上,資料不會經過別人的伺服器。

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/edwardhuang556/moodle-mcp)

> ⚠️ 這不是成大官方工具。Moodle 金鑰等同你的帳號存取權,請自己保管好;使用前請自行確認符合學校規範。作者不對使用結果負責。

## 快速部署(約 10 分鐘)

需要:GitHub 帳號、[Render](https://render.com) 帳號(免費方案即可)、[cron-job.org](https://cron-job.org) 帳號(免費)。

1. 先準備兩個值:
   - `MOODLE_TOKEN`:你自己的 Moodle 金鑰(Moodle → 偏好設定 → 安全性金鑰 → 「Moodle mobile web service」)。
   - `MCP_SECRET`:自己產生的一串隨機字串,**至少 32 字元**,只用英文字母、數字、`-`、`_`(說明見下方)。
2. 按上面的 **Deploy to Render**,登入 Render 後依指示建立服務,出現環境變數欄位時填入上面兩個值。
   > 顯示「沒有權限在這個 workspace 部署」?代表目前選到的 workspace 不是你自己的。到 [Render Dashboard](https://dashboard.render.com) 左上角選單按 **+ New Workspace** 建一個(選免費的 Hobby)並切換過去,再回來重新按一次 Deploy to Render。
3. 等 Render 顯示 **Live**,複製服務頁面上方的網址(像 `https://moodle-mcp-xxxx.onrender.com`)。
4. 在這個網址後面接上 `/mcp/` 和你的 `MCP_SECRET`,就是要貼到 Claude 的網址:

   ```text
   https://moodle-mcp-xxxx.onrender.com/mcp/你的MCP_SECRET
   └────── Render 給你的網址 ──────┘└ 固定 ┘└ 你自己產生的 ┘
   ```

5. 在 Claude 的「設定 → 連接器 → 新增自訂連接器」貼上**第 4 步的網址**,然後問 Claude「列出我的 Moodle 課程」,看到自己的課就代表連線成功。
6. **設定 cron-job.org 定時戳(免費方案必做)**,步驟見下方[避免休眠](#避免休眠)。沒做的話,服務閒置約 15 分鐘就會休眠,之後 Claude 會連不上。

**哪個網址用在哪裡?**

| 網址 | 用途 |
|---|---|
| `https://moodle-mcp-xxxx.onrender.com/mcp/你的MCP_SECRET` | ✅ **貼到 Claude 的只有這個**。等同密碼,不要分享 |
| `https://moodle-mcp-xxxx.onrender.com/health` | 用瀏覽器測試有沒有活著(空白頁 = 正常),也給 cron-job.org 用 |
| `https://moodle-mcp-xxxx.onrender.com` | 只是拿來拼上面兩個;直接打開會顯示 Not Found,這是正常的 |
| `https://dashboard.render.com/...` | Render 後台,不要貼到 Claude |

連不上時先檢查:有沒有漏掉 `/mcp/`、`MCP_SECRET` 前後有沒有多空格、是不是和 Render 裡填的一模一樣。如果是「之前能用、隔一陣子就連不上」,多半是服務休眠了:先用瀏覽器打開 `/health` 等它載入完再試,並確認 cron-job.org 有在跑。

### 更新到新版

用按鈕部署的服務**不會**自動更新。想更新時,到 Render 的服務頁面按 **Manual Deploy → Deploy latest commit**。

### MCP_SECRET 是什麼?

它是**藏在網址裡的密碼**。這個伺服器放在公開網路上,任何人都連得到;只有網址最後那段跟 `MCP_SECRET` 完全一樣,才會回應,其他路徑一律 404。所以:

- 它不是 Moodle 給的,是你**自己隨便產生**的長亂碼,越長越難猜。
- 知道完整連接器網址的人,就能用你的身分讀你的 Moodle,**不要分享出去**。外洩就換一個新的(見最下方)。

產生方式(任選一種):

- 用密碼管理器(1Password、Bitwarden、iCloud 鑰匙圈)產生 40 字元、不含符號的密碼。
- 終端機:`python3 -c "import secrets; print(secrets.token_urlsafe(32))"` 或 `openssl rand -hex 32`。

### 避免休眠

Render 免費方案閒置約 15 分鐘會休眠,喚醒要 30–60 秒,Claude 的呼叫往往等不到它醒來就失敗。所以**用免費方案時這一步是必要的**(付費方案不會休眠,可跳過):用免費的定時服務每 10 分鐘戳一次 `/health`,讓它保持清醒。

1. 到 [cron-job.org](https://cron-job.org) 註冊帳號。
2. **Create cronjob**:
   - URL:`https://<你的網址>.onrender.com/health`(**不要**填 `/mcp/...` 那個網址,免得把 secret 交給第三方)
   - Execution schedule:Every 10 minutes
3. 存檔,之後在 History 看到回應 200 就成功了。

> 注意:Render 免費方案每月共有 750 小時,一個服務全天候開著約 744 小時;如果你還有其他免費服務也一直醒著,時數可能不夠用。


## Tools

| Tool | 說明 | 使用的 wsfunction |
|---|---|---|
| `list_courses()` | 列出課程與 course_id,分本學期/過去學期(依課程起訖日自動判斷,結束後保留 30 天)。`list_assignments`、`announcements`、`attendance`、`find_materials` 預設只查本學期 | `core_webservice_get_site_info`、`core_enrol_get_users_courses` |
| `list_materials(course_id)` | 依章節列出模組與檔案(大小、日期)。檔案用短路徑表示(如 `2184562/0/HW1.pdf`),可直接給 `read_file` / `view_page`,完整網址也接受 | `core_course_get_contents` |
| `find_materials(query="", days=None, course_id=None)` | 跨課程找教材與公告附件:用關鍵字比對章節、活動、公告標題與檔案名稱(不含內文),或列出最近 N 天新增/修改的檔案;單次最多 40 筆。日期是檔案日期,早就上傳、最近才公開的檔案不會算進「最近」 | `core_course_get_contents`、`mod_forum_get_forums_by_courses`、`mod_forum_get_forum_discussions` |
| `read_file(file_url, page=1, pages=None)` | 下載 PDF / PPTX / PPSX / DOCX 轉文字,每段約 15000 字元(在頁與頁之間切段,並標示涵蓋頁碼);給 `pages`(如 `"12-15"`)則只回傳那幾頁。開頭列出哪些頁有圖片/圖表、手寫內容(文字抽不到或只有 OCR 亂碼),以及**文字可能有誤**的頁(數學字型缺 ToUnicode 造成 `½MR²`→`" # 𝑀𝑅#`、中文字型對照壞掉變成罕見字元亂碼、MathType/方程式編輯器的公式);PDF 文字依座標重組成行(零散片段合併、左右兩欄分開輸出),該頁也會標 `[⚠️ 本頁文字可能有誤…]`;掃描檔會提示改用 `view_page`;PPTX/PPSX 含表格與群組文字;文字 LRU 快取約 50MB | (pluginfile 下載) |
| `view_page(file_url, pages="1")` | 以圖片看檔案,`pages` 可給 `"3"`、`"3-5"`、`"2,4,7"`,一次最多 5 頁。PDF 會先裁掉白邊再渲染成 JPEG(長邊 1280px,約 1.2–1.6k tokens/頁;圖表、公式、手寫、掃描檔都看得到);PPTX/PPSX 回傳投影片內嵌圖片(單次最多 8 張,透明背景轉白底);png/jpg 等圖片檔直接回傳。原始檔暫存在磁碟(LRU 約 400MB,單檔上限 200MB),不占記憶體 | (pluginfile 下載) |
| `list_assignments(course_id=None, include_done=False)` | 作業、截止時間(Asia/Taipei)與已交/未交;預設省略已交且已截止的 | `mod_assign_get_assignments`、`mod_assign_get_submission_status` |
| `get_assignment(assign_id)` | 作業題目:說明文字(保留連結)、題目附件、內嵌檔案;Moodle 4.x 另含繳交時說明;以及我的繳交狀態(是否已交、繳交時間、遲交、評分狀態、分數、老師回饋)。附件可直接用 `read_file` / `view_page` 讀 | `mod_assign_get_assignments`、`mod_assign_get_submission_status` |
| `grades(course_id=None)` | 不給 course_id:每門課(含過去學期)目前總成績;給 course_id:每個成績項目的分數/滿分、百分比、權重、老師回饋 | `gradereport_overview_get_course_grades`、`gradereport_user_get_grade_items` |
| `announcements(course_id=None, limit=10, discussion_id=None)` | 公告區最新討論串(標題、發文者、時間、內文、附件);超過 2000 字會截斷,給 `discussion_id` 讀全文與回覆 | `mod_forum_get_forums_by_courses`、`mod_forum_get_forum_discussions`、`mod_forum_get_forum_discussion_posts` |
| `attendance()` | 本學期每門課「點名」頁面的連結(可做成手機捷徑)。點名外掛的 web service 只對老師開放今日場次,學生查不到,所以不提供出缺席狀態 | `core_course_get_contents` |
| `upcoming_events(days=14)` | 未來 N 天的待辦事件(例如作業截止)。寫在公告裡的考試日期不會出現,要查 `announcements` | `core_calendar_get_action_events_by_timesort` |

## 換學期與已知限制

- 換學期不用改設定:本學期課程依起訖日自動判斷。過去學期的課給 `course_id` 仍可查。
- Moodle 金鑰可能有期限(看安全性金鑰頁面);失效時工具會提示更新 `MOODLE_TOKEN`。
- 不支援轉文字的格式:xlsx、md、程式碼等,會回傳檔案連結。DOCX 裡的圖片看不到。
- 超大檔案(100MB 以上)第一次讀可能要 20 秒以上;若顯示「還在下載中」,再呼叫一次即可。
- 搜尋只比對名稱,不搜檔案內文;查不到點名出缺席狀態。

## 安全設計

- `MOODLE_TOKEN`、`MCP_SECRET` 只從環境變數(或本機 `.env`)讀取,不寫在程式碼裡,`.env` 已被 `.gitignore` 排除。
- MCP endpoint 是 `/mcp/<MCP_SECRET>`;另外只有 `/health`(回 200、空內容),其他路徑一律 404。
- 關閉 access log、把 httpx 的 log 調到 WARNING,避免 secret 或 token 出現在 log。
- 呼叫 Moodle REST 用 POST,token 不會出現在 URL(下載檔案時 Moodle 規定要放在 URL,只走 HTTPS 且不寫入 log);所有錯誤訊息回傳前會遮蔽 token 與 secret。
- 連 Moodle 時連線逾時 8 秒、自動重試 2 次(只重試「還沒連上」的情況,請求不會重送)。
- `read_file` / `view_page` 只接受 `https://moodle.ncku.edu.tw/` 的 pluginfile 網址(或對應的短路徑),不跟隨轉址。
- wsfunction 有白名單,只允許上表的唯讀 function。

## 本機執行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env      # 填入 MOODLE_TOKEN 與 MCP_SECRET
.venv/bin/python test_moodle.py   # 檢查各 wsfunction 是否可用
.venv/bin/python server.py        # http://localhost:8000/mcp/<MCP_SECRET>
```

產生 secret:`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`

MOODLE_TOKEN 取得方式:Moodle → 偏好設定 → 安全性金鑰 → 「Moodle mobile web service」。

## Token 外洩時

1. Moodle → 偏好設定 → 安全性金鑰 → 對該金鑰按「歸零」。
2. 把新的 token 更新到 Render 的環境變數(Render 會自動重新部署)。
3. 如果是 `MCP_SECRET` 外洩:產生新的,更新 Render 環境變數,並在 claude.ai 更新連接器 URL。

## License

[MIT](LICENSE)
