# Delegating driver

Install `examples/plugins/delegating-driver` and enable `dev.ouro.examples.delegating_driver`. The `delegate` driver requires a configured model and permission to dispatch the `general` child agent in `sync` mode.

The driver asks for a task brief, then submits two synchronous `SpawnAgent` calls. One reader looks for supporting evidence. The other looks for risks and counterexamples. A checkpoint preserves the review step while the driver waits. When both results arrive, the model can check conflicting findings with tools before giving the final answer. Each additional model request can incur charges.

The engine applies ordinary delegation permissions and budget limits. The [implementation](plugin.py) shows how to resume after a tool batch.
