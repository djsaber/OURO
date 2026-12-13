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

## Results

`run` displays reasoning and answers as text by default. `--json` returns a single object with `session_id`, `run_id`, `status`, `final_text`, `usage`, `had_tool_error`, error details, and startup diagnostics. A successful run can contain a failed tool call. Argument parsing can fail before JSON output begins. Check the exit code and standard error.

| Exit code | Meaning |
|---|---|
| 0 | Command completed |
| 1 | General error or failed run |
| 2 | Invalid arguments or configuration |
| 3 | Credential or connection check failed |
| 4 | Waiting for approval, user input, or a child result, or paused |
| 5 | Run aborted |
| 6 | Failed run with a recorded tool error |
| 7 | Persistence error |

## Managed accounts

Use `provider auth methods` to discover login methods. The `login`, `status`, and `logout` actions operate on a provider instance. `list` and `forget` operate on saved credentials. A static API key uses the provider's configured credential reference.
