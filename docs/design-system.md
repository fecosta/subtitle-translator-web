# Design system (v1.2)

The v1.2 interface takes its look and interaction model from
[Django Unfold](https://unfoldadmin.com/): a grouped sidebar, compact
tables, tabs, row menus and quiet, neutral surfaces with one accent colour.
Unfold itself is not installed or copied. The frontend is still native ES
modules plus one hand-written stylesheet
(`src/subtitle_web/static/css/app.css`). There is no build step, no
framework and nothing is loaded from external hosts.

## Constraints that shape the code

- **CSP**: `script-src 'self'; style-src 'self'`. There are no inline
  `<script>` or `style=""` attributes. Dynamic widths (progress, coverage
  bars) are written as `data-pct` / `data-w` and applied through the CSSOM by
  `applyStyles()` in `dom.js`. The theme is applied before first paint by
  `static/js/theme-init.js`, an external script.
- **Escaping**: markup is built with the `html` tagged template (`dom.js`),
  which escapes every interpolation. Only `raw()` (used for the static icon
  set) skips escaping.
- **Events**: views attach delegated handlers with
  `on(root, event, selector, handler)` and return a cleanup function, so
  re-rendering never leaks listeners.

## Tokens

All colours, sizes and shadows are CSS custom properties on `:root`. The dark
theme redefines the same names twice: under
`@media (prefers-color-scheme: dark)` guarded by
`:root:not([data-theme="light"])` (System) and under
`:root[data-theme="dark"]` (explicit Dark).

| Group | Tokens | Notes |
|---|---|---|
| Neutrals (zinc) | `--bg`, `--surface`, `--surface-2`, `--surface-3`, `--sidebar-bg`, `--border`, `--border-strong`, `--text`, `--text-2`, `--muted` | `--muted` is at least 4.5:1 on `--surface` and `--surface-2` in both themes |
| Primary (violet) | `--primary` `#7C3AED`, `--primary-hover` `#6D28D9`, `--primary-active`, `--primary-text`, `--primary-soft`, `--primary-soft-2`, `--primary-border`, `--focus`, `--focus-ring` | White text on `--primary` is 5.7:1, and 7.1:1 on hover |
| Semantic tones | `--{success,warning,danger,info,teal,violet,orange,neutral}` plus `-text` and `-soft` | solid is for dots and bars, `-text` for text on surfaces, `-soft` for tinted fills |
| Type | `--text-2xs` 11px to `--text-2xl` 28px; body 14px, tables 13px | `font-variant-numeric: tabular-nums` on tables, KPIs and stats |
| Spacing | `--sp-1` 4px to `--sp-8` 32px | 4px grid |
| Shape | `--radius` 8px, `--radius-sm` 6px, `--radius-xs` 4px, `--control-h` 34px | |
| Elevation | `--shadow-xs` to `--shadow-lg` | cards are xs, menus md, dialogs lg |

The tone names map to meaning, and colour is never the only signal: badges
also carry text, and coverage bars have a legend with counts.

| Tone | Used for |
|---|---|
| success | PT-BR available, completed, healthy |
| warning | needs review, partial, stale, interrupted |
| danger | errors, failed, destructive actions |
| info | needs translation, informational callouts |
| teal | generic Portuguese |
| violet | extract English, recommendation chips, OpenSubtitles quota |
| orange | probe failed |
| neutral | no source, read-only, not checked |

## Themes and preferences

`theme.js` stores the following in `localStorage` only; there is no server
setting:

- `st-theme` (`system` | `light` | `dark`).
- `st-sidebar` (`collapsed` | `expanded`).
- `st-library-filters` (whether the filter panel is open).

If storage is unavailable, preferences simply aren't remembered. Theme
controls live in the sidebar footer menu and in Settings → General.

## Shell

- **Sidebar**: two groups, *Workspace* (Dashboard, Library, Translate, Jobs)
  and *Management* (Settings). The active link carries `aria-current="page"`.
  Jobs shows a live count of active jobs.
- **Rail**: the collapse button shrinks the sidebar to a 64px icon rail. Labels
  become tooltips (`data-tip`), and the state is persisted.
- **Drawer (≤900px)**: the menu button opens the sidebar as a drawer and
  `.main-col` becomes `inert`. Escape, the scrim, the close button or any
  navigation closes it, and focus returns to the menu button.
- **Top bar**: breadcrumbs, plus an activity chip when jobs are running that
  links to `#/jobs?filter=active`.
- **Footer**: NAS status (links to Settings → Libraries & storage), the user,
  the theme menu and sign out.

## Components (`static/js/components.js`)

| Helper | Output |
|---|---|
| `pageHeader({title, description, meta, actions, back})` | Page title block with actions on the right |
| `badge(text, tone, title, extra)` | `.badge.badge-{tone}`; `extra` adds `badge-dot` or `badge-outline` |
| `statusBadge`, `coverageBadge`, `actionBadge`, `categoryBadge`, `recommendationBadge`, `jobCategoryBadge` | Domain badges with fixed tone mappings |
| `tabList` / `tabPanel` / `bindTabs` / `selectTab` | WAI-ARIA tabs: arrow keys, Home/End, automatic activation; emits `tabchange` |
| `menuButton({label, items, ...})` + `initMenus()` | Row and overflow menus: `role=menu`, `menuitem` / `menuitemradio`, arrow-key navigation, Escape returns focus |
| `openModal({title, subtitle, body, wide, tabs, footer})` | Native `<dialog>` with header, optional tabs, scrolling body and footer; stacks over another dialog; restores focus on close |
| `confirmDialog({title, body, confirmLabel, tone})` | Promise-based confirmation for destructive or quota-using actions |
| `confirmPlan(plan, ...)` | The shared read-only plan review with the cost badge, stats, scope, per-item table and acknowledgement checkbox |
| `progressBar`, `coverageBar`, `coverageLegend` | Bars with text equivalents |
| `pager({page, pages, total, pageSize, noun})` | Server-side pagination controls |
| `emptyState`, `loadingState`, `skeletonRows`, `errorBox`, `callout`, `toast` | Standard states |

## Patterns

- **Pages** start with `pageHeader`, then cards (`.card` with
  `.card-header`, `.card-body` and `.card-footer`). Metrics use `.kpis`,
  `.kpi` and `.stat-row` with tabular numerals.
- **Tables** (`.table`) have zebra rows, a hover state, a
  `.selected` row state and a trailing `.col-actions` cell with a "More
  actions" menu. Add `.table-cards` to turn a table into stacked cards at
  ≤640px; each `td` needs a `data-label`.
- **Filtering**: a compact toolbar (search, the main selects and a *Filters*
  toggle with a count), a collapsible `.filter-panel` with grouped chips, and
  an *Active filters* row of removable chips with *Clear all*. All filter
  state lives in the URL.
- **Batch toolbar**: `.bulk-bar` always names the scope ("2 items selected",
  "all 14 matching", "entire Season 5 (4)") and offers explicit buttons to
  widen it. Changing filters clears the selection. The server re-checks the
  scope.
- **Dialogs**: media details is a wide tabbed dialog. Plans, timing and
  confirmations open on top of it, and the dimmed backdrop stays light for
  stacked dialogs. A route change closes every dialog.
- **Cost and quota language**: every action that may spend money or
  allowance shows it before confirmation, using `PLAN_COST` badges (*No cost*,
  *Uses OpenSubtitles allowance*, *Paid · OpenAI*). Estimates are always
  labelled as estimates, and an unknown or stale allowance is shown as such.
- **Toasts** appear in the topmost open dialog (dialogs sit in the browser's top
  layer); toasts still showing when a dialog closes move to the dialog below or
  to the page.
- **States**: loading (`loadingState`, or `.is-loading` dimming on refresh),
  empty (`emptyState` with a next step), and error (`errorBox` with a *Retry*
  where it helps). Provider errors map to distinct titles (authentication,
  rate limit, quota, unavailable, not configured).

## Accessibility

- WCAG 2.2 AA contrast for text and UI boundaries in both themes.
- A visible focus ring (`--focus-ring`) on every interactive element.
- A skip link to `#main`; focus moves to `#main` on navigation.
- Tabs, menus and dialogs follow the WAI-ARIA authoring practices. Icon-only
  buttons have `aria-label`s. Tooltips duplicate visible labels and never
  carry the only description.
- Targets are at least 24×24 CSS px (`.btn-xs` included).
- `prefers-reduced-motion` turns off transitions and animations.

## Responsive breakpoints

| Width | Change |
|---|---|
| ≤1180px | Translate becomes a single column; the dashboard activity and services row stacks; with the full sidebar, the library hides its Subtitles column (with the rail, only up to 1000px) |
| ≤900px | The sidebar becomes a drawer; the rail state is ignored; the library still hides its Subtitles column down to 641px (the row menu and details dialog carry the same information) |
| ≤640px | Dialogs go full screen; `.table-cards` tables become cards; KPIs show 2×2; page actions wrap |

## Visual checks

`tests/screenshots.py` signs in to a disposable instance (synthetic media,
fake OpenAI and OpenSubtitles) and captures every page and dialog at
desktop (1440), and the key pages at laptop (1280), tablet (768) and mobile
(390), all in both light and dark:

```bash
uv run python -m tests.screenshots /tmp/st-shots            # all viewports and themes
uv run python -m tests.screenshots /tmp/st-shots --quick    # desktop, light theme only
```
