# Contributing to OURO

Use Python 3.14 or later and uv. Run the commands below from the repository root. The locked environment includes the development tools, the optional theme package, and NumPy.

## Set up the environment

```bash
uv sync --frozen --all-groups --extra themes
uv run --frozen pytest -q tests/architecture tests/kernel
```

Choose a regression test that reproduces the behavior through the smallest relevant entry point. Check both the result and any change to stored data. Keep credentials, local homes, and generated files out of commits.

## Run the checks

The full suite exercises the theme renderers. The coverage check includes branches and requires at least 80% coverage. CI runs static checks on Windows and tests runtime behavior and installation across Windows, Linux, and macOS.

```bash
uv run --frozen --extra themes pytest -n 4 --dist worksteal --durations=20 --cov=ouro --cov-report=term-missing
uv run --frozen --extra themes ruff check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes ruff format --check ouro packages tests dev/check_distribution.py
uv run --frozen --extra themes mypy --no-incremental --platform win32 ouro packages/tui-themes/src/ouro_tui_themes
uv run --frozen --extra themes python -m compileall -q ouro packages/tui-themes/src
uv build --all-packages
```

The explicit `win32` target checks native Windows adapters. Run platform-specific tests on their target systems and report any platforms you could not verify.

## Check installed packages

First exercise the base installation without optional themes.

```bash
uv run --isolated --frozen pytest -q tests/architecture tests/kernel tests/tui/test_optional_welcome_styles.py tests/tui/test_welcome_package_recovery.py
```

After building both wheels in `dist/`, replace `<wheel>` with the path to the core wheel. Run both checks in isolated environments to verify the installed modules, CLI entry points, terminal startup, theme choices, and saved preferences.

```bash
uv run --isolated --no-project --with "<wheel>" python -I dev/check_distribution.py
uv run --isolated --no-project --find-links dist --with "<wheel>[themes]" python -I dev/check_distribution.py --themes
```

## License

Contributions use the project's [MIT License](LICENSE). Preserve applicable copyright and license notices.
