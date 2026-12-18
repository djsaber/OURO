---
name: ui-workbench
description: Compare web interface designs on an offline board or review a specific interface for visual hierarchy and usability.
---

# UI Workbench

Match the work to the user's decision. Explore alternatives when the direction is open, review an existing page when asked, or make a specified change directly.

## Explore

Deliver a working offline board and a recommendation grounded in the audience, primary task and constraints. Compare distinct layouts or interactions using the same content. Keep prototypes separate from the application. Implementation and the choice of direction each need to be within the user's delegated scope.

`ui_workbench__compare` takes a workspace manifest such as `{"manifest":"exploration/manifest.json"}`. The manifest contains `title`, optional `brief` and 2–6 `candidates`. Each needs a `title` and a workspace-confined `path` relative to the manifest. An optional `summary` explains the trade-off. Use self-contained UTF-8 HTML with inline CSS and embedded raster images. The previews omit scripts and external assets.

Check the returned board against the intended candidates. Correct missing content or broken previews and rebuild as needed. Share the actual `comparison.html` path and explain the trade-offs.

## Review

Assess whether users can complete the main task on desktop and narrow screens. Look for issues with hierarchy, overflow, feedback, keyboard access and recovery from errors. Use test data. Preserve live data and leave the implementation unchanged for review-only requests.

`ui_workbench__status` reports configuration. For a trusted workspace page or loopback preview, `ui_workbench__capture` can exercise interactions and provide screenshots for `ViewImage`. If unavailable, use supplied screenshots and source evidence. Distinguish measured behavior, hypotheses and untested states.

Report reproducible findings by impact with the viewport or state, supporting evidence and a way to verify each proposed fix. For requested changes, recheck affected flows after correcting them.

## Optional images

Keep rights information and attribution for assets reused from `ui_workbench__media`. Use `ui_workbench__image` when authorized for external processing. It sends the prompt and selected reference image to the configured provider and may incur charges. Changing providers requires permission.
