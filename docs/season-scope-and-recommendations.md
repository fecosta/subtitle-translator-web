# Season filter, operation scope and recommended actions

## Season filter

In the TV library, next to **Show**, the **Season** filter lists the seasons
present in the inventory for the selected show, or for all shows, with episode
counts:

- `Season N`: episodes parsed with season N (`S05E02`, `5x02`, `Season 05/`).
- `Specials`: season 0 (for example a `Specials/` folder).
- `Unknown season`: episodes whose season could not be determined.

Options change with the show. When the show changes and the selected season
does not exist for it, the filter resets to *All seasons*. Movies have no
season filter.

The filters (library, search, show, season, quick and category filters, sort,
page) are kept in the URL, for example
`#/library?lib=tv&show=Parks%20and%20Recreation&season=5`, so they survive
reloads and can be bookmarked. They are also remembered for the browser
session. Opening **Library** from the menu after visiting a job restores the
last filters. The JSON/CSV export uses the same filters, season included. The
API accepts `season=<0-9999>` or `season=unknown`; anything else is rejected
(`422`).

## Operation scope

Every batch action (embedded discovery, PT-BR/English extraction,
translation, OpenSubtitles search and download) runs on an explicit scope:

| Scope | How to choose it | Shown as |
|---|---|---|
| Selected items | Row checkboxes / page checkbox | `3 items selected · Show · Season 5` |
| All matching | **Select all N matching** | `N items matching the filters` (or *entire library* without filters) |
| Entire season | With a show and season chosen: **Entire Season 5 (N)** | `N items in the entire season`; ignores the other filters |

- The selection is **cleared on every filter change** (search, show, season,
  quick or category filters). Items picked under one filter are never carried
  into an operation under another.
- The request carries the scope (kind, show, season, count) and, for
  explicitly selected items, each id with its stable item key. The server
  re-derives the items and **refuses** (`409`) ids outside the declared
  show/season, ids that no longer exist, ids that now belong to a different
  item (a full rescan can reuse ids), an *all matching* filter that
  contradicts the scope, and a count that is no longer true. A season scope on
  the movie library is rejected (`400`).
- Plans and job pages show the scope and count (for example *Entire season
  (4) — Parks and Recreation · Season 5*). The plan stays the single source of
  truth after confirmation.
- v1.2 selection bar: it always states what an action will cover (*N items
  selected*, *all N matching*, *entire Season 5 (N)*), and widening the scope
  is a separate, explicit button. It is never implied by a checkbox. Changing
  the show, season, search or any filter clears the selection.
- **Discover embedded** (selection bar → *More*) inspects only the scope, and
  never the rest of the library. The **Discover embedded** button in the page
  header still scans the whole library.

## Recommended action

Each item shows one advisory **Recommended** action, computed from effective
coverage ([effective-coverage.md](effective-coverage.md)) and the stored
OpenSubtitles results. It never runs anything by itself: every action still
needs a plan and confirmation. The tooltip explains the reason and the
provider state; the detail view shows the full text.

| Priority | Recommendation | When |
|---|---|---|
| 1 | No action needed | External PT-BR subtitle exists |
| 2 | Use the embedded PT-BR track | Embedded PT-BR exists (extracting it is optional) |
| 4 | Review existing subtitles | Partial, specialized-only, generic Portuguese or ambiguous coverage |
| 4 | Inspect / retry embedded inspection | Embedded tracks not inspected or the inspection failed: PT-BR may exist |
| 5 | Search OpenSubtitles | PT-BR missing; not searched, results expired, or the last search failed |
| 5 | Search in progress | A search job is running for the item |
| 6 | Download the recommended subtitle | A stored search has an automatic recommendation |
| 6 | Choose an OpenSubtitles result | Compatible results exist, none exact |
| 7 | Translate the English subtitle | No provider match (or provider not configured) and an eligible English SRT exists |
| 8 | Extract English, then translate | Only embedded English is available |
| 9 | Manual review | No PT-BR and no usable source |

Unknown is never treated as absent. An uninspected item gets *Inspect* rather
than *Translate*. A failed search gets *Retry the search*, not "no subtitles",
and translation stays available as an option. Searching is free, while
downloads use provider allowance and translations cost OpenAI money, so a
free search is recommended before a paid translation. Single-file **Translate**
and the batch translation planner keep working exactly as before and enforce
effective coverage on their own.

The **OpenSubtitles match** quick filter lists items with a recommended PT-BR
result that has not expired. The dashboard's OpenSubtitles card counts
matches, results needing a choice, no results, failures and expired results.

Language verification uses the same explicit selected, all-matching, or entire season scope. It is read-only and does not automatically scan outside that scope.
