# UI Workbench

This example plugin builds offline comparison boards from HTML prototypes. It also provides an optional design exploration workflow, browser inspection, and media tools. Comparing existing files requires no model or browser driver.

## Install

Run from the OURO repository root with the locked uv environment. Use one home for installation and commands.

```bash
uv run --frozen ouro plugin validate examples/plugins/ui-workbench --json
uv run --frozen ouro plugin install examples/plugins/ui-workbench --home ./.ouro-dev
uv run --frozen ouro plugin enable dev.ouro.examples.ui_workbench --home ./.ouro-dev
uv run --frozen ouro plugin run-command dev.ouro.examples.ui_workbench:status --home ./.ouro-dev
```

Start the terminal with `uv run --frozen ouro --home ./.ouro-dev`. Each command uses the prefix `/dev.ouro.examples.ui_workbench:`.

- `explore <brief>` asks a model to propose three different designs and prepare a comparison.
- `review [focus]` asks a model to assess hierarchy and usability without editing the page.
- `compare <manifest>` packages existing prototypes locally.
- `status` reports the installed version, skill, and configured capabilities without resolving secrets or contacting a service.

The model commands accept text. Reference workspace files in the brief or submit attachments earlier in the same session.

## Compare existing pages

Place `journal.html`, `gallery.html`, and the following `manifest.json` in an `exploration/` directory in your workspace.

```json
{
  "title": "Field observations",
  "brief": "Help a first-time reader find species by season.",
  "candidates": [
    {"title": "Journal", "path": "journal.html", "summary": "Show observations in date order."},
    {"title": "Gallery", "path": "gallery.html", "summary": "Group observations by subject."}
  ]
}
```

From the workspace root, run the comparison.

```bash
uv run --frozen ouro plugin run-command dev.ouro.examples.ui_workbench:compare exploration/manifest.json --workspace . --home ./.ouro-dev --json
```

Open the path in `data.files[0]` in a browser. Each operation creates a fresh directory under `OURO_HOME/artifacts/dev.ouro.examples.ui_workbench/`. The plugin leaves browser launch to you.

A manifest accepts two to six UTF-8 HTML files of at most 1 MiB each. Paths resolve relative to the manifest and must stay in the workspace. Previews preserve inline CSS and embedded raster images. They omit external assets, scripts, navigation, and editable forms. Test interactions on the original page.

## Inspect an interactive page

Optional integrations start disabled. `plugin configure --values` replaces the whole configuration. Combine the settings you want to keep. Browser actions, downloads, and image generation require approval by default.

Start a compatible Chrome or Edge WebDriver bound to loopback. The plugin does not install or launch it.

```bash
uv run --frozen ouro plugin configure dev.ouro.examples.ui_workbench --home ./.ouro-dev --values '{"webdriver_url":"http://127.0.0.1:9515","browser":"chrome"}'
```

Pass a trusted workspace file or a loopback preview URL to `ui_workbench__capture`. This example captures a menu before and after opening it.

```json
{
  "target": "http://127.0.0.1:3000/",
  "viewports": ["desktop", "mobile"],
  "states": [
    {"name": "initial"},
    {"name": "menu-open", "steps": [{"action": "click", "selector": "#menu"}]}
  ]
}
```

Steps support `click`, `type` for replacing ordinary text, and `wait` in milliseconds. Each viewport and state gets a separate browser session. Desktop uses 1440 by 900 pixels and mobile uses 390 by 844. Use test data because the browser runs page scripts and loads resources.

PNG files and `inspection.json` identify possible overflow, broken images, and low contrast on simple backgrounds. Inspect findings manually. The mobile preset simulates viewport size only.

## Find or generate images

Enable `media_enabled` to search the Metropolitan Museum of Art collection through `ui_workbench__media`. Use `{"action":"search","query":"botanical print","limit":5}`. Download a public-domain result by its returned `item_id` to save the image and attribution metadata.

To generate or edit images, configure `image_api_base`, `image_model`, and an `image_api_key` credential reference. The service must accept JSON at `/images/generations` and single-image multipart requests at `/images/edits`. It must return one image in `data[0].b64_json`. Editing uploads the selected workspace image to that service. Charges may apply.

Optional sizes are `auto`, `1024x1024`, `1536x1024`, and `1024x1536`. Background choices are `auto`, `opaque`, and `transparent`. Omit unsupported settings to use the service defaults.

## Test or disable

```bash
uv run --frozen pytest examples/plugins/ui-workbench/tests
uv run --frozen ouro plugin disable dev.ouro.examples.ui_workbench --home ./.ouro-dev
```

Tests use controlled transports. Disabling the plugin keeps existing artifacts.
