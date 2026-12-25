# CandleScope Design System

This file is the design contract for the CandleScope interface. Design tools and contributors read it before changing UI; where a design skill's defaults disagree, this file wins. Decisions and their reasoning live in [`frontend/FRONTEND_DESIGN_REFACTOR_PLAN.md`](frontend/FRONTEND_DESIGN_REFACTOR_PLAN.md).

- Product: an open-source desktop and web charting terminal for crypto and futures markets, with replay training and strategy research.
- Users: active traders and quant researchers who keep it open for hours. The default interface language is Simplified Chinese; English and other locales are supported.
- Implementation: tokens in `frontend/src/styles/tokens.css`, primitives in `frontend/src/components/ui/` (components and their CSS).

## Principles

1. **The chart is the hero.** Chrome recedes: neutral surfaces, few borders, one accent. Nothing in the chrome should be more saturated than the candles.
2. **Colour carries meaning.** Up and down belong to the user's chart settings. Status colours mean status. The accent means "act here" or "selected". Decoration never uses colour.
3. **Separate with space and surface steps, not lines.** Use a border only where a boundary carries meaning: inputs, focus, tables, the edge of an overlay. Never nest cards inside cards.
4. **Words are interface.** Task-first labels, one sentence at most, user terms rather than internal ones. Diagnostics go behind a "技术详情" / "Technical details" disclosure. Errors say what happened and what to do, in the interface language.
5. **One component per job.** Buttons, fields, tabs, badges, dialogs and drawers come from the primitives. A feature may add layout (margins, widths, grid placement); it may not restyle a primitive's box, colour or type.

## Colour: Graphite

Neutral greys with almost no hue, brand blue as the only accent. Values below are the source of truth for `tokens.css`; every text token reaches WCAG AA (4.5:1) on every surface, including hover, and `scripts/design-tokens.test.mjs` enforces it.

| Token | Dark | Light | Use |
|---|---|---|---|
| `--surface-0` | `#0d0e10` | `#ffffff` | App and chart background |
| `--surface-1` | `#141518` | `#f7f7f8` | Bars, rails, panels |
| `--surface-2` | `#1c1d21` | `#f0f1f3` | Inputs, raised controls, cards that must stand out |
| `--surface-hover` | `#272930` | `#e6e7ea` | Hover and pressed on any surface |
| `--surface-overlay` | `--surface-1` | `--surface-0` | Dialogs, drawers, popovers and menus. Dark raises them one step; light keeps them white and lets the border and the light-theme `--shadow-*` and `--backdrop` values carry the lift |
| `--control-surface` | `--surface-2` | `--surface-0` | Fill of secondary buttons and toolbar controls. A grey fill reads as disabled on a light page, so light keeps them white; `--control-outline` (`--border-subtle` / `--border-strong`) and `--control-weight` (600 / 500) go with it |
| `--border-subtle` | `#25272c` | `#e2e3e7` | Dividers that carry meaning |
| `--border-strong` | `#363940` | `#c8cad0` | Input and control outlines |
| `--text-primary` | `#e9eaec` | `#17181b` | Body text, values |
| `--text-secondary` | `#a6a9b0` | `#4a4d55` | Labels, secondary values |
| `--text-muted` | `#9094a0` | `#5b5f69` | Hints, captions |
| `--text-accent` | `#6aa9f5` | `#0f5bbd` | Links, selected text |
| `--accent-solid` | `#1473e6` | `#1473e6` | Primary buttons, with white text (4.54:1) |
| `--accent-blue` | `#3d8ef0` | `#1473e6` | Focus rings, selection outlines |
| `--text-info` | `#5fd4c6` | `#0b6577` | "Live" and informational status |

Status text keeps its meaning across themes: success, danger, warning and purple are defined in `tokens.css`. Chrome status colours stay muted; only the chart uses full-strength up/down colours.

The CandleScope prism has two treatments. Use the A6 blue-violet gradients for large marks, including About and the README. The desktop launcher and touch icon place A6 on a white rounded square. Use the transparent A0 solid facets (`#4338FF`, `#23C8FF`, `#7955FF`) for the favicon, window icon and 24 px header mark. The wordmark is white on dark surfaces and uses primary text on light surfaces. Keep market and control colours independent of the logo.

Edit `frontend/scripts/generate-brand.mjs` and run `npm run brand:generate` from `frontend/` to regenerate the SVGs and PNGs in `public/brand/`. Commit those files together. The web and desktop builds consume them directly.

## Type

- **Interface font: IBM Plex Sans** (`@fontsource/ibm-plex-sans`, weights 400 to 700).
- **Chinese and other CJK text** comes from the system: PingFang SC / Microsoft YaHei for Simplified Chinese, PingFang TC / Microsoft JhengHei for Traditional, Hiragino / Yu Gothic for Japanese, Apple SD Gothic Neo / Malgun Gothic for Korean. Each stack applies only under its own `:lang()`, so Chinese never renders in a Korean font.
- **Monospace: JetBrains Mono**, for code, IDs and aligned order-book columns only. Prices elsewhere use the sans with `font-variant-numeric: tabular-nums`. IBM Plex Mono is under evaluation as a replacement.
- **Scale:** 11px (captions and badges only, never smaller), 12, 13 (body), 14, 16, 20, 24. Use the `--font-size-*` tokens.
- Letter-spacing is for uppercase Latin labels only and is reset for CJK interface languages.

## Space, shape, depth, motion

- 4px grid: `--space-1` (4) to `--space-10` (40). Lay out sibling groups with flex or grid and `gap`.
- Radius by role: `--radius-control` (6) for buttons, inputs and chips; `--radius-md` (8) for panels; `--radius-lg` (12) for dialogs.
- Three elevation steps: surfaces 0 to 2. Shadows only on overlays (menus, popovers, dialogs, drawers).
- Motion: 120ms for hover and press, 180ms for open and close, one ease-out curve. Animate only state changes the user caused. Respect `prefers-reduced-motion`.
- Stacking uses the `--z-*` layer tokens. Modals always sit above drawers; Escape closes the topmost layer.

## Themes

- **App theme** (Settings → Appearance): dark, light or follow system. It styles the whole interface and every chart that follows it.
- **Chart appearance** (per chart): follow the app theme (default), or its own dark, light or custom background, with optional up/down colours. The app theme never overrides a chart's own appearance; a reset returns the chart to following the app.
- **Where each is set.** The app theme is in Settings only. A chart's appearance is in its header ⋯ menu (图 N 外观与布局), under 图表外观, first in the menu; it stays available when the layout is locked or the chart is maximized. A chart with its own appearance shows a palette marker beside its menu button, which opens the menu. When charts have their own appearance, Settings says how many, with 全部恢复跟随应用.
- With chart style linking on, a chart's appearance goes to its linked charts, and the menu says how many.
- Chart text and grid colours follow the chart's effective background, so any custom background stays readable.
- An installed theme extension takes the app theme's place.

## Copy

- Sentence case. Name things by what the user recognises: "Order book", not "L2 snapshot reconciler".
- Buttons state the action ("Create alert", "Save changes"); results confirm it ("Alert created").
- Never show raw error codes or English backend messages in another locale; map them through `describeError` in `frontend/src/i18n/serverErrors.ts`. A code users meet often gets a message of its own there (`CODE_KEYS`), which replaces the server text; other codes show a localized summary with the server text in brackets.
- Status values from the server (`accepted`, `accepted_with_gaps`) get labels, as `formatQualityStatus` does; an unknown value is shown as sent rather than hidden.
- Text written by an extension or by the host for support (extension load failures, registry errors) stays as written, set apart as technical detail.
- Keep internal QA, runtime and contract terms out of default views.

## Components

Build surfaces from the primitives in `frontend/src/components/ui` (import from `components/ui/index.js`); see them in both themes at `/ui-gallery.html` on the Vite dev server.

| Need | Use |
|---|---|
| An action | `Button`: `primary` for the one main action in a view, `secondary` (default), `ghost` for low emphasis, `danger` for destructive actions; `size="sm"` in dense panels. `IconButton` when there is no room for text; it always has a label. |
| A toolbar pill or picker | `.ui-control` (with `.is-active` or `aria-expanded`) |
| Text, number, choice or time input | `Field` around `Input`, `Select`, `Textarea` or `DateTimeInput`. `DateTimeInput` writes times as `2026-01-02 09:30` in every locale (the browser's own control follows the browser's language, not the app's), opens the browser's calendar from its button, and always shows its zone, UTC by default. Pass `zoneLabel={false}` only when the field's label already names the zone, and `earliest` when instants before a bound are not valid (they count as unfinished text, so a half-typed year is kept). |
| On/off | `Switch` for settings that apply at once; `Checkbox` in forms that are submitted |
| One of two to five options | `SegmentedControl`. A label too long for its share wraps (hyphenated where the language allows) instead of running under the next option. |
| Switching views | `Tabs` with `TabPanel` |
| A status word or count | `Badge` with a tone |
| A titled group | `Section` |
| A key figure | `Stat` |
| Secondary detail, diagnostics | `Disclosure` (closed by default) |
| A message inside a panel | `InlineAlert`; `EmptyState` when the panel has nothing to show |
| Choosing a file | `FileDrop`; `compact` for one row in a narrow panel. Never a bare `<input type="file">`, whose "Choose file" text is in the browser's language. |
| A task that needs full attention | `Dialog` (modal) |
| Asking before an action that cannot be undone | `confirmAction({ title, confirmLabel, tone: "danger" })`, or `ConfirmDialog` when rendering one yourself. Never `window.confirm`. |
| The result of an action (saved, failed) | `notify({ tone, title, message })`. Never `window.alert`. |
| A side panel next to the chart | `Drawer` (one per side; opening another replaces it) |
| Options anchored to a control | `Popover`, for a short form or choice tied to the button that opens it (the history study setup); `Menu` for a list of actions |
| A short description of an icon control | `Tooltip` (hover and keyboard focus) |
| Something users need to know about only when it goes wrong (an extension failed, recovery mode) | A toast through `notify({ durationMs: 0, action })` while it lasts, opening the fix. Never a permanent floating button. |
| An existing overlay that is not rebuilt yet | `OverlayLayer` around its markup: it joins the stack and keeps its look. Rebuilt surfaces use the primitives above. |

Overlays share one stack (`components/ui/overlay`): drawers, then modals, then popovers and menus, with toasts above modals. Every overlay renders in the overlay host outside the app root, so no page container can trap it under another.

- **Escape** goes first to the focused control: an editor, a nested picker or a field that cancels its edit uses it and calls `preventDefault`. If nothing used it, the topmost layer closes, and only that one. A native modal `<dialog>` keeps its own Escape. Page shortcuts on Escape (restoring a maximised chart, leaving a drawing tool) wait until no layer is open.
- **Focus** moves into a layer when it opens (its first control, skipping close buttons marked `data-overlay-close` and resize handles) and returns to the control that opened it.
- **A modal** makes everything beneath it inert and keeps Tab inside. A layer with unsaved work can refuse Escape (`closeOnEscape`), as the indicator editor does.

## Page header

Every page uses `AppHeader` (`frontend/src/app/AppHeader.tsx`), so the brand, the workspace navigation and Settings are always in the same place. Its regions, left to right:

| Region | Holds |
|---|---|
| Brand and navigation | The logo and 行情 · 策略研究 · 回放训练. A page may add a `badge` after them (the replay training badge, research's way back to its task list). |
| `context` | What the page is about: the symbol, the data source, the replay run. |
| `tools` | Controls for that context: intervals, prices, the chart source. They narrow through their own rules. |
| `actions` | Page actions as data (`HeaderAction`: label, handler, open state, link). Right-aligned; when space runs out the last ones move into the 更多 menu. A popover opened by an action anchors through `anchorRef`, which points to 更多 while the action is in the menu. |
| `extras` | Controls that cannot go into a menu (the layout picker, plugin toolbar items). |
| `panels` | Panel toggles such as indicators and alerts, as icon buttons. |
| `settings` | Settings, always the last control. |

Put a new page button in `actions`, not in `tools` or `extras`, so it collapses with the others at narrow widths.

**Narrow widths.** The header measures itself instead of following window-width breakpoints, so it holds in every language. When something does not fit it sets compaction steps on `data-compact`, in this order:

1. Inline market metrics become the compact 合约市场摘要 button; the replay session's metric placeholders hide.
2. The wordmark, the ⌘K hint and the replay price-change label hide.
3. Only now, if the left side still does not fit after the page actions moved into 更多: the exchange badge and the 图表策略 label hide (its status dot stays).
4. Last: the interval chips scroll and long names truncate.

A window resize recomputes the steps; content changes (a new symbol, a ticking price) can only add steps, so the header never flickers. To let a new header element give way, add it to a step in `app/topBar.css`, not a `@media` rule.

**Right rail.** The chart keeps at least 65% of the window (up to 760 px), so at 1024 px the rail and its tab strip take about 31%. Tab labels wrap onto two lines between words (hyphenated where the language allows) instead of truncating.

**Status bar.** Each side lists its items most important first. When a side runs out of room its later items drop out whole, never cut; on the right, the version goes first.

## Settings

Settings is one dialog: categories on the left, the selected category on the right, the close button in its header. A category holds its tools inline; nothing replaces the dialog with a window of its own (the Plugin Center is the 插件与扩展 category).

- **Changes apply as they are made.** There is no 保存并关闭.
- **A form that must be saved explicitly** (today only the network proxy) enables its 保存 only when there are unsaved edits and says so beside it, marks its category with a dot, and has closing ask before discarding them (`confirmAction`, tone danger).
- **Work that must not be interrupted** (a plugin install) disables closing and the other categories until it ends.
- **Tabs inside a category** are kit `Tabs`; a tool opened from a category is a row with a title, one line of description and its button.
- **Figures.** Show the one figure a person acts on (a layer's size, a count) beside its section's title; the rest go into a 详细数据 disclosure. Estimates and results are one-line `InlineAlert`s, not more tiles.
- **Lists of things** (exchanges) are rows: the name, one line of plain text, and a badge only for an exception (当前, 不可路由). Verification levels, field lists and transport tables belong in disclosures inside the expanded row.
- **Anything that deletes data** (a storage cleanup) runs as a dry run first: the plan with what it will remove, a checkbox confirming it, then a `danger` button. The same goes for replay storage, which is a dialog of its own rather than a Settings category.

## Long forms and lists in drawers

The alerts drawer sets the pattern for a long form in a narrow panel:

- **Numbered sections, not cards.** Each part is a heading with a small number and its fields; a divider separates sections. A card is used once, around a repeated unit the user adds or removes (a condition).
- **Fields stack to one column** when the drawer is narrow (a container query on the drawer, not the window).
- **Optional work is folded away.** A dry run, advanced options or diagnostics sit in a `Disclosure` with their state in its summary (未测试, 命中).
- **The primary action stays visible** in a footer under the scrolling content.
- **Lists are rows**: a title (with the symbol as a `Badge`), one line of what it does, one line of status, then small ghost buttons. An unread item has a dot, not a coloured card.
- **Events that arrive in the background** (a fired alert) go through `notify()` with an action that opens their surface, so they appear above dialogs instead of under them.

The indicator drawer adds two more:

- **A library to add from** is rows: the name, one line of description and where it goes (主图, 副图), and a small `IconButton` toggle with `pressed` (+, then ✓). Badges only mark exceptions (自定义, 行情数据, unavailable); what every row has in common is not a badge.
- **An editor in a drawer** has one toolbar: the title with what is being edited under it, then the actions (the primary one last), a divider and the close button. Advanced inputs are closed `Disclosure`s; the run status is the last line, toned and announced. Labels are never uppercased by CSS, since they can contain code.

## Rail views

The replay rail (回放笔记, 自选, 市场) sets the pattern for a view in a side rail:

- **The rail frame names the view**: its title and a short subtitle that says something new (计划与复盘), never the title again. The view itself has no eyebrow or second heading.
- **The view's main action comes first**, as a small primary button, with refresh as a quiet button at the other end.
- **Data the source does not have is an `EmptyState`** with the reason (未启用历史盘口). A warning alert is for something that broke, with the action that repairs it (重新校验并同步).
- **Rows, not cards.** The open item has an accent edge and a light tint; actions every row has are an icon button or small ghost buttons at its end. A card is kept for a unit with its own controls (an open position).
- **Trading views** (下单, 仓位): a figure's unit sits inside its input; 开仓 / 平仓 is a `SegmentedControl` and the order type `Tabs` whose panel holds the fields; figures are `Stat`s and two-column label/value lists in mono. Buy and sell are the one pair of buttons outside the kit: filled with the user's candle colours, and tinted rather than grey when disabled so the sides stay recognisable.

## Pages with modes

策略研究 is one page with modes (快速测试 and the five research tools) instead of a page per tool and a landing page of cards:

- **A 72 px mode rail at the left edge**, from under the header down, like the market page's activity bar but wide enough for the longest single word in any language: an icon and a two-line label per mode, the current one tinted with an accent edge and `aria-current="page"`. Its first item (the everyday mode) is set apart by a divider.
- **The URL carries the mode** (`?mode=robust`), so every mode has a link; switching rewrites the address without reloading. Old URLs (`backtest.html`, `local.html`) rewrite themselves to the canonical page and mode.
- **Switching keeps the work.** What one mode has (data source, strategy draft, latest result) is carried into the next; a mode that lacks an input opens with its own defaults rather than refusing.
- **The view's interval bar and workspace sit beside the rail**, so the rail does not move when the view below the header changes.
- **A tool's side panels are sections**, not cards: a plain heading (策略, 数据, 执行, 结果) with the object it shows under it in mono, then kit fields and small buttons (the step that creates something is primary). Run and study lists are rows with the state as a toned badge. Raw evidence (JSON readouts, hashes) sits in a closed 技术详情 disclosure; an editable JSON draft is a mono text area.

## Search and export dialogs

Symbol search and Export set the pattern for a dialog that filters a list or configures an output:

- **Filters are one row of labelled small selects** (label above, `Select size="sm"`), wrapping to fewer columns in a narrow dialog. A switch between views of the same list (全部 / 最近使用 / 收藏) is a `SegmentedControl`, not tabs.
- **A list's columns are plain text.** A value every row shares a kind of (spot, futures) is text in its column, not a coloured pill; a badge marks the exception (当前).
- **Choices that need a sentence each** (export scope, format) are a `SegmentedControl` with the chosen option's description under it, not a card per option.
- **One fact, one place.** Show the output's name once (under the field that shapes it) and the preview's status and details on one line, not as tiles.
- **Dialogs that are wider than the kit sizes** keep the kit `Dialog` (title, close, footer, Escape) and set their width in their own class.
- **A long form in a dialog** (replay's 新建训练) uses the drawer pattern: numbered sections without cards, options folded into a `Disclosure`, and a summary column beside the form; the primary action stays in the dialog's footer.
- **A filter that matches nothing** says so and offers to clear it; the first-run empty state ("create your first …") is only for an empty list with no filter.
- **Keys typed in a dialog stay in it**: stop propagation in its `onKeyDown`, except Escape, which the overlay stack needs.

## Stylesheets and cascade layers

Every app stylesheet sits in a cascade layer. The order is set once, in `frontend/src/styles/layers.css`, which every entry page imports first:

| Layer | Holds |
|---|---|
| `reset` | Element defaults and scrollbars (`styles/reset.css`) |
| `tokens` | Design tokens and themes (`styles/tokens.css`) |
| `primitives` | Shared components in `src/components/ui` (`button.css`, `field.css`, `choice.css`, `display.css`) |
| `patterns` | Layouts built from primitives (empty for now) |
| `features` | Feature CSS, plus Monaco's CSS and extension stylesheets, which compete with it by specificity |
| `overrides` | Deliberate cross-cutting overrides (empty for now) |

A later layer wins regardless of selector specificity, so no `html` prefixes or `!important` are needed to beat feature rules.

The other side of that rule: a feature's element selectors (`.panel button`, `.drawer input`) beat kit controls inside the panel. Older feature CSS that styles bare elements skips kit controls inside `:where()`, so its specificity does not change, for example `.research-data-drawer button:where(:not(.ui-btn, .ui-icon-btn, .ui-datetime-picker))`. New feature CSS styles its own classes, not bare elements.

- **Feature CSS lives next to its feature.** `src/index.css` only lists files, each with `layer(…)`; within a layer, the listed order still breaks ties.
- **CSS imported from a lazy module wraps itself** in `@layer features { … }`.
- **`npm run check:css-layers`** fails on any stylesheet outside a layer.
- **Moving rules between files or layers:** run `npm run css:cascade -- --base <ref>`. It lists every pair of declarations whose winner would change, and should report none for a pure move.

## Do not

- Introduce colours, fonts, radii or shadows outside the tokens.
- Add a new `*-btn`, `*-badge`, `*-overlay` or `*-modal` class family; extend the primitive instead.
- Use `!important`, static `style={{…}}`, `window.confirm` or `window.alert`. If a rule must win, put it in the right layer.
- Add rules to `src/index.css`, or a stylesheet outside a cascade layer.
- Use the generic template look: eyebrow plus giant headline plus numbered cards, gradient glows, a second accent colour, or identical rounded cards for everything.
