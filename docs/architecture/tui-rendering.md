# Terminal rendering and input

The terminal separates the initial feedback frame, the persistent input surface, and the visible portion of the transcript. A window can replace a page or switch a session without rebuilding its editor.

## Startup

The [entry point](../../ouro/tui/entry.py) and [startup renderer](../../ouro/tui/terminal/startup.py) share startup state. Lightweight terminal feedback appears before the application imports Textual. The application takes over when the composer can receive input. The [driver](../../ouro/tui/terminal/driver.py) owns console, platform, and clipboard integration.

## From stream to viewport

1. The window's [stream projection](../../ouro/tui/runtime/stream.py) accumulates text, reasoning, and tool arguments. A complete snapshot replaces the corresponding live state.
2. [ConversationView](../../ouro/tui/workspace/conversation/view.py) transfers finished reasoning and its prepared line breaks to history. The handoff reuses the measured layout.
3. [HistoryBuffer](../../ouro/tui/workspace/conversation/buffer.py) tracks entries, folded ranges, tool indexes, and cumulative row offsets. A binary search locates the first intersecting entry.
4. The [layout scheduler](../../ouro/tui/workspace/conversation/layout.py) prepares batches. The [renderer](../../ouro/tui/workspace/conversation/renderer.py) produces rows. The history widget handles scrolling, selection, and pointer events.

Cached layouts depend on content, width, theme, and expansion state. A tool update invalidates affected rows. Hover and selection apply at the viewport so pointer movement can reuse parsed Markdown.

## Composition and cache lifetime

[TuiCompositor](../../ouro/tui/terminal/rendering.py) receives Textual strips. A complete row can borrow the source encoding cache. A real cut or crop owns its segments and width for the current frame. Persistent history rows retain no transformation cache for these fragments.

The editor uses `RenderLineCache` to keep TextArea's least-recently-used policy. Invalidating the cache detaches its linked ring. When diagnosing typing pauses, measure invalidation, garbage collection, and event-loop delay separately.

## Text, menus, and themes

The [wrapping code](../../ouro/tui/terminal/wrapping.py) maps Unicode breakpoints to source offsets and measures terminal cells. Rich Markdown loads on first use. Paragraphs, headings, and table cells share prose wrapping. Rich syntax highlighting handles code.

Filtering may inspect every candidate. The menu measures and paints rows on demand and retains its widgets when focus or loading state changes. The composer tracks file and skill elements separately from character offsets. Directory results apply only to the active selection.

The window applies theme changes to CSS, Rich output, and mounted controls. A newer theme selection supersedes a pending one. Welcome animation can pause independently of input.

## Verification

Compare serialized strips with a fixed snapshot, width, theme, and date. Report application import, first feedback, mount, and input readiness separately. Keep bytecode cache conditions constant. Check scrolling, selection, focus, and terminal restoration on the target platform.
