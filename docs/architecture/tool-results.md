# Tool outcomes and provider input

A tool call belongs to a run and a batch. Its model-supplied call ID identifies the call within that batch. The execution attempt identifies the start and outcome of a particular invocation. The terminal uses the batch identity when pairing requests and outcomes because models can reuse call IDs in later turns.

## Execution and storage

`ToolBatchExecutor` checks access at dispatch, persists a start before invoking the tool and saves the outcome when it returns. A configured semaphore limits simultaneous invocations. Approval, user input and child waits suspend execution with durable state. Cold recovery can distinguish a known outcome from an invocation interrupted after its start. Releasing a session mode settles the affected suspended batch in the same ledger transaction.

The ledger publishes the completed batch's messages in call order. Each result records its producer, structured output, error status and resource references. Media bytes belong to the resource store. The canonical message remains available for replay, inspection and terminal presentation.

## Protocol projection

`ouro/kernel/provider_input.py` supplies message fields and tool definitions to request preparation. `ouro/providers/tool_results.py` expands results for a specific wire protocol. Results from a run driver carry their producer identity and enter the model request as tagged context. Model-initiated calls use native protocol call and result representations. Chat Completions can present media as a subsequent attributed message. Responses and Messages encode it using their native representations. The terminal can display the structured result independently of the selected model.

The three codecs share contract tests in `tests/providers/test_tool_contract_projection.py` and `tests/providers/test_tool_result_content.py`. Execution and cold recovery run against the normalized store in `tests/app/` and `tests/storage/`.
