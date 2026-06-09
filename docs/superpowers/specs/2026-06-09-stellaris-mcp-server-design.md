# Stellaris Wiki 查詢 MCP Server — 設計規格

- 日期：2026-06-09
- 狀態：待使用者審核
- 目標：用 web-search MCP server 爬取 https://stellaris.paradoxwikis.com，匯入本機 SQLite，並在本專案目錄提供一個只讀查詢的 MCP server。

## 1. 背景與目標（白話）

Stellaris 官方 wiki 的遊戲資料（科技、艦船、傳統等）散落在網頁上，不方便程式化查詢。本專案要把這些頁面抓回本機、存成可全文搜尋的資料庫，再包成一個 MCP server，讓 AI 助手能用 `search` / `get_page` 等工具快速查 wiki 內容。

爬取本身交給既有的 web-search MCP server（避免重造爬蟲），本專案只負責「把資料匯成乾淨的本機 DB」與「提供查詢介面」。

授權：Paradox wiki 內容採 CC BY-SA。本設計僅供本機個人查詢，不含再散布。

## 2. 已確認事實（證據）

- robots.txt（2026-06-09 實測）：`User-agent: *` / `Crawl-delay: 15`，無任何 `Disallow`。允許爬取，但要求每次請求間隔 15 秒。
- wiki 規模：內容頁 787、全部頁面 16,665、上傳檔案 8,968。
- web-search server 原始碼：`/Users/eason_tseng/playground/mcp-server/web-search-mcp-server`。
  - DB 路徑：`~/.web-search-mcp/index.db`，可用環境變數 `WEB_SEARCH_MCP_DB` 覆寫（`config.py: default_db_path`）。
  - schema（`storage.py`）：`sites(id, root_url, domain, created_at, last_crawled_at)`、`pages(id, site_id→sites, url, title, content, http_status, fetched_at, UNIQUE(site_id,url))`、`pages_fts` 為 FTS5 trigram external-content 表，配 3 個同步 trigger（ai/ad/au）。`domain` 在 `sites`，查 pages 的 domain 必須 join。
  - crawler（`crawler.py`）：trafilatura 萃取正文；`effective_delay` 會取 `max(config.delay, robots.crawl_delay)`（第 107-123 行，確認會套用 15 秒）；但 `await asyncio.sleep(effective_delay)` 只在成功處理 HTML 後執行（第 204 行）。robots.txt 抓取、sitemap 抓取、`can_fetch` 跳過、HTTP error、非 HTML content-type 均 early return，**不經過任何節流**。即使 `concurrency=1`，skip/error 頁之後會立刻發下一個請求 → 不符合嚴格 15 秒。
- 來源 DB 現況：`stellaris.paradoxwikis.com` 已有 203 頁（先前爬過，非本次 50），其中 22 頁無正文，namespace 噪音（Special/Talk/User/Category/File/Template/Help）至少 30 筆。upsert 不會刪除已消失頁。
- 本專案已是 git repo：分支 `main`，remote `git@github.com:slam0504/stellaris-mcp-server.git`，**不要** `git init`。

## 3. 整體架構（三段，職責分離）

```
[web-search crawl_site]  →  ~/.web-search-mcp/<隔離DB>  →  [import script]  →  ./data/stellaris.db  →  [stellaris-mcp server (只讀)]
      (爬取)                      (來源)                       (過濾快照同步)        (本機查詢集)              (查詢工具)
```

1. **爬取**：呼叫 web-search `crawl_site`，存進來源 DB。
2. **匯出**：`scripts/import_from_websearch.py` 把來源中合格的 stellaris 頁面，以「過濾後的快照同步」寫入本機 `data/stellaris.db`。
3. **查詢**：`stellaris-mcp` server 以只讀模式開啟 `data/stellaris.db`，提供查詢工具。

刷新資料 = 重跑 crawl + import。server 維持只讀。

## 4. 前置修正：web-search 嚴格節流（跨 repo，High）

> 這是動到第二個 repo（web-search-mcp-server）的 surgical change，是本專案能宣稱「嚴格遵守 15 秒」的前提。

**問題**：現行 `await asyncio.sleep(effective_delay)` 只覆蓋成功 HTML 頁，不覆蓋 robots/sitemap/error/skip/retry 路徑，也不是跨 worker 的全域節流。兩個額外缺口必須一併處理：
- `httpx.AsyncClient(follow_redirects=True)` 會在單次 `client.get()` 內自動送出 redirect request，**不會**再次經過手動 limiter（Stellaris `/sitemap.xml` 目前回 301）。
- 「在 lock 內更新時間、釋放 lock 後才 `client.get()`」之間有排程延遲，實際送出時間可能不足 delay 秒。

**修正**：改用 `httpx.AsyncClient` 的 async request event hook，在**每個真正送出的 request（含自動 redirect）送出前**節流，而非包在 `client.get()` 外層。
- 機制：`event_hooks={"request": [throttle]}`。`throttle` 為 async 函式，內部用 `asyncio.Lock` + monotonic clock 維護 `_next_allowed_start`；在 hook 內計算 `wait = max(0, _next_allowed_start - now)`、`await asyncio.sleep(wait)`、設 `_next_allowed_start = monotonic() + delay`。因為節流發生在 request 真正送出的當下（hook 內），消除了「釋放 lock 後才送出」的時間漂移，且 redirect 產生的 request 也會觸發 hook → 自然涵蓋。
- 範圍：robots.txt、sitemap、頁面、redirect、任何 retry，全部走同一個 client → 全部經過同一個 hook。
- 動態 delay：limiter 初始 delay = `config.delay_seconds`；robots.txt 回來解析後，把 limiter delay 動態更新為 `effective_delay`（`max(config.delay_seconds, robots crawl_delay)` = 15）。更新 delay 時**必須在同一把 lock 內重算 `_next_allowed_start`**，否則 robots request 當時已用舊值（如 0.3s）設定了 `_next_allowed_start`，sitemap 仍會在 0.3s 送出：
  ```
  _next_allowed_start = max(_next_allowed_start, _last_request_start + new_delay)
  ```
  （`_last_request_start` 為最近一次請求的開始時間，hook 內一併維護。）
- 因為 `crawl_site` 一次只處理單一網域，limiter 一個 instance 即為 per-domain，無需全域 registry。
- 移除原本 handle() 末端的單點 sleep（改由 hook 統一負責）。

**web-search 端驗證**：mock transport 記錄每個實際送出 request 的 monotonic 時間戳，斷言任兩個相鄰請求開始時間差 ≥ delay，並涵蓋：(a) redirect（301 自動轉址）、(b) `concurrency > 1`、(c) error / non-HTML 回應、(d) robots → sitemap → page 的完整序列。

## 5. 爬取設定（50 頁驗證）

- 用**隔離的來源 DB**：設 `WEB_SEARCH_MCP_DB` 指向本專案 DB 的 **resolved 絕對路徑**（`Path("data/_crawl_source.db").resolve()`）。不可用相對路徑 `./data/...`：web-search MCP process 的工作目錄不是本專案，相對路徑會解析到第二個 repo。
- **每次 crawl 前刪除並重建 `data/_crawl_source.db`**：web-search 本身是累積 upsert，若沿用舊檔，第二次爬到另一批頁面時 import 看到的是聯集，§6 的「快照同步」名稱不成立。刪除重建後，來源 DB 只含本次 crawl 的頁面，快照語意才成立。
- **canonical root**：`crawl_site(url="https://stellaris.paradoxwikis.com/Stellaris_Wiki", max_pages=50, delay_seconds=15, concurrency=1, respect_robots=True)`。固定 root 讓 import 能以 root_url 精確選取 site 列（見 §6）。
- 耗時：50 × 15s ≈ 12.5 分鐘，**僅為下限估算**（不含實際網路延遲、sitemap/skip 請求），非保證值。
- 50 頁從首頁 BFS 展開，無法預先精挑頁面（純 pipeline 驗證，已與使用者確認可接受）。

## 6. 匯入：過濾後的快照同步

**來源 site 選取（消除歧義）**：
- `sites` 以 `root_url` 唯一，同一 domain 可有多列；只按 domain 篩無法確定要複製哪個 `last_crawled_at`。
- 固定 canonical root：`https://stellaris.paradoxwikis.com/Stellaris_Wiki`（與 §5 crawl 的 url 一致，經 web-search `normalize_url` 後）。
- import 依 `root_url` 精確選取 site 列；**找不到、或出現非預期多列時直接失敗**（不猜）。

**合格頁面條件（filter，可直接實作的精確定義）**：
- `http_status = 200`。
- `content` 去除前後空白後非空。
- namespace 判斷（不做字串 contains）：
  1. 用 `urllib.parse.urlparse` 解析 URL。
  2. 取出條目名稱：若 path 為 `/index.php` 形式，取 query 中 `title` 的值；否則取 path 去掉前綴 `/` 後的第一段。
  3. 對該名稱做 `urllib.parse.unquote`（percent-decode），再取 `:` 之前的前綴做大小寫不敏感比對。
  4. 前綴落在**封閉清單**即排除（無「等」）：`Special`、`Talk`、`User`、`User_talk`、`Project`、`Project_talk`、`File`、`File_talk`、`MediaWiki`、`MediaWiki_talk`、`Template`、`Template_talk`、`Help`、`Help_talk`、`Category`、`Category_talk`、`Module`、`Module_talk`、`Property`、`Property_talk`、`Stellaris_Wiki`、`Stellaris_Wiki_talk`。後兩者為本 wiki 的 project namespace alias（來源實際存在 `Stellaris_Wiki:Style`、`Stellaris_Wiki:Work_needed`）。
- query 參數排除：解析後的 query key（精確比對，不做 contains）若含 `action`、`oldid`、`diff` 任一即排除。
- **不以 title 去重**；URL（normalize 後）為唯一識別。

**同步語意（snapshot sync，單一 transaction）**：
- upsert 本次所有合格頁面到 `data/stellaris.db`。
- 刪除目標 DB 中「已不在本次合格集合」的頁面（依 URL 比對）。
- 複製上述精確選取到的來源 site 列的 `last_crawled_at` 到本機 site 列。
- 全程在一個 transaction 內完成，避免中途失敗留下半套狀態。

**回報數字（不可寫死）**：`source_count`（來源 stellaris 總頁）、`filtered_count`（被過濾掉的頁）、`imported_count`（本次寫入合格頁）、`deleted_count`（刪除的過期頁）。空正文數量會隨來源變動，一律由查詢計算，不硬編。

## 7. 本機 DB schema（`data/stellaris.db`）

完整鏡像 web-search 的可查詢結構，**不只是 pages + FTS**：
- `sites(id, root_url, domain, created_at, last_crawled_at, UNIQUE(root_url))`
- `pages(id, site_id→sites ON DELETE CASCADE, url, title, content, http_status, fetched_at, UNIQUE(site_id,url))` + `idx_pages_site`
- `pages_fts` FTS5 external-content（`content='pages', content_rowid='id', tokenize='trigram'`）
- 三個同步 trigger：`pages_ai`（insert）、`pages_ad`（delete）、`pages_au`（update），與來源一致以維持 FTS 正確。

## 8. MCP server 工具契約（只讀）

技術棧：Python + FastMCP + uv，與 web-search 一致。

**只讀落實**：
- URI 以 `Path(db_path).resolve().as_uri()` 產生（正確 percent-encode 路徑特殊字元），再附加 `?mode=ro`，用 `sqlite3.connect(uri, uri=True)` 開啟。
- **server 啟動階段主動開啟連線並驗證 schema**（確認 `pages`/`pages_fts` 存在）；DB 不存在或 schema 不符即啟動失敗，不得誤建空 DB（`mode=ro` 本身對不存在檔案會丟錯，啟動驗證再加一層保證）。

**邊界行為（統一為 reject，不 clamp）**：非法 `limit`/`offset` 一律回參數錯誤，不夾住。`limit` 須為整數且 `1 ≤ limit ≤ 50`（上限固定 50）；`offset` 須為整數且 `offset ≥ 0`。

| 工具 | 行為 |
|---|---|
| `search(query, limit=10)` | FTS5 全文搜尋（trigram，支援中英文子字串），回 `url/title/snippet/score`，依 bm25 排序。`limit` 範圍 `1..50`，違反回參數錯誤。 |
| `get_page(title_or_url)` | URL 完全相符 → 回正文；否則視為 title：完全相符且**唯一**才回正文；多筆命中 → 回候選 URL 清單，不任選；無命中 → 回查無此頁。 |
| `list_pages(limit=50, offset=0)` | 列出已索引頁 `url/title`，依 title 排序。`limit` 範圍 `1..50`、`offset ≥ 0`，違反回參數錯誤。 |
| `stats()` | 回 `page_count`、`last_crawled_at`（取自本機 site 列）、`domain`。 |

## 9. 專案結構

```
stellaris-mcp-server/
├─ pyproject.toml
├─ src/stellaris_mcp/
│  ├─ __init__.py
│  ├─ __main__.py
│  ├─ config.py        # 本機 DB 路徑解析
│  ├─ storage.py       # schema 建立 + 只讀查詢（search/get_page/list_pages/stats）
│  └─ server.py        # FastMCP 工具註冊
├─ scripts/
│  └─ import_from_websearch.py   # 過濾快照同步，回報四個 count
├─ data/
│  ├─ stellaris.db     # 產生物（gitignore）
│  └─ _crawl_source.db # 隔離來源（gitignore）
├─ tests/
└─ docs/superpowers/specs/2026-06-09-stellaris-mcp-server-design.md
```

`.gitignore`：忽略 `data/*.db`。

## 10. 驗證策略

**web-search 節流（cross-repo，event hook）**
- mock transport 記錄每個實際送出 request 的 monotonic 時間戳，斷言相鄰請求開始時間差 ≥ delay，涵蓋：(a) 301 redirect（redirect request 也被節流）、(b) `concurrency > 1`、(c) error / non-HTML 回應、(d) robots → sitemap → page 完整序列。
- 動態 delay：robots 回 `Crawl-delay: 15` 後，sitemap 與後續頁面間隔 ≥ 15s；robots 自身開始時間被保留。

**匯入**
- 來源 DB 重建：crawl 前 `data/_crawl_source.db` 被刪除重建，第二次 crawl 後來源只含本次頁面（非聯集）。
- site 選取：來源無 canonical root_url 列、或出現多列時 import 直接失敗。
- 連跑兩次 import，`data/stellaris.db` row count 不變（冪等）。
- 快照同步：在目標 DB 塞一個來源已不存在的 URL，重跑後該列被刪除（`deleted_count` ≥ 1）。
- 過濾精確度：`/index.php?title=Special:...`、percent-encoded（如 `Special%3A`）、大小寫變體（`special:`）、project namespace alias（`Stellaris_Wiki:Style`）、帶 `action=`/`oldid=`/`diff=` 的 URL 均被排除；無正文頁被排除。
- 回報數字：`source_count = imported_count + filtered_count`（同一集合），且空正文數由查詢計算、不硬編。

**MCP server**
- read-only：DB 不存在時啟動即失敗（`mode=ro` + 啟動 schema 驗證）；嘗試寫入回 `SQLITE_READONLY`。
- `get_page`：URL 完全相符命中；唯一 title 命中；重複 title 回候選清單（不任選）；無命中回查無此頁。
- `search`：已知關鍵字有命中；`limit` 非法值（0、負數、>50、非整數）回參數錯誤（不夾住）。
- `list_pages`：`limit` 非法值與 `offset` 負值回參數錯誤。
- `stats.last_crawled_at` 與來源 site 一致。

## 11. 範圍與非目標

- 本次只做 50 頁驗證，全量 787 頁的執行待 pipeline 確認後再決定（可能需要 namespace 種子策略，超出本 spec）。
- server 為只讀查詢；不提供爬取/寫入工具。
- 不含再散布或公開 API；本機自用。

## 12. 待辦決策

無（節流＝修 web-search 加全域 limiter；匯入＝過濾快照同步，均已確認）。
