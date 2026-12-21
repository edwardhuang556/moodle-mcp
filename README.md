# moodle-mcp

讓 Claude 透過遠端 MCP(streamable HTTP)**唯讀**存取成大 Moodle 的課程、講義、作業與行事曆。

每個人用**自己的** Moodle 金鑰、部署在**自己的** Render 上,資料不會經過別人的伺服器。

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/edwardhuang556/moodle-mcp)

> ⚠️ 這不是成大官方工具。Moodle 金鑰等同你的帳號存取權,請自己保管好;使用前請自行確認符合學校規範。作者不對使用結果負責。

## 快速部署(約 5 分鐘)

需要:GitHub 帳號、[Render](https://render.com) 帳號(免費方案即可)。

1. 先準備兩個值:
   - `MOODLE_TOKEN`:你自己的 Moodle 金鑰(Moodle → 偏好設定 → 安全性金鑰 → 「Moodle mobile web service」)。
   - `MCP_SECRET`:自己產生的一串隨機字串,**至少 32 字元**,只用英文字母、數字、`-`、`_`(說明見下方)。
2. 按上面的 **Deploy to Render**,登入 Render 後依指示建立服務,出現環境變數欄位時填入上面兩個值。`ATTENDANCE_TOKEN`(點名,選用)可以留空,一樣在安全性金鑰頁面找得到。
   > ⚠️ 已知問題:`attendance()` 目前測試時還抓不到今天的點名場次與出缺席狀態,原因尚未查明;各課程點名頁面的連結可以正常取得。
3. 部署完成後,在 Render 服務頁面左上方會看到網址,例如 `https://moodle-mcp-xxxx.onrender.com`。打開 `https://.../health` 看到空白頁(沒有錯誤)就代表成功。
4. 在 Claude 新增自訂連接器,URL 填:`https://<你的網址>.onrender.com/mcp/<MCP_SECRET>`。

### MCP_SECRET 是什麼?

它是**藏在網址裡的密碼**。這個伺服器放在公開網路上,任何人都連得到;只有網址最後那段跟 `MCP_SECRET` 完全一樣,才會回應,其他路徑一律 404。所以:

- 它不是 Moodle 給的,是你**自己隨便產生**的長亂碼,越長越難猜。
- 知道完整連接器網址的人,就能用你的身分讀你的 Moodle,**不要分享出去**。外洩就換一個新的(見最下方)。

產生方式(任選一種):

- 用密碼管理器(1Password、Bitwarden、iCloud 鑰匙圈)產生 40 字元、不含符號的密碼。
- 終端機:`python3 -c "import secrets; print(secrets.token_urlsafe(32))"` 或 `openssl rand -hex 32`。

### 避免休眠:用 cron-job.org 定時戳(選用)

Render 免費方案閒置約 15 分鐘會休眠,下一次呼叫要等 30–60 秒才醒,Claude 有可能因此逾時。可以用免費的定時服務每 10 分鐘戳一次 `/health` 讓它保持清醒:

1. 到 [cron-job.org](https://cron-job.org) 註冊帳號。
2. **Create cronjob**:
   - URL:`https://<你的網址>.onrender.com/health`(**不要**填 `/mcp/...` 那個網址,免得把 secret 交給第三方)
   - Execution schedule:Every 10 minutes
3. 存檔,之後在 History 看到回應 200 就成功了。

> 注意:Render 免費方案每月共有 750 小時,一個服務全天候開著約 744 小時;如果你還有其他免費服務也一直醒著,時數可能不夠用。


## Tools

| Tool | 說明 | 使用的 wsfunction |
|---|---|---|
| `list_courses()` | 列出修課清單與 course_id | `core_webservice_get_site_info`、`core_enrol_get_users_courses` |
| `list_materials(course_id)` | 依章節列出模組與檔案(檔名、大小、日期、網址)。網址是精簡可讀版(去掉 `/webservice`、`?forcedownload=1`、百分比編碼),可直接給 `read_file` / `view_page`;名稱裡的 `&amp;` 等 HTML 實體會解碼 | `core_course_get_contents` |
| `read_file(file_url, page=1, pages=None)` | 下載 PDF / PPTX / PPSX / DOCX 轉文字,每段約 15000 字元(在頁與頁之間切段,並標示涵蓋頁碼);給 `pages`(如 `"12-15"`)則只回傳那幾頁。開頭列出哪些頁有圖片/圖表、手寫內容(文字抽不到或只有 OCR 亂碼),以及**文字可能有誤**的頁(數學字型缺 ToUnicode 造成 `½MR²`→`" # 𝑀𝑅#`、中文字型對照壞掉變成罕見字元亂碼、MathType/方程式編輯器的公式);PDF 文字依座標重組成行(零散片段合併、左右兩欄分開輸出),該頁也會標 `[⚠️ 本頁文字可能有誤…]`;掃描檔會提示改用 `view_page`;記憶體 LRU 快取約 50MB | (pluginfile 下載) |
| `view_page(file_url, pages="1")` | 以圖片看檔案,`pages` 可給 `"3"`、`"3-5"`、`"2,4,7"`,一次最多 5 頁。PDF 會先裁掉白邊再渲染成 JPEG(長邊 1280px,約 1.2–1.6k tokens/頁;圖表、公式、手寫、掃描檔都看得到);PPTX/PPSX 回傳投影片內嵌圖片(單次最多 8 張,透明背景轉白底);png/jpg 等圖片檔直接回傳。原始檔另有約 80MB LRU 快取 | (pluginfile 下載) |
| `list_assignments(course_id=None)` | 作業、截止時間(Asia/Taipei)與已交/未交 | `mod_assign_get_assignments`、`mod_assign_get_submission_status` |
| `get_assignment(assign_id)` | 作業題目:說明文字(保留連結)、題目附件、內嵌檔案;Moodle 4.x 另含繳交時說明;以及我的繳交狀態(是否已交、繳交時間、遲交、評分狀態、分數、老師回饋)。附件可直接用 `read_file` / `view_page` 讀 | `mod_assign_get_assignments`、`mod_assign_get_submission_status` |
| `grades(course_id=None)` | 不給 course_id:每門課目前總成績;給 course_id:每個成績項目的分數/滿分、百分比、權重、老師回饋 | `gradereport_overview_get_course_grades`、`gradereport_user_get_grade_items` |
| `announcements(course_id=None, limit=10)` | 公告區最新討論串(標題、發文者、時間、內文) | `mod_forum_get_forums_by_courses`、`mod_forum_get_forum_discussions` |
| `attendance()` | 今天有點名的場次、老師是否已點名、我自己的出缺席狀態(需另設 `ATTENDANCE_TOKEN`),以及每門課「點名」頁面的直接連結(可做成手機捷徑) | `mod_attendance_get_courses_with_today_sessions`、`mod_attendance_get_session`、`core_course_get_contents` |
| `upcoming_events(days=14)` | 未來 N 天的待辦事件 | `core_calendar_get_action_events_by_timesort` |

## 安全設計

- `MOODLE_TOKEN`、`MCP_SECRET` 只從環境變數(或本機 `.env`)讀取,不寫在程式碼裡,`.env` 已被 `.gitignore` 排除。
- MCP endpoint 是 `/mcp/<MCP_SECRET>`;另外只有 `/health`(回 200、空內容),其他路徑一律 404。
- 關閉 access log、把 httpx 的 log 調到 WARNING,避免 secret 或 token 出現在 log。
- 呼叫 Moodle REST 用 POST,token 不會出現在 URL;所有錯誤訊息回傳前會遮蔽 token 與 secret。
- 連 Moodle 時連線逾時 8 秒、自動重試 2 次(只重試「還沒連上」的情況,請求不會重送)。
- `read_file` / `view_page` 只接受 `https://moodle.ncku.edu.tw/` 的 pluginfile 網址,不跟隨轉址。
- wsfunction 有白名單,只允許上表的唯讀 function。
- `ATTENDANCE_TOKEN`(點名 web service 金鑰,選用)有自己獨立的白名單,只能呼叫兩個讀取 function;這個 service 本身含有 `mod_attendance_update_user_status` 等寫入 function,程式不會、也不能呼叫。`get_session` 可能回傳全班資料,程式只取出自己的那一筆。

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
3. `ATTENDANCE_TOKEN` 外洩時同樣到安全性金鑰頁面,對點名服務那把金鑰按「歸零」並更新 Render。
4. 如果是 `MCP_SECRET` 外洩:產生新的,更新 Render 環境變數,並在 claude.ai 更新連接器 URL。

## License

[MIT](LICENSE)
