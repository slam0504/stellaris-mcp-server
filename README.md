# stellaris-mcp

只讀的 MCP server，對外提供 Stellaris wiki（https://stellaris.paradoxwikis.com）頁面的全文查詢。
資料由 web-search MCP server 爬取、經過濾快照同步寫入本機 `data/stellaris.db`。

## 查詢工具

- `search(query, limit=10)`：FTS5 全文搜尋（trigram，支援中英文子字串），回 url/title/snippet/score/coverage。多字查詢以 OR 比對（缺字頁仍可命中），結果先依 `coverage`（命中的相異 token 數）再依 `score`（bm25）排序，故 `score` 不再是唯一排序依據。`limit` 範圍 1–50。
- `get_page(title_or_url)`：URL 完全相符或 title 唯一相符回 match/url/title/content/fetched_at/tables/tables_error；`tables` 為結構化表格資料（list，無則為空），`tables_error` 在結構驗證失敗時為 `{code, detail}`、否則為 null。title 多筆回候選 URL；無命中回 `{"match":"none"}`。
- `list_pages(limit=50, offset=0)`：列出頁面 url/title。
- `stats()`：page_count、pages_with_structured、domain、last_crawled_at。

## 註冊到 MCP client

```json
{
  "mcpServers": {
    "stellaris": {
      "type": "stdio",
      "command": "uv",
      "args": ["--directory", "/Users/eason_tseng/playground/mcp-server/stellaris-mcp-server", "run", "stellaris-mcp"]
    }
  }
}
```

DB 路徑可用環境變數 `STELLARIS_MCP_DB` 覆寫；預設為本 repo 的 `data/stellaris.db`。
DB 不存在或 schema 不符時 server 啟動即失敗（唯讀，不會建立空 DB）。

## 刷新資料

需在同時裝有 `web-search-mcp`（含 raw_html 與 `web-search-crawl` CLI）的環境執行。

一鍵編排：`uv run python scripts/refresh_crawl.py`。流程：

1. 前置版本檢查：斷言所用 web-search 程式碼支援 raw_html，否則早停。
2. 爬到全新時間戳來源檔（`data/_crawl_source.<timestamp>.db`，不沿用舊檔）；以顯式 `--db`
   呼叫 `web-search-crawl`（`url=Stellaris_Wiki`、`max_pages=2000`、`max_depth=6`、`delay=15`、
   `concurrency=1`、`respect_robots`），約 6–8.5 小時。
3. 早停 raw_html 閘：來源 raw_html 比率過低（< 0.5）→ 判定爬在舊程式碼上，停止並保留來源檔供檢查。
4. 爬取驗收門檻：eligible 頁數 ≥ 現行 live canonical 的 0.9 倍、raw_html 非空率 ≥ 0.95、
   Origin 頁原始 HTML 含 `Storm Chasers`；上界（> 1.5 倍）僅警示不阻擋。全過才把來源檔升格為
   `data/_crawl_source.db`。
5. 交付 `publish_snapshot`：過 import gate 後原子替換 live DB，印出 replaced/mode/各項 count 與比率。

已有來源 DB 想重跑驗收與發布（不重爬）：`scripts/refresh_crawl.py --skip-crawl <source.db>`。
僅就現有 `data/_crawl_source.db` 發布：`uv run python scripts/import_from_websearch.py`。

授權：wiki 內容採 CC BY-SA，本專案僅供本機個人查詢。
