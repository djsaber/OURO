# OURO terminal themes

The optional `ouro-tui-themes` package adds animated welcome pages to the OURO terminal. Install the `themes` extra in the environment that runs OURO.

```bash
python -m pip install "ouro-agent[themes]"
```

Restart OURO, press `Ctrl+P`, open Theme, and select Welcome style. Choose a package to view its author, description, and available pages. `Esc` restores the parent menu's filter and selection.

## Available styles

| Package | Style | Saved ID |
|---|---|---|
| Particle Art | Horizon | `event-horizon` |
| Particle Art | Quantum veil | `quantum-veil` |
| The Matrix | Matrix | `matrix` |

Horizon tilts its disk with horizontal pointer movement. Quantum veil changes source separation, coherence, and phase over time. Vertical pointer movement adjusts its interference frequency. Both styles ease back to neutral when the pointer leaves. The visual reference is [PHOSPHOR](https://01a0fe5a-80d4-7266-ab74-3a566afa781b.arena.site/).

## Organization

Each pack exports a `ThemePackage` with a stable package ID, name, description, author, and tuple of `WelcomeStyle` entries. The host reads `ouro_tui_themes.packs.PACKAGES`. Catalog imports load metadata. A page factory imports its renderer only when selected.

Define each style in its owning pack. Register a new pack by adding its `PACKAGE` to `packs.PACKAGES`. Keep artwork, interaction, and layout in that pack. The shared `tools/` modules provide numerical and rendering support independently of the catalog and OURO.

## Rendering

Horizon and Quantum veil use `tools.dot_matrix` and NumPy. Matrix renders without NumPy. Particle styles prepare size-specific samplers through `DotArtwork.prepare` and choose a numerical backend through `DotArtwork.engine_factory`. One worker manages the grid, exposure, phosphor, and Braille and RGB encoding.

The canvas sits one row above the input surface. Input growth and popup menus cover the canvas without rebuilding its geometry. On narrow screens, the workspace path and version can hide to preserve input space.

Samplers reuse geometry, edge fades, and work buffers for a given size. Quantum veil uses 32-bit scratch arrays and 64-bit phases and radiance. The renderer preserves terminal RGB precision.

## Compatibility

The core package owns the welcome API, composer, and static Still page. If the extension or a dependency is unavailable, the host shows Still and keeps the saved ID. Reinstall the dependency and restart to restore the selection.

Core and extension versions advance independently. The core extra selects a compatible extension. The extension declares its supported core range and NumPy requirement. From a checkout, run `uv build --all-packages` and test both the base wheel and the extra in clean environments.
