# Development

OURO uses Python 3.14 or later and a locked uv workspace. From the repository root, run `uv sync --frozen --all-groups --extra themes` to install development tools and the optional theme package.

## Work on the application

- [Contribution guide](../../CONTRIBUTING.md) covers the local environment and CI checks.
- [Source map](../architecture/code-organization.md) locates each operation and its owner.
- [Testing](testing.md) explains how to choose and verify regressions.
- [Developer tools](../../dev/README.md) separates offline benchmarks from live protocol probes.

## Build extensions

- [Plugin development](plugin-development.md) explains registration and the Python SDK.
- The built-in plugins handle [project context](../../ouro/builtin_plugins/agent_context/README.md), [goals](../../ouro/builtin_plugins/goal/README.md), and [plans](../../ouro/builtin_plugins/plan/README.md).
- [Plugin examples](../../examples/plugins/README.md) provide installable packages.
- [Build a welcome style](welcome-styles.md) explains page registration and rendering.
- [Theme package](../../packages/tui-themes/README.md) describes the optional rendering engine.

## Maintain the project

[Documentation](documentation.md) · [Releases](../../RELEASING.md) · [CI configuration](../../.github/workflows/ci.yml)
