# Build a welcome style

A welcome style supplies a full-viewport Textual page. OURO owns the composer, menus, and session state. Your page chooses the input position and draws the surrounding content.

## Create a page

Install `ouro-agent` in a Python 3.14 or later environment. Save the following example as a Python file and run it in a terminal. It registers a byte pattern and positions the shared input surface along the bottom. Open Theme from `Ctrl+P` and select Welcome style to try it.

```python
from collections.abc import Callable

from rich.segment import Segment
from textual.geometry import Region, Size
from textual.strip import Strip

from ouro.tui.entry import run_tui
from ouro.tui.workspace.welcome import ThemePackage, WelcomePage, WelcomeStyle


class BytePage(WelcomePage):
    def place_input(self, viewport: Size, measure: Callable[[int], int]) -> Region:
        width = max(1, viewport.width)
        height = min(viewport.height, measure(width))
        return Region(0, viewport.height - height, width, height)

    def render_line(self, y: int) -> Strip:
        line = "".join(f"{(x * 7 + y) % 16:X}" for x in range(self.size.width))
        return Strip([Segment(line, self.rich_style)])


byte_page = WelcomeStyle(
    style_id="byte-page",
    label="Byte page",
    description="A full-page byte field with a bottom input surface.",
    create=BytePage,
)

byte_package = ThemePackage(
    package_id="byte-art",
    name="Byte Art",
    description="Procedural character fields.",
    author="Example author",
    themes=(byte_page,),
)

run_tui(welcome_packages=(byte_package,))
```

Each factory returns a fresh, unmounted `WelcomePage`. A `WelcomeStyle` supplies its ID, label, description, and factory. A `ThemePackage` groups styles with a name, description, and author. Both `run_tui` and `OuroTuiApp` accept `welcome_packages`. Duplicate package or style IDs fail during assembly.

## Position the input

`WelcomeHost` mounts the page and `#interaction-surface` as siblings. The latter holds the composer, status, queued input, and interaction panels. It retains its draft, attachments, history, and cursor when the visible page changes.

Keep `place_input` synchronous and free of I/O. Choose a width between one cell and the viewport width. Call `measure(width)` to include the input's padding and borders. Return a region within the viewport, even on short terminals. Use the resulting `input_region` when laying out adjacent content. Invalidate dependent layout when the composer grows.

The command popup opens above the input unless the minimum height cannot fit and there is more room below. Leave usable space on at least one side.

## Compose page content

Use `render`, `render_line`, or Textual widgets. `CenteredWelcomePage` supplies an optional layout with a 116-column cap. Other pages can use the full width. `WelcomeSystem`, `WelcomeUsage`, `WelcomeTips`, and `WelcomeVersion` provide reusable information panels. Forward immutable `TuiSystemStatus` snapshots from `set_system_status` to any system and usage components.

Transparent backgrounds blend colors. Spaces in a child widget still cover characters drawn by its parent. Keep foreground widgets close to their content when drawing a full-screen background.

To style the shared input, set `SCOPED_CSS = False` on the page and limit cross-widget selectors to the active style class. The host removes this class on exit or style change.

```css
#input-region.welcome-style-byte-page #interaction-surface {
    background: $ouro-panel;
    padding: 0 1;
}
```

## Respond to color changes

After mounting, read `self.tui_theme`. The palette already reflects saturation. TCSS variables such as `$ouro-panel` and `$ouro-text-primary` update with the theme. Rebuild custom Rich output and drawing caches in `refresh_theme`. For a page with a `Static` child whose class is `caption`, use this method inside the page class.

```python
def refresh_theme(self) -> None:
    from rich.text import Text
    from textual.widgets import Static

    self.query_one(".caption", Static).update(Text("My scene", style=self.tui_theme.accent))
```

## Manage animation

Use `set_active` to pause frame generation when hidden. Render a correctly sized static frame after a resize or theme change, even while paused. Refresh changed widgets without rebuilding layout every frame. Use in-memory snapshots for drawing and leave keyboard focus with the composer. Stop timers, cancel tasks, and release buffers on unmount.

Official animated styles use `FrameStrip.from_runs` in the extension's `tools/rendering.py`. It takes ownership of the supplied lists. Publish an independent row snapshot and never reuse mutable worker arrays for a published frame. Wide characters, control segments, and decorated canvases use native rendering where needed.

## Package and test

The core distribution contains the welcome contract, shared components, and the static `basic` page. Install `ouro-agent[themes]` for the official packages and numerical engine. The loader checks distribution compatibility and reads `packs.PACKAGES`. Persisted preferences contain IDs. A missing extension falls back to Still and preserves the selection for the next launch.

From a checkout, install the optional dependencies and run the relevant checks.

```bash
uv sync --frozen --all-groups --extra themes
uv run --frozen --extra themes pytest -q tests/tui/test_theme_package.py tests/tui/test_welcome_styles.py tests/tui/test_welcome_layout.py
uv run --frozen --extra themes pytest -q tests/tui/test_animation_rendering.py tests/tui/test_welcome_refresh.py
```

Verify input growth, short windows, popup direction, palette changes, animation pause, focus retention, and cleanup. Test the fallback separately in an environment without the extension.
