"""Measure worker result decoding with synthetic responses and real SDK handlers."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sys
import tempfile
import tracemalloc
from pathlib import Path
from statistics import median
from time import perf_counter_ns


async def measure(args):
    sys.path.insert(0, str(args.source.resolve()))
    from ouro.plugins import manifest as specs
    from ouro.plugins.worker import adapters
    from ouro.plugins.worker.instance import WorkerPluginInstance
    from ouro.sdk.plugins import v8 as sdk

    package = args.source / "examples/plugins/worker-tool"
    manifest = specs.PluginManifest.model_validate_json(
        (package / ".ouro-plugin/plugin.json").read_text(encoding="utf-8")
    )
    calls = {
        "context": sdk.ContextCall("session", "run", 0, 0),
        "command": sdk.CommandCall("command", session_id="session"),
        "tool": sdk.ToolCall("call", "session", "run", "echo", {}),
        "continuation": sdk.RunOutcome("session", "run", "completed", "user"),
        "compaction": sdk.CompactionCall("session", "run", "", ()),
    }
    with tempfile.TemporaryDirectory(prefix="ouro-worker-results-") as directory:
        instance = WorkerPluginInstance(
            manifest,
            package_root=package,
            package_digest="synthetic",
            permissions=frozenset(),
            configuration={},
            data_directory=Path(directory),
            credentials={},
            diagnostic=lambda *_: None,
        )
        handlers = {
            "context": adapters.context_provider(
                instance, specs.RequestProviderSpec(id="example"), {}
            ).handler,
            "command": adapters.command(
                instance, specs.CommandContributionSpec(id="example", description="Command"), {}
            ).handler,
            "tool": adapters.tool(instance, manifest.contributes.tools[0], {}).handler,
            "continuation": adapters.continuation_policy(
                instance, specs.ContinuationPolicyContributionSpec(id="example"), {}
            ).handler,
            "compaction": adapters.compaction_strategy(
                instance, specs.NamedContributionSpec(id="example"), {}
            ).handler,
        }
        for count in (1, 64, 512):
            inputs = [{"prompt": f"input {i}", "semantic_tag": "context"} for i in range(count)]
            transitions = [{"action": "acquire", "controller_id": f"mode{i}"} for i in range(count)]
            payloads = [
                (
                    "context",
                    "context",
                    {
                        "fragments": [
                            {"text": f"context {i}", "semantic_tag": "context"}
                            for i in range(count)
                        ]
                    },
                ),
                (
                    "command",
                    "command",
                    {
                        "session_inputs": inputs,
                        "session_input_batches": [{"inputs": inputs, "coalesce_key": "batch"}],
                        "session_control_transitions": transitions,
                    },
                ),
                ("command_input", "command", {"session_inputs": inputs}),
                (
                    "control_payload",
                    "command",
                    {
                        "session_control_transitions": [
                            {
                                "action": "acquire",
                                "controller_id": "mode",
                                "payload": {
                                    "items": [{"n": i, "text": "x" * 64} for i in range(count)]
                                },
                            }
                        ],
                    },
                ),
                ("tool", "tool", {"content": "done", "session_control_transitions": transitions}),
                (
                    "continuation",
                    "continuation",
                    {
                        "action": "continue",
                        "prompt": "next",
                        "session_control_transitions": transitions,
                    },
                ),
                (
                    "compaction",
                    "compaction",
                    {
                        "summary": "summary",
                        "usage": {f"tokens{i}": i for i in range(count)},
                    },
                ),
            ]
            for workload, kind, payload in payloads:
                encoded = json.dumps(payload)
                handler = handlers[kind]
                call = calls[kind]
                for transport in ("decoded", "json"):

                    async def respond(
                        _method,
                        _params,
                        encoded=encoded,
                        transport=transport,
                        payload=payload,
                        *,
                        timeout=None,
                        retain_result_on_cancel=False,
                    ):
                        return json.loads(encoded) if transport == "json" else dict(payload)

                    instance.client.request = respond
                    for _ in range(10):
                        await handler(call)
                    samples = []
                    for _ in range(args.samples):
                        start = perf_counter_ns()
                        for _ in range(5):
                            await handler(call)
                        samples.append((perf_counter_ns() - start) / 5 / 1e6)

                    peaks = []
                    for _ in range(3):
                        tracemalloc.start()
                        await handler(call)
                        peaks.append(tracemalloc.get_traced_memory()[1])
                        tracemalloc.stop()

                    print(
                        json.dumps(
                            {
                                "label": args.label,
                                "platform": platform.platform(),
                                "python": platform.python_version(),
                                "kind": kind,
                                "workload": workload,
                                "items": count,
                                "transport": transport,
                                "wire_bytes": len(encoded.encode()),
                                "median_ms": median(samples),
                                "samples_ms": samples,
                                "peak_bytes": peaks,
                            }
                        ),
                        flush=True,
                    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--label", required=True)
    parser.add_argument("--samples", type=int, default=60)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    asyncio.run(measure(args))


if __name__ == "__main__":
    main()
