# kpop-fanbot

追蹤 K-pop 團體在 YouTube、Weverse、Instagram 的新內容，用 Claude 翻成繁體中文，推到 Telegram 頻道，並同步發到 Threads。

範例設定是 QWER（實際在跑的頻道：[t.me/qwer_whattf](https://t.me/qwer_whattf)）。換成別的團體只要改 `config.json`、`glossary.json` 和 `.env`。

分階段開通（第一階段 YouTube＋Weverse→TG；第二階段 IG＋Threads）要申請什麼、怎麼驗收：[docs/階段開通教學.md](docs/階段開通教學.md)。

## 功能

| 來源 | 抓什麼 | 需要的帳號 |
|---|---|---|
| YouTube | 官方頻道新影片／Shorts，翻標題 | 不用（RSS，失敗時改抓頻道頁面） |
| Weverse | 成員貼文（Artist 分頁）＋成員在自己貼文下的留言＋官方公告（Notice 分頁），翻全文 | 不用（網頁版 API 免登入） |
| Instagram | 官方＋成員帳號的新貼文，翻內文 | 自己的 IG 專業帳號＋FB 粉專＋Meta 開發者 app |

推播到：
- **Telegram 頻道**：純文字通知＋圖片相簿（最多 10 張）。成員留言用「回覆」掛在原貼文下面。
- **Threads**（選用）：同樣內容，圖片輪播最多 20 張；超過 500 字不截斷，切成多段，第 2 段起以「（續 n/N）」接在前一段的回覆；成員留言發成原 Threads 貼文的回覆，第一行加順序編號 `💬1`、`💬2`…（每篇貼文各自從 1 起算，依實際發出順序）。發文前先私訊你預覽，可加自己的評論（見「Threads 發文前審核」）。

推播範例：
```
QWER Hina 在 Instagram 發佈了新貼文！📷

（譯文）

#QWER #큐더블유이알
```

### 行為規則
- **第一次跑某個來源**：既有內容只記錄進 `data/state.db`，不推播。之後只推新的。
- **翻不出來**（`choice.py`）：韓文原樣吐回兩次（多半是暱稱、合成詞、角色名）不算失敗，改開 WebSearch 查（只走 Claude Code 訂閱），先傳完整內容（留言附所屬貼文原文／中文），再私訊 `TELEGRAM_ADMIN_CHAT_ID` 原文＋羅馬拼音＋查到的資料＋1～3 個候選（附根據，照發音寫的詞註明「（諧音：…）」）＋各選項最後會發出的頻道訊息（貼文／影片／直播）＋按鈕「候選 N／保留原文／自己打」。選完馬上推；沒選一直等，每 `CHOICE_REMIND_HOURS` 小時提醒。挑候選時的關鍵詞記進 DB 詞彙表（`glossary_learned`），同詞不再問。
- **翻譯失敗**（API 額度不足、錯誤、被拒、譯文截斷）：不推、下輪重試；同一則失敗 `TRANSLATE_MAX_ATTEMPTS` 次（預設 12，約 1 小時）就放棄；Claude 訂閱額度用完不計次數，等重置（直播統整也是）。開始失敗、放棄、恢復時私訊 `TELEGRAM_ADMIN_CHAT_ID`。
- 只有 emoji／符號的內容不送翻譯，直接推原文。
- 推播不加 AI 翻譯註記；Weverse 貼文不放原文連結，含影片時寫「（貼文含影片，請到 Weverse 觀看）」。IG 推 TG 直接附影片＋照片和貼文連結（影片抓不到或超過 50MB 改附縮圖＋「請到 Instagram 觀看」）；Threads 一律不放連結。YouTube 推播附影片連結。
- **推播失敗**（TG 掛掉）：不記 seen，下輪重試。Threads 失敗不影響 TG，最多重試 5 次。
- **Threads 一篇只有一個主題標籤**：只放第一個 hashtag，Threads 會把它轉成標籤、顯示時不帶 `#`。
- Weverse 成員留言：只檢查最近 7 天的成員貼文；成員在粉絲貼文下的留言抓不到（要登入）。原貼文沒推過（上線前既有、翻譯放棄）的留言不推、只記 seen；原貼文還在重試的留言等下一輪。成員留言一律彙整（使用者 2026-11-26 決定，成員自己留言、回成員、回粉絲都一樣）：新留言翻好先存 `comment_digest` 表、記 seen，同一篇貼文最後一則成員留言（依 Weverse 留言時間）之後安靜 `COMMENT_DIGEST_HOURS`（預設 0.75＝45 分鐘）小時，「留言」和「回粉絲」各發一則：TG 掛在原貼文推播底下、Threads 發成原貼文的回覆（各自編 💬N）（`wvc:digest:` 開頭，會員限定貼文不發 Threads）。內容：「成員 留言（n 則）」放成員自己直接留言和回成員，「成員 回粉絲（n 則）」放回粉絲；兩則都是每段之間空一行。留言那則每段 `▸ ` 開頭，回成員寫 `▸ 成員名：被回覆譯文`、下面接 `　↳ 回覆譯文`，只有一位成員時不重複寫成員名。回粉絲那則寫 `💬 粉絲：被回覆譯文`、下面每句 `成員名愛心：回覆譯文`（一律寫名字；愛心照 `config.json` 藝人層級的 `member_emoji`（成員名 → emoji），沒設的成員只寫名字）。回同一則留言的（不管幾位成員）同一段、被回覆那句只出現一次；回覆同一份彙整裡的留言就接在那段底下；多行留言第二行起縮排。超過上限（TG 4000、Threads 500）才切成多則，標題加「（i/N）」，第 2 則起接在前一則底下。之後才回覆已彙整過的留言，會進下一份彙整並引用原句。 community 設 `"comments": false` = 只推貼文、不抓留言。
- Weverse 官方公告：`weverse_communities[].notices` 設 `true` 才抓。列表只有標題，沒看過的才打 detail 抓內文和照片；會員限定公告跳過。標題「{團名} 官方在 Weverse 發佈了公告！📢」。
- Weverse 直播通知：`weverse_communities[].lives` 設 `true`。只推 TG 頻道（不發 Threads、不審核），每場一次：開播「🔴 {團名} 成員 正在 Weverse 直播！」＋翻譯標題＋縮圖＋連結；bot 看到時已結束就推「📺 直播已結束，可看回放」。
- 直播回放存檔（選用）：`.env` 設 `LIVE_ARCHIVE_DIR` 就在回放出來後用 yt-dlp 存影片＋韓／繁中字幕＋info.json（`live_archive.py`），存好私訊 admin。
- 直播統整（選用，`live_summary.py`）：回放存好後用 Claude Code（`claude -p`，要 `CLAUDE_CODE_OAUTH_TOKEN`）讀韓文字幕，在同資料夾寫 `<同檔名>.summary.json`（整場統整、話題段落、爆點的前因／爆點／後續時間＋原話直翻）和 `.summary.md`；Dockerfile 裝 ffmpeg 量音量找聲音峰值。`LIVE_SUMMARY=0` 關。
- 官方 YT 長片存檔（選用，`yt_archive.py`）：`config.json` 的 `youtube_channels` 標 `"archive": true`、`.env` 設 `YT_ARCHIVE_DIR`（docker-compose 要掛對應 volume）→ 新長片（Shorts、短於 `YT_ARCHIVE_MIN_SEC` 秒不做）存 1080p mp4＋韓文自動字幕 `.ko.srt`＋Claude Code 產 `.summary.json／.md`＋逐句直翻 `.zh_TW.srt` 外掛字幕，做完私訊 admin 兩則（整場統整＋大綱、爆點列表，`picks_msg.py`；直播統整做完也一樣）。首播／字幕還沒好隔 30 分鐘重試，48 小時放棄。另可設 `TR_PREP_DIR`（docker-compose 掛 volume）開 /tr 預處理：`TR_PREP_DIR/inbox/<videoId>_<時間>.txt` 放「連結<TAB>附註」就照同流程（附註附在私訊最後）做任何頻道的長片（目前只有 qwer-update 用）。
- 成員個人 YT 直播錄影（選用，`yt_live.py`）：`config.json` 的 `youtube_live_record` 列頻道（只錄影，不推頻道），`.env`／docker-compose 設 `YT_LIVE_DIR`（要掛對應 volume）→ 每輪查 `youtube.com/channel/<id>/live`，開播（canonical 變 `watch?v=` 且有 `"isLive":true`，預定直播不算）就背景 `yt-dlp --live-from-start` 從頭錄 1080p mp4＋info.json，開錄、錄好各私訊 admin。給不留回放的頻道用。有設 `YT_ARCHIVE_DIR` 的話錄好會排進 `yt_archive`（沿用已錄的 mp4）：回放還在就抓自動字幕做統整＋中文外掛字幕；回放沒了私訊「有錄到、沒做統整」。會員限定錄不了。容器重開會中斷錄影：還在播下一輪從頭重錄（最多 5 次），已下播私訊中斷，所以部署前先看 `yt_live` 表有沒有 `status='recording'`。`YT_LIVE=0` 關。
- 統整的口味回饋（`taste.py`）：有 `data/scores/video_toolkit.csv`（剪輯自評分數）時，整理成題材偏好接在統整 prompt 後面；沒有就不加。

### Threads 發文前審核
每篇貼文（不含留言回覆、續段）翻好後先私訊 `TELEGRAM_ADMIN_CHAT_ID` 預覽＋按鈕「✅ 發佈／✍️ 加評論／⏭ 略過」。預覽前先傳這篇的照片和影片（照原順序，10 個一組，預覽文字回覆在相簿下面；Weverse 影片用免登入的 `cvideo/playInfo` 拿 mp4，挑 45MB 內畫質最高的；影片只給審核看，Threads 仍只附圖；影片傳不了就只傳照片，都傳不了照樣送審並標「附不上」）。加評論 = 回覆 bot 的提示訊息，評論放在貼文最前面、接「——— 以下為翻譯 ———」分隔線再譯文（上限 = 500 − 本文 − 分隔線）；略過 = 這篇和它的續段、底下成員留言都不發 Threads；另有「✏️ 改寫全文」（bot 傳整篇草稿、點一下複製，回覆改好的全文就照你的版本發，超過 500 字自動切段接回覆）和快速切換「去標題／只發評論／拿掉分隔線」（可多選，按了打勾；只發評論 = 不附譯文和續段，要再按加評論）。按發佈、加評論、改寫送出後馬上跑一輪發出去，不等 `POLL_SECONDS`（2026-11-30）。`THREADS_REVIEW_HOURS`（預設 24）小時沒回自動發。`THREADS_REVIEW=0` 關閉。TG 頻道不受影響，照舊自動推。
審核靠 bot 在兩輪之間長輪詢 `getUpdates`：同一個 bot token 不能有第二個程式同時 `getUpdates`（會 `409 Conflict`），本機要用 bot 收訊息時先停遠端容器。
- 抓不到：IG 限時動態、IG 廣播頻道、成員在別人 IG 貼文下的留言（API 不提供）。

## IG 短影音排程（選用）
- 自己定好時間和文案，bot 時間到自動發 Reels 到自己的 IG 專業帳號（`META_IG_USER_ID`），發完私訊 `TELEGRAM_ADMIN_CHAT_ID`：IG 貼文連結（點進去按「分享」轉到 Threads，Threads 上才看得到是從你的 IG 分享的）＋你事先寫好的 Threads 文案（點一下複製）。
- 本機用 `ig_schedule.py` 管理（要 paramiko，連線沿用部署設定）：
  ```bash
  python ig_schedule.py add 影片.mp4 --at "2026-11-10 20:00" --caption-file ig.txt --threads-file threads.txt
  python ig_schedule.py list      # 排程和狀態（pending／posted／failed＋連結或錯誤）
  python ig_schedule.py rm <id>   # 取消
  ```
  影片推到遠端 `data/ig_schedule/`、排程寫在同目錄 `schedule.json`；`--at` 是本機時區；可加 `--cover-ms` 選封面（第幾毫秒）。有 ffprobe 會檢查長度（3 秒～15 分）和 9:16。
- bot 端 `ig_publish.py`：有排程快到就提早結束等待、準時發；resumable 上傳（影片不用公開網址）→ 等 IG 處理 → 發佈 → 抓連結。發成功刪掉 NAS 上的影片；失敗隔 10 分重試，`IG_MAX_ATTEMPTS`（預設 3）次後放棄並私訊。狀態在 `state.db` 的 `ig_scheduled`。
- 權限：token 要多一個 `instagram_content_publish`（重拿 user token 時一起勾，跑 `meta_setup.py` 換粉專 token 再部署）。沒有的話發佈會回 `(#10) Requires instagram_content_publish permission`。

## 架構

```
main.py              輪詢迴圈：抓來源 → 比對 seen → 翻譯 → 推 TG → 排 Threads 佇列
translate.py         Claude API 翻譯（標題／貼文兩種 prompt＋詞彙表）
notify.py            推播文字格式（TG／Threads 共用）＋ Telegram 推播
notify_threads.py    Threads API 發文（container → publish；token 自動 refresh）
review.py            Threads 發文前 TG 審核（按鈕、加評論、逾時自動發；長輪詢 getUpdates）
sources/youtube.py   YouTube RSS＋頻道頁面備援
sources/weverse.py   Weverse 網頁版 API：成員貼文、留言、官方公告（HMAC 簽章，key 失效會自動從 weverse.io 前端 JS 重抓）
sources/instagram.py IG Business Discovery
threads_setup.py     驗證／換長效 Threads token
meta_setup.py        換不會過期的 FB 粉專 token＋檢查 IG 帳號
deploy.py            SSH 推檔＋docker compose 部署
```

SQLite（`data/state.db`）表：`seen`（推過的內容）、`sources`（已初始化的來源）、`tg_messages`（貼文→TG message_id，留言回覆用）、`threads_queue`／`threads_posted`、`threads_review`（審核狀態）、`kv`（TG getUpdates offset）、`translate_fail`。

## 換成別的團體

1. 複製這個 repo（建議開 private repo，因為 `config.json` 會有你的設定）。
2. 改 `config.json`：
   - `name`：團名，會出現在推播開頭。
   - `hashtags`：推播最後的 hashtag，第一個也是 Threads 的主題標籤。
   - `threads_sources`：Threads 要轉發哪些平台（`youtube`／`weverse`／`instagram`），沒寫 = 全部；其他平台只推 TG，不發 Threads。成員留言算 weverse。會員限定貼文只推 TG（標「（會員限定）」），不發 Threads、不審核，底下成員留言也不發 Threads。
   - `youtube_channels[].id`：頻道 ID（`UC` 開頭）。打開頻道頁 → 檢視原始碼搜尋 `channelId`，或用 `https://www.youtube.com/@handle` 頁面的 `externalId`。小心同名的非官方頻道。
   - `youtube_channels[].author`（選用）：成員個人頻道填成員名，推播寫「{團名} {成員} 發佈了新影片！」；`youtube_channels[].threads`：`false` ＝這個頻道只推 TG，不發 Threads（也就不轉 FB）。
   - `youtube_live_record[]`（選用）：`id`、`label`；開播就錄影的頻道（例如成員個人頻道），見「成員個人 YT 直播錄影」。
   - `weverse_communities[].id`：社群 ID，用網址路徑查：
     `python -c "from sources import weverse; print(weverse.community_id('qwer'))"`（`weverse.io/qwer` 的 `qwer`）。
     `notices`：`true` = 也抓官方公告。
     `lives`：`true` = 也推成員直播通知（只推 TG）。
     留言格式：一律彙整成「成員 留言」「成員 回粉絲」各一則（見上面 Weverse 成員留言那段）。
   - `instagram_accounts[]`：`username`、`author`（推播顯示的名字）、`label`（log 用）。對方必須是專業／創作者帳號。
   - 不要的來源整段刪掉即可。
3. 改 `glossary.json`：團名、成員名、粉絲名的固定譯名（原文 → 譯名）。Weverse 貼文作者名會用 Weverse 官方名，不用另外設。成員韓文本名也要加（全名＋名字單獨，例：노유나、유나 → A-na）：粉絲留言常直接叫本名，沒設會原樣留韓文。
4. 照下面「設定」填 `.env`。
5. 先 `python main.py --dry-run` 看抓到什麼，再部署。

## 設定

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
```

### 1. Telegram（必要）
1. 找 [@BotFather](https://t.me/BotFather) `/newbot` 拿 token → `TELEGRAM_BOT_TOKEN`。
2. 開一個頻道，把 bot 加成管理員（要有發文權限）。
3. `TELEGRAM_CHAT_ID`：公開頻道可以填 `@頻道名`；私人頻道是 `-100` 開頭的數字（把頻道訊息轉給 [@userinfobot](https://t.me/userinfobot) 之類的 bot 查，或用 bot API `getUpdates`）。
4. `TELEGRAM_ADMIN_CHAT_ID`（建議）：你自己的個人 chat id，收系統警示和 Threads 發文審核。先私訊 bot 一句話，再開 `https://api.telegram.org/bot<TOKEN>/getUpdates` 看 `chat.id`。

### 2. Claude API（必要）
[console.anthropic.com](https://console.anthropic.com) 建 API key → `ANTHROPIC_API_KEY`，帳戶要有額度。

有 Claude 訂閱、不想花 API 費：電腦跑 `claude setup-token`，把 token 填 `.env` 的 `CLAUDE_CODE_OAUTH_TOKEN`，翻譯改在容器裡呼叫 Claude Code（`claude -p`，映像內建 CLI），用訂閱額度。這條失敗且有設 `ANTHROPIC_API_KEY` 時那一則退回 API（會計費）；沒設 key 就算翻譯失敗、下輪重試。token 約一年到期。`TRANSLATE_BACKEND=cli／api` 可強制。
模型 `claude-sonnet-5-5`（effort low）。估算：每則約 $0.001～0.01，一個團每月約 200 則 ≈ US$0.5～1.5。

### 3. Threads（選用）
1. [developers.facebook.com](https://developers.facebook.com) 建 app，使用案例選 **Threads API**，權限 `threads_basic`、`threads_content_publish`。
2. 應用程式角色 → 新增 **Threads 測試人員**，填你的 Threads 帳號。
3. 到 Threads app → 設定 → 帳號 → 網站權限 → **邀請**，接受邀請（沒接受會出現 `The user has not accepted the invite to test the app`）。
4. 在使用案例的設定頁產生 token → `THREADS_ACCESS_TOKEN`。短效 token 的話，同頁的 App Secret 填 `THREADS_APP_SECRET`，跑 `python threads_setup.py` 換成 60 天長效。
5. 之後 bot 會把 token 存在 `data/threads_token.json`，每 7 天自動 refresh。**換 token 時要刪掉這個檔**再部署。

### 4. Instagram（選用）
Business Discovery 只能用「自己的 IG 專業帳號」去查別人的專業帳號：
1. 你的 IG 切成 **專業帳號**（創作者或商家）。
2. 建一個 **Facebook 粉絲專頁**，粉專設定 → 已連結的帳號 → 連結這個 IG。
3. Meta 開發者 app（可以跟 Threads 同一個）→ 新增使用案例，選 Instagram 相關、**透過 Facebook 登入** 的那個。
4. 工具 → **Graph API 測試工具** → 選 app → 取得使用者存取權杖，勾：
   `pages_show_list`、`pages_read_engagement`、`instagram_basic`、`instagram_manage_insights`（要排程發 IG 短影音再加 `instagram_content_publish`）（少這個會回 `#10 Application does not have permission`）。
   登入時要勾選你的粉專和 IG。如果之前授權過、沒出現選擇畫面：Facebook 設定 → 商業整合 → 移除 app 後重來。
5. 填 `.env`：`META_USER_TOKEN`＝剛拿到的 token，`META_APP_SECRET`＝應用程式設定 → 基本資料 → 應用程式密鑰。
6. `python meta_setup.py`：換長效 token → 取 **不會過期的粉專 token**，寫回 `.env` 的 `META_PAGE_TOKEN`、`META_IG_USER_ID`，並檢查 `config.json` 的 IG 帳號都查得到。
   新版粉專不會出現在 `me/accounts`，腳本會改用 token 授權範圍裡的粉專 id。
7. 限流：開發模式 app 額度很小，而且 Business Discovery 巢狀查詢最先吃光的是「處理時間」（回應 header `x-app-usage` 的 `total_time`），不是呼叫次數。所以 IG 每 `IG_POLL_SECONDS`（預設 900 秒）才抓一次、每帳號只抓最近 5 則；用量任一項 ≥80% 或被回 `#4 Application request limit reached` 就自動跳過 IG，15 分鐘後再試。帳號很多的話把 `IG_POLL_SECONDS` 再調大。
8. 改 FB 密碼或移除 app 授權會讓 token 失效，重做 4～6。

### `.env` 其他欄位
- `POLL_SECONDS`：輪詢間隔，預設 300。
- `BOT_NAME`：容器名稱和私訊警示的開頭，預設 `fanbot`。同一台主機跑多個團體時要各取不同名字。
- `TRANSLATE_MAX_ATTEMPTS`：預設 12。
- `CHOICE_REMIND_HOURS`：翻不出來等你挑譯法時，幾小時提醒一次，預設 24。
- `IG_POLL_SECONDS`：IG 輪詢間隔，預設 900。
- `THREADS_REVIEW`：`0` 關閉發文前審核，預設開。`THREADS_REVIEW_HOURS`：審核逾時自動發，預設 24。

## 執行

```bash
.venv/bin/python main.py --dry-run   # 只印會推什麼，不推、不寫 DB
.venv/bin/python main.py --once      # 跑一輪
.venv/bin/python main.py             # 常駐
```

## 部署

任何有 Docker 的主機：
```bash
docker compose up -d --build
docker compose logs -f
```
`data/` 是 volume，存 state.db 和 Threads token，搬家時要一起搬，不然會重新初始化。

遠端主機（例如 Synology NAS）可以用 `deploy.py`：在 `.env.deploy` 填 SSH 連線資訊（見檔案開頭），然後
```bash
pip install paramiko
python deploy.py          # 推檔 + build + 起
python deploy.py --logs   # 只看 log
```
改了 `config.json`／`glossary.json`／`.env` 都要重新部署。

## 注意
- `.env`、`.env.deploy`、`data/` 不要進 git。
- `.env` 不要在值後面寫行內註解（`KEY=   # 說明`）：docker `env_file` 會把 `# 說明` 當成值，空值的 token 會變成亂碼（例如 Threads 報 `Invalid OAuth access token`）。註解放上一行。
- Weverse 用的是網頁版非公開 API，Weverse 改版可能會壞。
- 第一次跑以前先確認 YouTube 頻道 ID 是官方的，同名頻道很多。
- 卡住自動恢復：讀 TG 更新整個請求有硬上限（`notify._hard_limit`），主迴圈超過 `WATCHDOG_SEC`（預設 45 分鐘，0＝關）沒動就結束讓 Docker 重開（`bot_watchdog.py`）。2026-11-13 NAS 跟 Telegram 連線一直被重設、bot 卡住按鈕沒反應才加的。
