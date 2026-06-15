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

1. 刪除隔離來源 DB：`rm -f data/_crawl_source.db`
2. 以 `WEB_SEARCH_MCP_DB=<repo>/data/_crawl_source.db` 啟動的 web-search 呼叫 `crawl_site`
   （`url=https://stellaris.paradoxwikis.com/Stellaris_Wiki`、`delay_seconds=15`、`concurrency=1`、`respect_robots=true`）。
3. `uv run python scripts/import_from_websearch.py`（過濾快照同步，經 publish gate 驗證後原子替換，印出 replaced/mode/各項 count 與比率；rejected 時印出 gate 失敗原因並以非零碼結束）。

授權：wiki 內容採 CC BY-SA，本專案僅供本機個人查詢。
