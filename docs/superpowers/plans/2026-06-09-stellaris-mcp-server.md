# Stellaris Wiki 查詢 MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用 web-search MCP server 爬取 Stellaris wiki，過濾快照同步進本機 SQLite，並提供一個只讀查詢的 MCP server。

**Architecture:** 三段式：(1) 修 web-search 加 rate-limited transport 以嚴格遵守 15s；(2) `import_from_websearch.py` 從隔離來源 DB 做「過濾後的快照同步」寫入 `data/stellaris.db`；(3) `stellaris-mcp` server 以唯讀模式提供 `search`/`get_page`/`list_pages`/`stats`。

**Tech Stack:** Python 3.11+、`mcp` (FastMCP)、stdlib `sqlite3`/`urllib`、SQLite FTS5 (trigram)；web-search 端 `httpx` custom transport。測試用 `pytest`（web-search 另用 `pytest-asyncio` + `respx`）。

**Spec:** `docs/superpowers/specs/2026-06-09-stellaris-mcp-server-design.md`

**兩個 repo：**
- web-search-mcp-server：`/Users/eason_tseng/playground/mcp-server/web-search-mcp-server`（Phase A）
- stellaris-mcp-server：`/Users/eason_tseng/playground/mcp-server/stellaris-mcp-server`（Phase B–G，當前 repo）

---

## File Structure

**web-search-mcp-server（Phase A）**
- Create `src/web_search_mcp/ratelimit.py` — `RateLimitedTransport`（per-domain 嚴格節流）
- Modify `src/web_search_mcp/crawler.py` — 用 transport 建 client、robots 後動態 `set_delay`、移除 handle() 末端 sleep
- Create `tests/test_ratelimit.py`；Modify `tests/test_crawler.py`（改寫 crawl-delay 測試）

**stellaris-mcp-server（Phase B–G）**
- `pyproject.toml`、`.gitignore`
- `src/stellaris_mcp/__init__.py`
- `src/stellaris_mcp/config.py` — DB 路徑解析（env 或從套件位置推導）
- `src/stellaris_mcp/storage.py` — `SCHEMA` 常數 + `ReadOnlyStore`（search/get_page/list_pages/stats + 唯讀連線 + 啟動驗證）
- `src/stellaris_mcp/importer.py` — 過濾純函式 + `import_snapshot`（快照同步）
- `src/stellaris_mcp/server.py` — FastMCP 工具註冊 + `main()`
- `src/stellaris_mcp/__main__.py` — entry
- `scripts/import_from_websearch.py` — CLI，路徑從 `__file__` 推導，印出四個 count
- `tests/test_storage.py`、`tests/test_importer.py`、`tests/test_server.py`
- `data/`（產生物，gitignore）、`README.md`

---

## Phase A — web-search rate-limited transport

### Task A1: RateLimitedTransport

**Files:**
- Create: `/Users/eason_tseng/playground/mcp-server/web-search-mcp-server/src/web_search_mcp/ratelimit.py`
- Test: `/Users/eason_tseng/playground/mcp-server/web-search-mcp-server/tests/test_ratelimit.py`

工作目錄：`cd /Users/eason_tseng/playground/mcp-server/web-search-mcp-server`

- [ ] **Step 1: Write the failing test**

`tests/test_ratelimit.py`:

```python
from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from web_search_mcp.ratelimit import RateLimitedTransport


class RecordingTransport(httpx.AsyncBaseTransport):
    """Inner transport that records when each request actually enters."""

    def __init__(self, work: float = 0.0) -> None:
        self.starts: list[float] = []
        self.work = work

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.starts.append(time.monotonic())
        if self.work:
            await asyncio.sleep(self.work)
        return httpx.Response(200, text="ok")


async def _get(client: httpx.AsyncClient, n: int) -> None:
    await client.get(f"https://site.test/{n}")


async def test_adjacent_requests_spaced_by_delay() -> None:
    inner = RecordingTransport()
    transport = RateLimitedTransport(inner, delay=0.05)
    async with httpx.AsyncClient(transport=transport) as client:
        for n in range(3):
            await client.get(f"https://site.test/{n}")
    gaps = [b - a for a, b in zip(inner.starts, inner.starts[1:])]
    assert all(g >= 0.05 - 0.005 for g in gaps), inner.starts


async def test_concurrent_requests_do_not_overtake() -> None:
    inner = RecordingTransport(work=0.02)
    transport = RateLimitedTransport(inner, delay=0.05)
    async with httpx.AsyncClient(transport=transport) as client:
        await asyncio.gather(*(_get(client, n) for n in range(3)))
    gaps = [b - a for a, b in zip(inner.starts, inner.starts[1:])]
    assert all(g >= 0.05 - 0.005 for g in gaps), inner.starts


async def test_set_delay_recomputes_next_allowed() -> None:
    inner = RecordingTransport()
    transport = RateLimitedTransport(inner, delay=0.0)
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://site.test/robots.txt")  # first, no wait
        await transport.set_delay(0.05)                    # bump after robots
        t0 = time.monotonic()
        await client.get("https://site.test/sitemap.xml")  # must wait ~0.05 from robots
    assert inner.starts[1] - inner.starts[0] >= 0.05 - 0.005, inner.starts
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_ratelimit.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'web_search_mcp.ratelimit'`

- [ ] **Step 3: Write minimal implementation**

`src/web_search_mcp/ratelimit.py`:

```python
from __future__ import annotations

import asyncio
import time

import httpx


class RateLimitedTransport(httpx.AsyncBaseTransport):
    """Wraps an inner transport and serializes same-domain requests so that
    adjacent request *start times* are at least `delay` seconds apart.

    The throttle wait and the inner send happen inside the same lock, so there
    is no reordering window between "wait done" and "request sent", and
    concurrent requests cannot overtake each other. Redirects re-enter the
    transport and are therefore throttled too.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, delay: float) -> None:
        self._inner = inner
        self._delay = delay
        self._lock = asyncio.Lock()
        self._last_request_start = 0.0
        self._next_allowed_start = 0.0
        self._started = False

    async def set_delay(self, delay: float) -> None:
        """Update delay; recompute next allowed start under the same lock so a
        larger delay applies to the very next request (e.g. robots -> sitemap)."""
        async with self._lock:
            self._delay = delay
            self._next_allowed_start = max(
                self._next_allowed_start,
                self._last_request_start + delay,
            )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async with self._lock:
            now = time.monotonic()
            if self._started:
                wait = self._next_allowed_start - now
                if wait > 0:
                    await asyncio.sleep(wait)
            self._started = True
            self._last_request_start = time.monotonic()
            self._next_allowed_start = self._last_request_start + self._delay
            return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_ratelimit.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git add src/web_search_mcp/ratelimit.py tests/test_ratelimit.py
git commit -m "feat: add RateLimitedTransport for strict per-domain throttling"
```

---

### Task A2: Wire transport into crawler

**Files:**
- Modify: `/Users/eason_tseng/playground/mcp-server/web-search-mcp-server/src/web_search_mcp/crawler.py`
- Modify: `/Users/eason_tseng/playground/mcp-server/web-search-mcp-server/tests/test_crawler.py`

- [ ] **Step 1: Rewrite the crawl-delay test to observe transport-level spacing**

在 `tests/test_crawler.py` 中，將既有的 `test_robots_crawl_delay_is_applied`（約第 198–235 行）整個取代為下方版本。它不再 monkeypatch `crawler.asyncio.sleep`，改為斷言「robots 之後的相鄰請求間隔 ≥ crawl-delay」：

```python
@respx.mock
async def test_robots_crawl_delay_is_applied(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    starts: list[float] = []
    real_sleep = __import__("asyncio").sleep

    async def fast_sleep(secs: float) -> None:
        # Collapse real waits but preserve ordering; record nothing here.
        await real_sleep(0)

    # Record actual request entry times via a spy on the rate limiter.
    from web_search_mcp import ratelimit

    orig = ratelimit.RateLimitedTransport.handle_async_request

    async def spy(self, request):  # type: ignore[no-untyped-def]
        starts.append(_time.monotonic())
        return await orig(self, request)

    monkeypatch.setattr(ratelimit.RateLimitedTransport, "handle_async_request", spy)

    respx.get("https://site.test/robots.txt").mock(
        return_value=httpx.Response(
            200,
            text="User-agent: *\nCrawl-delay: 0.2\n",
            headers={"content-type": "text/plain"},
        )
    )
    respx.get("https://site.test/").mock(
        return_value=httpx.Response(
            200, text=html("root", 'a <a href="/a">a</a>'),
            headers={"content-type": "text/html"},
        )
    )
    respx.get("https://site.test/a").mock(
        return_value=httpx.Response(
            200, text=html("a", "leaf"),
            headers={"content-type": "text/html"},
        )
    )

    config = CrawlConfig(
        max_pages=10, max_depth=3, concurrency=1,
        delay_seconds=0.0, respect_robots=True,
    )
    await crawl_site("https://site.test/", storage, config)

    # robots -> root -> a : after robots, each adjacent gap >= crawl-delay.
    assert len(starts) >= 3, starts
    gaps = [b - a for a, b in zip(starts[1:], starts[2:])]
    assert all(g >= 0.2 - 0.02 for g in gaps), starts
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `uv run pytest tests/test_crawler.py::test_robots_crawl_delay_is_applied -v`
Expected: FAIL — `RateLimitedTransport` 尚未接進 crawler，`ratelimit.RateLimitedTransport.handle_async_request` 不會被 crawl_site 觸發（`starts` 不足）。

- [ ] **Step 3: Wire the transport into crawl_site**

在 `src/web_search_mcp/crawler.py`：

3a. 頂部 import 區（約第 21 行 `from web_search_mcp.storage import Storage` 後）新增：

```python
from web_search_mcp.ratelimit import RateLimitedTransport
```

3b. 將建立 client 的區塊（目前第 91–100 行）：

```python
    headers = {"User-Agent": config.user_agent}
    timeout = httpx.Timeout(config.request_timeout)
    limits = httpx.Limits(max_connections=config.concurrency * 2)

    async with httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        limits=limits,
        follow_redirects=True,
    ) as client:
```

替換為（注入 RateLimitedTransport，初始 delay = config.delay_seconds）：

```python
    headers = {"User-Agent": config.user_agent}
    timeout = httpx.Timeout(config.request_timeout)
    limits = httpx.Limits(max_connections=config.concurrency * 2)

    limiter = RateLimitedTransport(
        httpx.AsyncHTTPTransport(limits=limits),
        delay=config.delay_seconds,
    )
    async with httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        transport=limiter,
        follow_redirects=True,
    ) as client:
```

3c. 在算出 `effective_delay` 之後（目前第 124 行 `effective_delay = robots_delay_f` 所在的 if 區塊結束後，亦即 robots 區塊 `if robots is not None:` 之後、`sitemap_candidates` 之前），新增一行把 limiter 的 delay 更新為 effective_delay：

```python
        await limiter.set_delay(effective_delay)
```

3d. 移除 `handle()` 末端的單點節流（目前第 204 行）：

```python
            await asyncio.sleep(effective_delay)
```

整行刪除（節流改由 limiter 負責；該行是 `handle` 內 `for link ...` 迴圈之後的最後一行）。

- [ ] **Step 4: Run the focused test and the full crawler suite**

Run: `uv run pytest tests/test_crawler.py -v`
Expected: PASS（全部，含改寫後的 crawl-delay 測試）

- [ ] **Step 5: Run the whole web-search suite (no regressions)**

Run: `uv run pytest -q`
Expected: PASS（all green）

- [ ] **Step 6: Commit**

```bash
git add src/web_search_mcp/crawler.py tests/test_crawler.py
git commit -m "feat: route crawler through RateLimitedTransport for strict crawl-delay"
```

---

## Phase B — stellaris project scaffolding

工作目錄（Phase B 起）：`cd /Users/eason_tseng/playground/mcp-server/stellaris-mcp-server`

### Task B1: pyproject, gitignore, package skeleton, config

**Files:**
- Create: `pyproject.toml`
- Create: `.gitignore`
- Create: `src/stellaris_mcp/__init__.py`
- Create: `src/stellaris_mcp/config.py`
- Test: `tests/test_config.py`

- [ ] **Step 1: Write the failing test**

`tests/test_config.py`:

```python
from __future__ import annotations

from pathlib import Path

from stellaris_mcp.config import default_db_path


def test_default_db_path_is_repo_data_dir() -> None:
    p = default_db_path()
    assert p.name == "stellaris.db"
    assert p.parent.name == "data"
    assert p.is_absolute()


def test_env_override(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "custom.db"
    monkeypatch.setenv("STELLARIS_MCP_DB", str(target))
    assert default_db_path() == target.resolve()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'stellaris_mcp'`

- [ ] **Step 3: Create the package files**

`pyproject.toml`:

```toml
[project]
name = "stellaris-mcp"
version = "0.1.0"
description = "Read-only MCP server exposing FTS5 search over crawled Stellaris wiki pages"
readme = "README.md"
requires-python = ">=3.11"
license = { text = "MIT" }
authors = [{ name = "eason_tseng" }]
dependencies = ["mcp>=1.2.0"]

[project.scripts]
stellaris-mcp = "stellaris_mcp.server:main"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/stellaris_mcp"]

[dependency-groups]
dev = ["pytest>=8.0"]

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]
```

`.gitignore`:

```
data/*.db
__pycache__/
*.pyc
.venv/
.pytest_cache/
```

`src/stellaris_mcp/__init__.py`:

```python
```

(空檔即可)

`src/stellaris_mcp/config.py`:

```python
from __future__ import annotations

import os
from pathlib import Path

DOMAIN = "stellaris.paradoxwikis.com"
CANONICAL_ROOT = "https://stellaris.paradoxwikis.com/Stellaris_Wiki"


def default_db_path() -> Path:
    """Absolute path to the local query DB, independent of CWD.

    Override with STELLARIS_MCP_DB. Otherwise derived from this file's location
    (src/stellaris_mcp/config.py -> repo root -> data/stellaris.db).
    """
    override = os.environ.get("STELLARIS_MCP_DB")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "data" / "stellaris.db"
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_config.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml .gitignore src/stellaris_mcp/__init__.py src/stellaris_mcp/config.py tests/test_config.py
git commit -m "chore: scaffold stellaris-mcp package and config"
```

---

## Phase C — storage (read-only queries)

### Task C1: SCHEMA + read-only connection + startup validation + search

**Files:**
- Create: `src/stellaris_mcp/storage.py`
- Test: `tests/test_storage.py`

- [ ] **Step 1: Write the failing test**

`tests/test_storage.py`:

```python
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.storage import SCHEMA, ReadOnlyStore


def _make_db(path: Path, pages: list[tuple[str, str, str]]) -> None:
    """pages: list of (url, title, content)."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-06-09 00:00:00"),
    )
    site_id = conn.execute(
        "SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)
    ).fetchone()[0]
    for url, title, content in pages:
        conn.execute(
            "INSERT INTO pages(site_id, url, title, content, http_status) "
            "VALUES (?,?,?,?,200)",
            (site_id, url, title, content),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "stellaris.db"
    _make_db(
        path,
        [
            ("https://stellaris.paradoxwikis.com/Megastructures", "Megastructures",
             "Dyson Sphere and ring world content"),
            ("https://stellaris.paradoxwikis.com/Traditions", "Traditions",
             "tradition trees and unity"),
        ],
    )
    return path


def test_missing_db_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(Exception):
        ReadOnlyStore(tmp_path / "nope.db")


def test_search_returns_hits(db: Path) -> None:
    store = ReadOnlyStore(db)
    hits = store.search("Dyson")
    assert len(hits) == 1
    assert hits[0]["title"] == "Megastructures"
    assert "url" in hits[0] and "snippet" in hits[0] and "score" in hits[0]


def test_search_rejects_bad_limit(db: Path) -> None:
    store = ReadOnlyStore(db)
    for bad in (0, -1, 51, 1.5):
        with pytest.raises(ValueError):
            store.search("Dyson", limit=bad)  # type: ignore[arg-type]


def test_connection_is_read_only(db: Path) -> None:
    store = ReadOnlyStore(db)
    with store._connect() as conn:  # noqa: SLF001 - test inspects read-only guarantee
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO pages(site_id,url) VALUES (1,'x')")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_storage.py -v`
Expected: FAIL — `ImportError`/`ModuleNotFoundError` for `stellaris_mcp.storage`

- [ ] **Step 3: Write storage.py**

`src/stellaris_mcp/storage.py`:

```python
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id              INTEGER PRIMARY KEY,
    root_url        TEXT NOT NULL,
    domain          TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    last_crawled_at TEXT,
    UNIQUE(root_url)
);

CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY,
    site_id      INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    url          TEXT NOT NULL,
    title        TEXT,
    content      TEXT,
    http_status  INTEGER,
    fetched_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(site_id, url)
);

CREATE INDEX IF NOT EXISTS idx_pages_site ON pages(site_id);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    url, title, content,
    content='pages', content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
  INSERT INTO pages_fts(rowid, url, title, content)
  VALUES (new.id, new.url, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
  INSERT INTO pages_fts(pages_fts, rowid, url, title, content)
  VALUES ('delete', old.id, old.url, old.title, old.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
  INSERT INTO pages_fts(pages_fts, rowid, url, title, content)
  VALUES ('delete', old.id, old.url, old.title, old.content);
  INSERT INTO pages_fts(rowid, url, title, content)
  VALUES (new.id, new.url, new.title, new.content);
END;
"""

MAX_LIMIT = 50


def _validate_limit(limit: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an integer")
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")


def _validate_offset(offset: int) -> None:
    if not isinstance(offset, int) or isinstance(offset, bool):
        raise ValueError("offset must be an integer")
    if offset < 0:
        raise ValueError("offset must be >= 0")


class ReadOnlyStore:
    """Read-only query layer over data/stellaris.db.

    Opens the DB in SQLite read-only URI mode. Validates schema at construction
    so a missing or malformed DB fails fast instead of creating an empty file.
    Each query opens its own short-lived read-only connection.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._uri = self.db_path.resolve().as_uri() + "?mode=ro"
        # Fail fast: open + validate schema, then close.
        with self._connect() as conn:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE name IN ('pages','sites','pages_fts')"
                )
            }
        missing = {"pages", "sites", "pages_fts"} - names
        if missing:
            raise RuntimeError(f"DB at {self.db_path} missing tables: {sorted(missing)}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def search(self, query: str, limit: int = 10) -> list[dict]:
        _validate_limit(limit)
        phrase = '"' + query.replace('"', '""') + '"'
        sql = """
            SELECT p.url   AS url,
                   p.title AS title,
                   snippet(pages_fts, 2, '[', ']', '…', 16) AS snippet,
                   bm25(pages_fts) AS score
              FROM pages_fts
              JOIN pages p ON p.id = pages_fts.rowid
             WHERE pages_fts MATCH ?
             ORDER BY bm25(pages_fts)
             LIMIT ?
        """
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, (phrase, limit)).fetchall()]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_storage.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add src/stellaris_mcp/storage.py tests/test_storage.py
git commit -m "feat: read-only storage with FTS5 search and fail-fast schema validation"
```

---

### Task C2: get_page contract

**Files:**
- Modify: `src/stellaris_mcp/storage.py`
- Modify: `tests/test_storage.py`

- [ ] **Step 1: Add failing tests**

在 `tests/test_storage.py` 的 `db` fixture 之外，新增一個含重複 title 的 fixture 與測試：

```python
@pytest.fixture()
def db_dupe(tmp_path: Path) -> Path:
    path = tmp_path / "dupe.db"
    _make_db(
        path,
        [
            ("https://stellaris.paradoxwikis.com/Ascension", "Ascension",
             "unique page about ascension"),
            ("https://stellaris.paradoxwikis.com/Mod", "Patch", "patch one"),
            ("https://stellaris.paradoxwikis.com/Mod2", "Patch", "patch two"),
        ],
    )
    return path


def test_get_page_by_exact_url(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("https://stellaris.paradoxwikis.com/Ascension")
    assert res["match"] == "url"
    assert "ascension" in res["content"]


def test_get_page_by_unique_title(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Ascension")
    assert res["match"] == "title"
    assert "ascension" in res["content"]


def test_get_page_ambiguous_title_returns_candidates(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Patch")
    assert res["match"] == "ambiguous"
    assert set(res["candidates"]) == {
        "https://stellaris.paradoxwikis.com/Mod",
        "https://stellaris.paradoxwikis.com/Mod2",
    }
    assert "content" not in res


def test_get_page_not_found(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Nonexistent")
    assert res["match"] == "none"
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_storage.py -k get_page -v`
Expected: FAIL — `AttributeError: 'ReadOnlyStore' object has no attribute 'get_page'`

- [ ] **Step 3: Implement get_page**

在 `ReadOnlyStore` 內（`search` 之後）新增：

```python
    def get_page(self, title_or_url: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT url, title, content FROM pages WHERE url = ?",
                (title_or_url,),
            ).fetchone()
            if row is not None:
                return {
                    "match": "url",
                    "url": row["url"],
                    "title": row["title"],
                    "content": row["content"],
                }
            rows = conn.execute(
                "SELECT url, title, content FROM pages WHERE title = ?",
                (title_or_url,),
            ).fetchall()
        if len(rows) == 1:
            r = rows[0]
            return {
                "match": "title",
                "url": r["url"],
                "title": r["title"],
                "content": r["content"],
            }
        if len(rows) > 1:
            return {"match": "ambiguous", "candidates": [r["url"] for r in rows]}
        return {"match": "none"}
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_storage.py -k get_page -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add src/stellaris_mcp/storage.py tests/test_storage.py
git commit -m "feat: get_page with url/unique-title/ambiguous/none contract"
```

---

### Task C3: list_pages + stats

**Files:**
- Modify: `src/stellaris_mcp/storage.py`
- Modify: `tests/test_storage.py`

- [ ] **Step 1: Add failing tests**

在 `tests/test_storage.py` 末尾新增：

```python
def test_list_pages_orders_by_title(db: Path) -> None:
    store = ReadOnlyStore(db)
    rows = store.list_pages()
    titles = [r["title"] for r in rows]
    assert titles == sorted(titles)
    assert all("url" in r and "title" in r for r in rows)


def test_list_pages_offset(db: Path) -> None:
    store = ReadOnlyStore(db)
    first = store.list_pages(limit=1, offset=0)
    second = store.list_pages(limit=1, offset=1)
    assert first[0]["url"] != second[0]["url"]


def test_list_pages_rejects_bad_args(db: Path) -> None:
    store = ReadOnlyStore(db)
    with pytest.raises(ValueError):
        store.list_pages(limit=0)
    with pytest.raises(ValueError):
        store.list_pages(limit=51)
    with pytest.raises(ValueError):
        store.list_pages(offset=-1)


def test_stats(db: Path) -> None:
    store = ReadOnlyStore(db)
    s = store.stats()
    assert s["page_count"] == 2
    assert s["domain"] == "stellaris.paradoxwikis.com"
    assert s["last_crawled_at"] == "2026-06-09 00:00:00"
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_storage.py -k "list_pages or stats" -v`
Expected: FAIL — `AttributeError` for `list_pages` / `stats`

- [ ] **Step 3: Implement list_pages and stats**

在 `ReadOnlyStore` 內新增：

```python
    def list_pages(self, limit: int = 50, offset: int = 0) -> list[dict]:
        _validate_limit(limit)
        _validate_offset(offset)
        sql = "SELECT url, title FROM pages ORDER BY title LIMIT ? OFFSET ?"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, (limit, offset)).fetchall()]

    def stats(self) -> dict:
        with self._connect() as conn:
            page_count = conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
            site = conn.execute(
                "SELECT domain, last_crawled_at FROM sites LIMIT 1"
            ).fetchone()
        return {
            "page_count": int(page_count),
            "domain": site["domain"] if site else None,
            "last_crawled_at": site["last_crawled_at"] if site else None,
        }
```

- [ ] **Step 4: Run to verify pass + full storage suite**

Run: `uv run pytest tests/test_storage.py -v`
Expected: PASS (all)

- [ ] **Step 5: Commit**

```bash
git add src/stellaris_mcp/storage.py tests/test_storage.py
git commit -m "feat: list_pages and stats with boundary validation"
```

---

## Phase D — importer

### Task D1: filter pure functions

**Files:**
- Create: `src/stellaris_mcp/importer.py`
- Test: `tests/test_importer.py`

- [ ] **Step 1: Write failing tests**

`tests/test_importer.py`:

```python
from __future__ import annotations

import pytest

from stellaris_mcp.importer import is_qualifying, page_namespace


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://stellaris.paradoxwikis.com/Megastructures", None),
        ("https://stellaris.paradoxwikis.com/Special:RecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/Talk:Main", "talk"),
        ("https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style", "stellaris_wiki"),
        ("https://stellaris.paradoxwikis.com/index.php?title=Special:Log", "special"),
        ("https://stellaris.paradoxwikis.com/Special%3ARecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/special:lowercase", "special"),
    ],
)
def test_page_namespace(url: str, expected) -> None:
    assert page_namespace(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://stellaris.paradoxwikis.com/Special:RecentChanges",
        "https://stellaris.paradoxwikis.com/Talk:Main",
        "https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style",
        "https://stellaris.paradoxwikis.com/index.php?title=Special:Log",
        "https://stellaris.paradoxwikis.com/Special%3ARecentChanges",
        "https://stellaris.paradoxwikis.com/Empire?action=edit",
        "https://stellaris.paradoxwikis.com/Empire?oldid=123",
        "https://stellaris.paradoxwikis.com/Empire?diff=1&oldid=2",
    ],
)
def test_excluded_urls_not_qualifying(url: str) -> None:
    assert is_qualifying(url, "some content", 200) is False


def test_empty_and_non200_not_qualifying() -> None:
    good = "https://stellaris.paradoxwikis.com/Empire"
    assert is_qualifying(good, "", 200) is False
    assert is_qualifying(good, "   ", 200) is False
    assert is_qualifying(good, None, 200) is False
    assert is_qualifying(good, "content", 404) is False


def test_good_page_qualifies() -> None:
    assert is_qualifying(
        "https://stellaris.paradoxwikis.com/Empire", "real content", 200
    ) is True
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_importer.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'stellaris_mcp.importer'`

- [ ] **Step 3: Implement filter functions**

`src/stellaris_mcp/importer.py`:

```python
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.storage import SCHEMA

EXCLUDED_NAMESPACES = frozenset(
    {
        "special", "talk", "user", "user_talk",
        "project", "project_talk", "file", "file_talk",
        "mediawiki", "mediawiki_talk", "template", "template_talk",
        "help", "help_talk", "category", "category_talk",
        "module", "module_talk", "property", "property_talk",
        "stellaris_wiki", "stellaris_wiki_talk",
    }
)
EXCLUDED_QUERY_KEYS = frozenset({"action", "oldid", "diff"})


def page_namespace(url: str) -> str | None:
    """Return the lowercased MediaWiki namespace of a page URL, or None.

    Uses urlparse (no string `contains`). Handles /index.php?title=... and
    percent-encoded paths. The namespace is the prefix before the first ':'
    in the page name, after percent-decoding.
    """
    parts = urlparse(url)
    path = parts.path or ""
    if path.rsplit("/", 1)[-1].lower() == "index.php":
        qs = parse_qs(parts.query)
        name = qs.get("title", [""])[0]
    else:
        name = path.lstrip("/").split("/", 1)[0]
    name = unquote(name)
    if ":" in name:
        return name.split(":", 1)[0].lower()
    return None


def _has_excluded_query(url: str) -> bool:
    keys = {k.lower() for k in parse_qs(urlparse(url).query, keep_blank_values=True)}
    return bool(keys & EXCLUDED_QUERY_KEYS)


def is_qualifying(url: str, content: str | None, http_status: int | None) -> bool:
    if http_status != 200:
        return False
    if content is None or not content.strip():
        return False
    if page_namespace(url) in EXCLUDED_NAMESPACES:
        return False
    if _has_excluded_query(url):
        return False
    return True
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_importer.py -v`
Expected: PASS (all parametrized cases)

- [ ] **Step 5: Commit**

```bash
git add src/stellaris_mcp/importer.py tests/test_importer.py
git commit -m "feat: precise MediaWiki namespace/query filter for importer"
```

---

### Task D2: snapshot sync import

**Files:**
- Modify: `src/stellaris_mcp/importer.py`
- Modify: `tests/test_importer.py`

- [ ] **Step 1: Add failing tests**

在 `tests/test_importer.py` 頂部 import 區補上：

```python
from pathlib import Path

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.importer import import_snapshot
from stellaris_mcp.storage import SCHEMA, ReadOnlyStore
import sqlite3
```

並在檔案末尾新增：

```python
def _make_source(path: Path, pages: list[tuple[str, str, str, int]],
                 last_crawled: str = "2026-06-09 12:00:00",
                 root: str = CANONICAL_ROOT) -> None:
    """pages: (url, title, content, http_status)."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (root, DOMAIN, last_crawled),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (root,)).fetchone()[0]
    for url, title, content, status in pages:
        conn.execute(
            "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,?)",
            (sid, url, title, content, status),
        )
    conn.commit()
    conn.close()


def test_import_filters_and_reports_counts(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200),
            ("https://stellaris.paradoxwikis.com/Megastructures", "Megastructures", "good", 200),
            ("https://stellaris.paradoxwikis.com/Special:Log", "Special:Log", "noise", 200),
            ("https://stellaris.paradoxwikis.com/Empty", "Empty", "", 200),
            ("https://stellaris.paradoxwikis.com/Broken", "Broken", "x", 404),
        ],
    )
    counts = import_snapshot(src, tgt)
    assert counts["source_count"] == 5
    assert counts["imported_count"] == 2
    assert counts["filtered_count"] == 3
    assert counts["deleted_count"] == 0
    assert counts["source_count"] == counts["imported_count"] + counts["filtered_count"]

    store = ReadOnlyStore(tgt)
    assert store.stats()["page_count"] == 2
    assert store.stats()["last_crawled_at"] == "2026-06-09 12:00:00"


def test_import_is_idempotent(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
    )
    import_snapshot(src, tgt)
    n1 = ReadOnlyStore(tgt).stats()["page_count"]
    import_snapshot(src, tgt)
    n2 = ReadOnlyStore(tgt).stats()["page_count"]
    assert n1 == n2 == 1


def test_snapshot_deletes_stale(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    # First crawl: two pages.
    _make_source(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200),
            ("https://stellaris.paradoxwikis.com/Gone", "Gone", "temp", 200),
        ],
    )
    import_snapshot(src, tgt)
    assert ReadOnlyStore(tgt).stats()["page_count"] == 2

    # Second crawl: /Gone disappeared.
    src.unlink()
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
    )
    counts = import_snapshot(src, tgt)
    assert counts["deleted_count"] == 1
    store = ReadOnlyStore(tgt)
    assert store.stats()["page_count"] == 1
    assert store.get_page("https://stellaris.paradoxwikis.com/Gone")["match"] == "none"


def test_import_fails_when_root_missing(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
        root="https://stellaris.paradoxwikis.com/Different",
    )
    with pytest.raises(LookupError):
        import_snapshot(src, tgt)
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_importer.py -k import -v`
Expected: FAIL — `ImportError: cannot import name 'import_snapshot'`

- [ ] **Step 3: Implement import_snapshot**

在 `src/stellaris_mcp/importer.py` 末尾新增：

```python
def _read_only_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def import_snapshot(source_db: Path, target_db: Path) -> dict:
    """Filtered snapshot sync from web-search source DB into the local query DB.

    Selects the source site by exact canonical root_url (fails if absent or
    duplicated). Within a single transaction: upserts qualifying pages, deletes
    target pages no longer present in the qualifying set, and copies the source
    site's last_crawled_at. Returns source/filtered/imported/deleted counts.
    """
    source_db = Path(source_db)
    target_db = Path(target_db)

    src = sqlite3.connect(_read_only_uri(source_db), uri=True)
    src.row_factory = sqlite3.Row
    try:
        sites = src.execute(
            "SELECT id, last_crawled_at FROM sites WHERE root_url = ?",
            (CANONICAL_ROOT,),
        ).fetchall()
        if len(sites) == 0:
            raise LookupError(f"no source site with root_url={CANONICAL_ROOT!r}")
        if len(sites) > 1:
            raise LookupError(f"multiple source sites with root_url={CANONICAL_ROOT!r}")
        src_site_id = sites[0]["id"]
        last_crawled = sites[0]["last_crawled_at"]
        rows = src.execute(
            "SELECT url, title, content, http_status FROM pages WHERE site_id = ?",
            (src_site_id,),
        ).fetchall()
    finally:
        src.close()

    source_count = len(rows)
    qualifying = [
        r for r in rows if is_qualifying(r["url"], r["content"], r["http_status"])
    ]
    filtered_count = source_count - len(qualifying)
    qualifying_urls = {r["url"] for r in qualifying}

    target_db.parent.mkdir(parents=True, exist_ok=True)
    tgt = sqlite3.connect(target_db)
    tgt.row_factory = sqlite3.Row
    try:
        tgt.executescript(SCHEMA)
        with tgt:  # single transaction (commit on success / rollback on error)
            tgt.execute(
                "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?) "
                "ON CONFLICT(root_url) DO UPDATE SET last_crawled_at = excluded.last_crawled_at",
                (CANONICAL_ROOT, DOMAIN, last_crawled),
            )
            tgt_site_id = tgt.execute(
                "SELECT id FROM sites WHERE root_url = ?", (CANONICAL_ROOT,)
            ).fetchone()["id"]

            existing = {
                row["url"]
                for row in tgt.execute(
                    "SELECT url FROM pages WHERE site_id = ?", (tgt_site_id,)
                )
            }
            stale = existing - qualifying_urls
            for url in stale:
                tgt.execute(
                    "DELETE FROM pages WHERE site_id = ? AND url = ?",
                    (tgt_site_id, url),
                )

            for r in qualifying:
                tgt.execute(
                    "INSERT INTO pages(site_id, url, title, content, http_status, fetched_at) "
                    "VALUES (?,?,?,?,?, datetime('now')) "
                    "ON CONFLICT(site_id, url) DO UPDATE SET "
                    "  title=excluded.title, content=excluded.content, "
                    "  http_status=excluded.http_status, fetched_at=excluded.fetched_at",
                    (tgt_site_id, r["url"], r["title"], r["content"], r["http_status"]),
                )
    finally:
        tgt.close()

    return {
        "source_count": source_count,
        "filtered_count": filtered_count,
        "imported_count": len(qualifying),
        "deleted_count": len(stale),
    }
```

- [ ] **Step 4: Run to verify pass + full importer suite**

Run: `uv run pytest tests/test_importer.py -v`
Expected: PASS (all)

- [ ] **Step 5: Commit**

```bash
git add src/stellaris_mcp/importer.py tests/test_importer.py
git commit -m "feat: filtered snapshot-sync import with count reporting"
```

---

## Phase E — MCP server

### Task E1: FastMCP server + entrypoint

**Files:**
- Create: `src/stellaris_mcp/server.py`
- Create: `src/stellaris_mcp/__main__.py`
- Test: `tests/test_server.py`

- [ ] **Step 1: Write failing tests**

`tests/test_server.py`:

```python
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.server import build_server
from stellaris_mcp.storage import SCHEMA


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-06-09 00:00:00"),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)).fetchone()[0]
    conn.execute(
        "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,200)",
        (sid, "https://stellaris.paradoxwikis.com/Empire", "Empire", "empire content"),
    )
    conn.commit()
    conn.close()


def test_build_server_fails_when_db_missing(tmp_path: Path) -> None:
    with pytest.raises(Exception):
        build_server(tmp_path / "missing.db")


def test_build_server_constructs_with_valid_db(tmp_path: Path) -> None:
    db = tmp_path / "stellaris.db"
    _make_db(db)
    server = build_server(db)
    assert server is not None  # FastMCP instance created without error
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/test_server.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'stellaris_mcp.server'`

- [ ] **Step 3: Implement server + __main__**

`src/stellaris_mcp/server.py`:

```python
from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import FastMCP

from stellaris_mcp.config import default_db_path
from stellaris_mcp.storage import ReadOnlyStore


def build_server(db_path: Path | None = None) -> FastMCP:
    store = ReadOnlyStore(db_path or default_db_path())  # fails fast if DB missing
    mcp = FastMCP("stellaris-mcp")

    @mcp.tool()
    def search(query: str, limit: int = 10) -> list[dict]:
        """Full-text search Stellaris wiki pages. Returns url/title/snippet/score."""
        return store.search(query, limit)

    @mcp.tool()
    def get_page(title_or_url: str) -> dict:
        """Fetch a page by exact URL, or by exact unique title. Ambiguous titles
        return candidate URLs; no match returns {"match": "none"}."""
        return store.get_page(title_or_url)

    @mcp.tool()
    def list_pages(limit: int = 50, offset: int = 0) -> list[dict]:
        """List indexed pages (url/title) ordered by title."""
        return store.list_pages(limit, offset)

    @mcp.tool()
    def stats() -> dict:
        """Index stats: page_count, domain, last_crawled_at."""
        return store.stats()

    return mcp


def main() -> None:
    build_server().run()
```

`src/stellaris_mcp/__main__.py`:

```python
from stellaris_mcp.server import main

if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_server.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Run the whole stellaris suite**

Run: `uv run pytest -q`
Expected: PASS (all)

- [ ] **Step 6: Commit**

```bash
git add src/stellaris_mcp/server.py src/stellaris_mcp/__main__.py tests/test_server.py
git commit -m "feat: FastMCP server exposing read-only Stellaris query tools"
```

---

## Phase F — integration: real crawl + import

> 這是手動整合步驟（非 TDD）。實際對 wiki 發出網路請求，約 12.5 分鐘起跳（下限估算）。

### Task F1: crawl 50 pages and import

**Files:**
- Create: `scripts/import_from_websearch.py`

- [ ] **Step 1: Write the import CLI script**

`scripts/import_from_websearch.py`:

```python
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stellaris_mcp.importer import import_snapshot  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_DB = REPO_ROOT / "data" / "_crawl_source.db"
TARGET_DB = REPO_ROOT / "data" / "stellaris.db"


def main() -> None:
    if not SOURCE_DB.exists():
        raise SystemExit(f"source DB not found: {SOURCE_DB}")
    counts = import_snapshot(SOURCE_DB, TARGET_DB)
    print(f"source_count   = {counts['source_count']}")
    print(f"filtered_count = {counts['filtered_count']}")
    print(f"imported_count = {counts['imported_count']}")
    print(f"deleted_count  = {counts['deleted_count']}")
    print(f"target DB      = {TARGET_DB}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Reset the isolated source DB**

Run:
```bash
mkdir -p data
rm -f data/_crawl_source.db
```
Expected: 無錯誤；`data/_crawl_source.db` 不存在（下一步由 crawl 重新建立）。

- [ ] **Step 3: Crawl 50 pages into the isolated source DB**

此步驟由執行者透過 web-search MCP 工具呼叫（不是 shell 指令）。先確保 web-search server 以本專案的隔離 DB 路徑啟動，亦即其環境變數 `WEB_SEARCH_MCP_DB` 指向：
`<repo>/data/_crawl_source.db`（絕對路徑）。

呼叫 `mcp__web-search__crawl_site`：
```
url            = "https://stellaris.paradoxwikis.com/Stellaris_Wiki"
max_pages      = 50
delay_seconds  = 15
concurrency    = 1
respect_robots = true
```
Expected：回傳 `pages_indexed` 接近 50（≤50），`errors` 低。約 12.5 分鐘起。

> 若無法以該環境變數啟動 web-search，改以可設定 `WEB_SEARCH_MCP_DB` 的方式重啟 web-search server 後再爬；不要爬進預設的 `~/.web-search-mcp/index.db`（已含舊資料）。

- [ ] **Step 4: Verify the source DB content**

Run:
```bash
sqlite3 data/_crawl_source.db "SELECT root_url, COUNT(*) FROM sites s JOIN pages p ON p.site_id=s.id GROUP BY root_url;"
```
Expected: 一列，`root_url = https://stellaris.paradoxwikis.com/Stellaris_Wiki`，count 接近本次 indexed 數。

- [ ] **Step 5: Run the import**

Run: `uv run python scripts/import_from_websearch.py`
Expected: 印出四個 count；`source_count = imported_count + filtered_count`；`deleted_count = 0`（首次匯入）；`data/stellaris.db` 生成。

- [ ] **Step 6: Spot-check the query DB**

Run:
```bash
uv run python -c "from stellaris_mcp.storage import ReadOnlyStore; from stellaris_mcp.config import default_db_path; s=ReadOnlyStore(default_db_path()); import json; print(json.dumps(s.stats())); print([h['title'] for h in s.search('empire', limit=5)])"
```
Expected: `stats` 顯示合理 page_count 與 last_crawled_at；search 回傳若干標題。確認**沒有** Special:/Talk: 等雜頁出現在 `list_pages`。

- [ ] **Step 7: Commit the script (DB stays gitignored)**

```bash
git add scripts/import_from_websearch.py
git commit -m "feat: import CLI and run initial 50-page crawl+import"
```

---

## Phase G — README

### Task G1: usage doc

**Files:**
- Create: `README.md`

- [ ] **Step 1: Write README**

`README.md`:

```markdown
# stellaris-mcp

只讀的 MCP server，對外提供 Stellaris wiki（https://stellaris.paradoxwikis.com）頁面的全文查詢。
資料由 web-search MCP server 爬取、經過濾快照同步寫入本機 `data/stellaris.db`。

## 查詢工具

- `search(query, limit=10)`：FTS5 全文搜尋（trigram，支援中英文子字串），回 url/title/snippet/score。`limit` 範圍 1–50。
- `get_page(title_or_url)`：URL 完全相符或 title 唯一相符回正文；title 多筆回候選 URL；無命中回 `{"match":"none"}`。
- `list_pages(limit=50, offset=0)`：列出頁面 url/title。
- `stats()`：page_count、domain、last_crawled_at。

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
3. `uv run python scripts/import_from_websearch.py`（過濾快照同步，印出四個 count）。

授權：wiki 內容採 CC BY-SA，本專案僅供本機個人查詢。
```

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: add stellaris-mcp usage and refresh instructions"
```

---

## Self-Review 結果

**Spec coverage**：§4 節流→A1/A2；§5 隔離 DB/canonical root/重建→F1 Step2-3；§6 過濾與快照同步→D1/D2；§7 schema→C1 SCHEMA；§8 工具契約/read-only/邊界→C1-C3/E1；§10 驗證→各 Task 測試 + F1 spot-check；§11 範圍→Phase F 僅 50 頁。皆有對應。

**Placeholder scan**：無 TBD/TODO；每個 code step 有完整程式碼。

**Type consistency**：`import_snapshot`/`is_qualifying`/`page_namespace`/`ReadOnlyStore.{search,get_page,list_pages,stats}`/`build_server`/`RateLimitedTransport.{set_delay,handle_async_request}`/`CANONICAL_ROOT`/`DOMAIN`/`SCHEMA` 在定義與使用處名稱一致。count keys（source/filtered/imported/deleted_count）跨 D2 與 F1 一致。
