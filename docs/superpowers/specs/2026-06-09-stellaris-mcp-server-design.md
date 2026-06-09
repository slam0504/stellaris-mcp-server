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

**問題**：現行 `await asyncio.sleep(effective_delay)` 只覆蓋成功 HTML 頁，不覆蓋 robots/sitemap/error/skip/retry 路徑，也不是跨 worker 的全域節流。

**修正**：在 `crawler.py` 引入一個共用的 per-domain async rate limiter，所有同網域 HTTP 請求都必須先經過它：
- 範圍：robots.txt 抓取、sitemap 抓取、頁面抓取、任何 retry。
- 機制：`asyncio.Lock` + monotonic clock。維護 `_next_allowed_start`；每次請求前在 lock 內計算 `wait = max(0, _next_allowed_start - now)`、`await asyncio.sleep(wait)`、再設 `_next_allowed_start = monotonic() + delay`，然後釋放 lock 才實際發 GET。確保**相鄰請求的開始時間至少間隔 delay 秒**。
- delay 取值：沿用 `effective_delay`（`max(config.delay_seconds, robots crawl_delay)`）。第一個請求（robots.txt）無前驅，不需等待；之後（含 sitemap）一律套用 effective_delay。
- 因為 `crawl_site` 一次只處理單一網域，limiter 一個 instance 即為 per-domain，無需全域 registry。
- 移除原本 handle() 末端的單點 sleep（改由 limiter 統一負責）。
- 需把 limiter 傳入 `_fetch_robots` 與 `fetch_sitemap_urls`，讓它們的 GET 也經過 limiter。

**web-search 端驗證**：新增測試，mock client 記錄每次請求的 monotonic 時間戳，斷言任兩個相鄰請求開始時間差 ≥ delay（含 skip/error 路徑）。

## 5. 爬取設定（50 頁驗證）

- 用**隔離的來源 DB**：設 `WEB_SEARCH_MCP_DB` 指向暫存路徑（如 `./data/_crawl_source.db`），避免現有 203 頁污染、可乾淨驗證「本次 50 頁」。
- 參數：`crawl_site(url="https://stellaris.paradoxwikis.com", max_pages=50, delay_seconds=15, concurrency=1, respect_robots=True)`。
- 耗時：50 × 15s ≈ 12.5 分鐘，**僅為下限估算**（不含實際網路延遲、sitemap/skip 請求），非保證值。
- 50 頁從首頁 BFS 展開，無法預先精挑頁面（純 pipeline 驗證，已與使用者確認可接受）。

## 6. 匯入：過濾後的快照同步

**合格頁面條件（filter）**：
- `http_status = 200`
- `trim(content) <> ''`
- 排除 namespace：URL path 含 `Special:`、`Talk:`、`User:`、`User_talk:`、`Template:`、`Template_talk:`、`Category:`、`Category_talk:`、`File:`、`Help:`、`MediaWiki:`、`Module:`、`Property:` 等。
- 排除帶查詢參數 `action=`、`oldid=`、`diff=` 的 URL。
- **不以 title 去重**；URL 為唯一識別。

**同步語意（snapshot sync，單一 transaction）**：
- upsert 本次所有合格頁面到 `data/stellaris.db`。
- 刪除目標 DB 中「已不在本次合格集合」的頁面（依 URL 比對）。
- 複製來源 site 的 `last_crawled_at` 到本機 site 列。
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

**只讀落實**：以 `sqlite3.connect("file:<abs>?mode=ro", uri=True)` 開啟；**DB 不存在時直接失敗**，不得誤建空 DB。

| 工具 | 行為 |
|---|---|
| `search(query, limit=10)` | FTS5 全文搜尋（trigram，支援中英文子字串），回 `url/title/snippet/score`，依 bm25 排序。`limit` 邊界檢查（≥1，設上限如 50）。 |
| `get_page(title_or_url)` | URL 完全相符 → 回正文；否則視為 title：完全相符且**唯一**才回正文；多筆命中 → 回候選 URL 清單，不任選；無命中 → 回查無此頁。 |
| `list_pages(limit=50, offset=0)` | 列出已索引頁 `url/title`，依 title 排序。`limit`/`offset` 邊界檢查（limit≥1、offset≥0，limit 設上限）。 |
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

**web-search 節流（cross-repo）**
- 單元測試：相鄰請求開始時間差 ≥ delay，涵蓋 skip/error 路徑。

**匯入**
- 連跑兩次 import，`data/stellaris.db` row count 不變（冪等）。
- 快照同步：在目標 DB 塞一個來源已不存在的 URL，重跑後該列被刪除（`deleted_count` ≥ 1）。
- 過濾：來源中的 `Special:`/無正文頁不會出現在目標 DB。
- 回報數字：`source_count = imported_count + filtered_count`（同一集合），且不硬編空正文數。

**MCP server**
- read-only：DB 不存在時啟動即失敗；嘗試寫入回 `SQLITE_READONLY`。
- `get_page`：URL 完全相符命中；唯一 title 命中；重複 title 回候選清單（不任選）。
- `search`：已知關鍵字有命中；`limit` 邊界（0 或負數被夾住）。
- `list_pages`：`limit`/`offset` 邊界。
- `stats.last_crawled_at` 與來源 site 一致。

## 11. 範圍與非目標

- 本次只做 50 頁驗證，全量 787 頁的執行待 pipeline 確認後再決定（可能需要 namespace 種子策略，超出本 spec）。
- server 為只讀查詢；不提供爬取/寫入工具。
- 不含再散布或公開 API；本機自用。

## 12. 待辦決策

無（節流＝修 web-search 加全域 limiter；匯入＝過濾快照同步，均已確認）。
