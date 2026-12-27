from __future__ import annotations

from typing import Any, Callable

# Supabase returns at most 1,000 rows per request by default, whatever .limit() asks for.
PAGE_SIZE = 1000


def fetch_all_rows(build_query: Callable[[], Any]) -> list[dict[str, Any]]:
    """
    Read every row of a Supabase query, one page at a time.

    build_query must return a new, unexecuted query with a unique sort order,
    otherwise rows can repeat or go missing between pages.
    """
    rows: list[dict[str, Any]] = []
    while True:
        start = len(rows)
        response = build_query().range(start, start + PAGE_SIZE - 1).execute()
        page = getattr(response, "data", None) or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
