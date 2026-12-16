# Command-line and terminal hosts

Run `ouro` to open the full-screen terminal or `ouro run --print "hello"` to submit one request. Use `ouro <group> --help` to inspect an installed command group.

## Command scope

Top-level `--session`, `--approval-mode`, and `--afk` apply to the terminal. For a single request, place them after `run`. An explicit approval mode and `--afk` are mutually exclusive.

The selected home identifies a shared local engine. Short storage operations can run locally. The terminal uses `ConfigGateway` for static configuration, account management, and offline transfer. `SessionGateway` connects to the engine for sessions, plugins, tasks, MCP, and usage.

- `run`, `approve`, `reject`, and `abort` control work.
- `session`, `resource`, and `agent` manage conversations, files, and delegation.
- `provider`, `config`, and `skills` manage model routes, policies, and instructions.
- `plugin` and `mcp` manage extensions and tool servers.
- `usage` queries the ledger. `data` imports and exports archives.

## Programmatic tool calling

Install the optional `ouro-agent[ptc]` extra in the environment running OURO. Source checkouts can use `uv sync --extra ptc` and `uv run --extra ptc ouro`. The qualification matrix covered Python 3.14 on Windows x64, Linux x86_64 with pidfd support, and macOS arm64 and x86_64. PTC requires Monty, its client and worker at 1.7.0 and `psutil>=7.2,<8`. The host checks these dependencies when enabling PTC, preparing a default model request with PTC enabled and starting or rebuilding a program. An unavailable worker raises a configuration error. The engine and settings UI can still open so the user can disable PTC. Disabled installations can run without these packages.

```sh
ouro config tool-execution --ptc on
ouro config tool-execution --ptc-tool plan:ExitPlanMode=ptc --ptc-tool ouro.host/tools/Read=native
ouro config tool-execution --ptc-tool plan:ExitPlanMode=inherit
ouro config tool-execution --json
ouro config tool-execution --ptc off
```

`tool_execution.ptc.enabled` defaults to false. Each `--ptc-tool` changes one key in the sparse boolean map `tool_execution.ptc.tools`. Use the registered identity, such as `ouro.host/tools/Read`, `<owner>:<name>`, or the registered MCP identity containing the stable server ID and remote name. The values `ptc`, `native` and `inherit` set true, set false and remove the key. Offline preferences survive updates. An empty disabled section may be omitted. Changes affect the next decision. An already admitted program keeps its original directory and still requires a qualified runtime to resume.

## Results

`run` displays reasoning and answers as text by default. `--json` returns a single object with `session_id`, `run_id`, `status`, `final_text`, `usage`, `had_tool_error`, error details, and startup diagnostics. `had_tool_error` reports any recorded tool error observation in the run, including legacy observations. The run can still complete successfully. A later unrelated failure returns 1. Only a tool pipeline failure that directly terminates the run sets the host-reserved `checkpoint.error_code=tool_execution_failed`. Continuation clears the old termination cause. Argument parsing can fail before JSON output begins. Check the exit code and standard error.

| Exit code | Meaning |
|---|---|
| 0 | Command completed |
| 1 | General error or failed run |
| 2 | Invalid arguments or configuration |
| 3 | Credential or connection check failed |
| 4 | Waiting for approval, user input, or a child result, or paused |
| 5 | Run aborted |
| 6 | Run failed directly because of a tool pipeline failure |
| 7 | Persistence error |

## Interaction identity

The server includes `wait_id` in pending approval and question views. CLI, terminal windows and clients answering on behalf of a child return the observed ID unchanged. Stale or missing IDs conflict with an identified wait. Refreshing the interaction obtains the current decision. A legacy pending wait can have a null ID.

## Managed accounts

Use `provider auth methods` to discover login methods. The `login`, `status`, and `logout` actions operate on a provider instance. `list` and `forget` operate on saved credentials. A static API key uses the provider's configured credential reference.
