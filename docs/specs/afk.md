# Unattended execution

`ouro --afk` selects unattended operation for new terminal sessions. Use `ouro run --afk "List the project files"` for one request or `ouro session afk <session_id> on` for an existing session. Use `off` to disable it. Automated tasks support the same policy.

## Approval and input

AFK combines `approval_mode=auto` with `interaction_mode=unattended`. Setting only `--approval-mode auto` can still leave work waiting for a human answer.

- A denial, invalid argument, or mode restriction still blocks the call.
- An eligible approval is resolved with `resolved_by=host_policy` and `resolver_id=ouro.afk`.
- A resumable tool that declares `supports_unattended` receives a resolution with `kind=unattended`. The engine checks permission again before resuming.
- A tool without that capability, or one that asks again on resume, returns `UserInputUnavailable` to the model. No human answer is recorded.

An `ask_user_requested` event with `will_suspend=false` indicates that the run will proceed without waiting for a person. The tool decides how to handle that outcome. Child waits, budget limits, cancellation, and service failures still apply. Check the workspace, writable paths, credentials, and enabled plugins before using AFK.
