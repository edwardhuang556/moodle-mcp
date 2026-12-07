# moodle-mcp

讓 Claude 透過遠端 MCP(streamable HTTP)**唯讀**存取成大 Moodle 的課程、講義、作業與行事曆。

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

## 部署到 Render

1. 用這個 repo 建立 Web Service(Free),或使用 `render.yaml` Blueprint。
2. 在 Environment 設定 `MOODLE_TOKEN`、`MCP_SECRET`,選用 `ATTENDANCE_TOKEN`。
3. 在 claude.ai → 設定 → 連接器 → 新增自訂連接器,URL 填 `https://<服務名稱>.onrender.com/mcp/<MCP_SECRET>`。

## Token 外洩時

1. Moodle → 偏好設定 → 安全性金鑰 → 對該金鑰按「歸零」。
2. 把新的 token 更新到 Render 的環境變數(Render 會自動重新部署)。
3. `ATTENDANCE_TOKEN` 外洩時同樣到安全性金鑰頁面,對點名服務那把金鑰按「歸零」並更新 Render。
4. 如果是 `MCP_SECRET` 外洩:產生新的,更新 Render 環境變數,並在 claude.ai 更新連接器 URL。
