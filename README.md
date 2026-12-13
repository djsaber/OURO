# OURO

OURO is a local-first AI agent for the terminal. Use it to work with files, run tools, and resume conversations across terminal windows. Use the command line for one-off requests or JSON output.

Sessions and settings live on your machine. The model service you choose receives the content of model requests. A workspace sets the working directory. It does not restrict file or network access. Review tool permissions and enable only plugins you trust.

[Documentation](https://github.com/djsaber/OURO/blob/main/docs/README.md) · [Releases](https://github.com/djsaber/OURO/blob/main/CHANGELOG.md) · [PyPI](https://pypi.org/project/ouro-agent/) · [Issues](https://github.com/djsaber/OURO/issues)

## Install

OURO requires Python 3.14 or later and a terminal with Unicode support. With [uv](https://docs.astral.sh/uv/getting-started/installation/), install it in an isolated environment.

```bash
uv tool install --python 3.14 ouro-agent
ouro --version
```

If your shell cannot find `ouro`, run `uv tool update-shell` and reopen the terminal. To use an existing Python environment instead, install with pip.

```bash
python -m pip install ouro-agent
ouro --version
```

## Try it offline

Use a new data directory to test the built-in Faux provider. It returns a fixed response without an account or network request. The second command lists the saved session.

```bash
ouro run --print --home ./.ouro-demo "hello"
ouro session list --home ./.ouro-demo
```

## Connect a model

For an OpenAI API account, set `OPENAI_API_KEY` in the environment that runs OURO. Register a provider that reads the key from that variable and make it the default.

```bash
ouro provider add "OpenAI" --type openai --api-key-env OPENAI_API_KEY --default
```

Run `ouro` to open the interactive terminal. Press `Ctrl+P` for actions, `Ctrl+O` for sessions, and `F1` for help. You can choose a model, attach files, review tool calls, delegate work, schedule tasks, and inspect usage. Model access and billing depend on your provider.

For a single request, choose text or JSON output.

```bash
ouro run --print "Explain the purpose of the files in this directory."
ouro run --json "Summarize the README."
ouro --help
```

## Choose where to save data

OURO uses `--home` first, then `OURO_HOME`, then `~/.ouro`. Use the same home for commands that share configuration and history.

```bash
ouro --home ./.ouro-work
ouro session list --home ./.ouro-work
```

## Optional welcome styles

The base installation includes the full terminal interface and the Still welcome page. To include the animated styles and their dependencies, install the `themes` extra.

```bash
uv tool install --python 3.14 "ouro-agent[themes]"
```

With pip, use `python -m pip install "ouro-agent[themes]"` in the same environment. Restart OURO, press `Ctrl+P`, open Theme, and select Welcome style. Installing the extension preserves your selection.

![OURO v0.2.0 showing an optional welcome style](https://raw.githubusercontent.com/djsaber/OURO/v0.2.0/docs/assets/tui-welcome.png)

## Upgrade

Run `uv tool upgrade ouro-agent` or `python -m pip install --upgrade ouro-agent` with the installer you used. For pip installations with themes, use `"ouro-agent[themes]"` as the package name.

## Run from source

```bash
git clone https://github.com/djsaber/OURO.git
cd OURO
uv sync --frozen --all-groups
uv run --frozen ouro
```

OURO is available under the [MIT License](https://github.com/djsaber/OURO/blob/main/LICENSE).
