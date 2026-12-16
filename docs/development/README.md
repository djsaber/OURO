# Development

Use this directory to plan a change, develop an extension or prepare a release. Keep commands with the workflow they support. State the required environment, expected result and any effects on user data or external services.

## Work on the application

- [Contribution guide](../../CONTRIBUTING.md) covers setup, regression tests, CI checks, performance measurements and package verification.
- [Source map](../architecture/code-organization.md) locates each operation and its owner.
- [Developer tools](../../dev/README.md) separates offline benchmarks from live protocol probes.

## Build extensions

- [Plugin development](plugin-development.md) explains registration and the Python SDK.
- The built-in plugins handle [project context](../../ouro/builtin_plugins/agent_context/README.md), [goals](../../ouro/builtin_plugins/goal/README.md), and [plans](../../ouro/builtin_plugins/plan/README.md).
- [Plugin examples](../../examples/plugins/README.md) provide installable packages.
- [Build a welcome style](welcome-styles.md) explains page registration and rendering.
- [Theme package](../../packages/tui-themes/README.md) describes the optional rendering engine.

## Maintain the project

[Documentation](documentation.md) · [Releases](../../RELEASING.md) · [CI configuration](../../.github/workflows/ci.yml)
