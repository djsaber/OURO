# Agent Context

The built-in owner `agent_context` registers a `before_model_request` hook. The hook adds the applicable workspace instructions and the runtime information for the current request.

The [instruction loader](../../adapters/plugins/instructions.py) reads `AGENTS.md` files in order from the user’s `.agents` directory, the OURO home, and the project hierarchy leading to the session workspace. The combined size limit is 32 KiB. The [plugin](plugin.py) adds execution details such as the working directory and local time.

The files become part of the model request. Keep secrets out of project instructions. Tool access is governed separately by the session’s tool permissions.
