# Releasing OURO

The core package (`ouro-agent`) and optional theme package (`ouro-tui-themes`) have independent versions. The core's `themes` extra selects an extension release. The extension specifies the range of compatible core versions.

## Prepare the release

1. Check that user guides and specifications describe the release. Add a dated entry at the top of `CHANGELOG.md` for each core release. Include any compatibility changes and required user actions.
2. During `0.x` development, increment the minor version for a capability milestone or incompatible public contract change. Increment the patch version for compatible fixes.
3. For a core release, match the version in [pyproject.toml](pyproject.toml) and [ouro.__version__](ouro/__init__.py). For a theme release, update the [theme metadata](packages/tui-themes/pyproject.toml). Check the dependency constraints in both directions and refresh [uv.lock](uv.lock).
4. Run the test suite, lint checks, and type checks in a clean environment. Use a separate OURO home for examples.

## Inspect the artifacts

Build with `uv build --all-packages`. Check each wheel and source archive for the [MIT license](LICENSE), matching versions, the intended files and the absence of credentials or local state. Dependencies retain their own licenses.

Install the core wheel in a clean environment. Run `python -I dev/check_distribution.py` from the repository root. Repeat in a second environment with the wheel’s `themes` extra and pass `--themes` to the script.

Use `twine check --strict` with the exact distribution filenames to validate the package descriptions. Test README examples from an installed wheel. Links intended for PyPI need absolute URLs. Store screenshots without private data in [docs/assets](docs/assets/) and reference published images through an immutable tag.

## Publish and verify

Create an annotated `vX.Y.Z` tag for the reviewed core release commit and use the corresponding changelog entry for the release notes. A local commit or tag leaves the remote and PyPI unchanged.

Pass the exact wheel and source archive paths to `uv publish` for each new version. Supply local publication credentials through `UV_PUBLISH_TOKEN`. Publish a required new theme version before the core package that selects it. Skip any version already published.

Check PyPI metadata, the rendered description and file hashes. Install the released core and its `themes` extra in separate clean environments and repeat the distribution checks against the published packages.
