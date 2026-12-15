# /// script
# requires-python = "==3.14.*"
# dependencies = [
#   "pydantic-monty==1.7.0",
#   "typing-extensions==4.16.0",
#   "psutil==7.2.2",
# ]
# ///
"""Offline PTC Phase 0 measurements. Only run the fixed fixtures below, never user code."""

import argparse
import ast
import asyncio
import json
import os
import platform
import signal
import statistics
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

import psutil
import pydantic_monty as monty

ROOT = Path(__file__).resolve().parents[2]
WORKER = Path(sysconfig.get_path("scripts")) / ("monty.exe" if os.name == "nt" else "monty")
STEPS = 32
BYTES = {"source": 16 * 1024, "step": 256 * 1024, "exchange": 2 * 1024**2, "final": 64 * 1024}
LIMITS = {
    "max_memory": 16 * 1024**2,
    "max_recursion_depth": 64,
    "max_feed_duration_secs": 1.0,
    "max_turn_duration_secs": 0.25,
    "max_suspensions": STEPS,
    "max_total_sleep_secs": 0,
}
POLICY = {
    "datetime": "call_host",
    "random_start": "call_host",
    "sleep": "call_host",
    "process_time": "zero",
}
POOL = dict(binary_path=WORKER, min_processes=0, max_processes=1, request_timeout=2.0)
REPLAY = """
import json
import re
labels = sorted(json.loads('["z","b","a"]'))
errors, refs, lengths = [], [], []
for i in range(32):
    row = call("lookup-1", {"-C": i, "keys": labels, "prior": refs[-1:]})
    if row["is_error"]:
        errors.append(i)
        continue
    lengths.append(len(row["structured"]["data"]))
    if row["resources"]:
        refs.append(row["resources"][0]["ref"])
return {"value": {"errors": errors, "size": sum(lengths),
                  "tags": re.findall("[a-z]+", json.dumps(labels))},
        "resources": refs}
"""


def elapsed(start):
    return round((perf_counter() - start) * 1000, 3)


def encode(value):
    return json.dumps(
        value, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
    ).encode()


def check_size(kind, size):
    if size > BYTES[kind]:
        raise ValueError(f"{kind} exceeds {BYTES[kind]} bytes")
    return size


def fixture(body):
    # Keep the replay corpus deterministic. The sandbox boundary is Monty, not ast.
    check_size("source", len(body.encode()))
    body = textwrap.dedent(body)
    for node in ast.walk(ast.parse(body)):
        if isinstance(node, ast.Import) and all(a.name in {"json", "re"} for a in node.names):
            continue
        if isinstance(node, ast.Import | ast.ImportFrom | ast.Set | ast.SetComp):
            raise ValueError("unsupported fixture construct")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"append", "lower"}:
                continue
            if ast.unparse(node.func) in {
                "call",
                "len",
                "range",
                "sorted",
                "sum",
                "json.loads",
                "json.dumps",
                "re.findall",
            }:
                continue
            raise ValueError(f"unsupported fixture call: {ast.unparse(node.func)}")
    return "def program():\n" + textwrap.indent(body, "    ") + "\nprogram()"


def result(*, content="", error=False, refs=(), **data):
    return {
        "content": content,
        "structured": data,
        "is_error": error,
        "output_truncated": False,
        "resources": [{"ref": ref, "type": "image", "media_type": "image/png"} for ref in refs],
    }


def request(snapshot):
    assert isinstance(snapshot, monty.AsyncFunctionSnapshot)
    assert not snapshot.is_os_function and snapshot.function_name == "call"
    assert snapshot.object_id is None and not snapshot.kwargs
    name, args = snapshot.args
    assert type(name) is str and type(args) is dict
    return [name, args]


async def example():
    doc = (ROOT / "docs/design/OURO-PTC-Design.md").read_text(encoding="utf-8")
    body = doc.split("### 3.2 ", 1)[1].split("```python\n", 1)[1].split("```", 1)[0]
    names = ["a.md", "b.md", "c.md", "d.md", "e.md", "skip.md"]
    outputs = []
    for error in (False, True):
        async with managed_session() as (session, _, advance):
            step = await advance(session.feed_start(fixture(body)))
            assert request(step) == ["Glob", {"path": "docs/specs", "pattern": "*.md"}]
            step = await advance(step.resume({"return_value": result(error=error, matches=names)}))
            if error:
                expected = {"status": "listing_failed", "hits": []}
            else:
                for i, name in enumerate(names[:5]):
                    assert request(step) == ["Read", {"path": "docs/specs/" + name, "limit": 30}]
                    page = result(
                        content="Approval" if i == 0 else "other",
                        error=i == 1,
                        next_offset=20 if i == 2 else None,
                        line_truncated=i == 3,
                    )
                    step = await advance(step.resume({"return_value": page}))
                expected = {
                    "checked": 4,
                    "hits": ["a.md"],
                    "failed": ["b.md"],
                    "incomplete": ["c.md", "d.md"],
                }
            assert step.output == {"value": expected}
            outputs.append(step.output)
    return outputs


async def classify(code, *, clock="wall"):
    # Inspect the first suspension only. Never mount files, supply an OS callback or auto-resume.
    async with managed_session(clock=clock) as (session, _, advance):
        try:
            step = await advance(session.feed_start(code, print_callback=lambda *_: None))
        except monty.MontyRuntimeError as exc:
            return type(exc.exception()).__name__
        if isinstance(step, monty.AsyncFunctionSnapshot):
            return ("os:" if step.is_os_function else "external:") + step.function_name
        if isinstance(step, monty.AsyncNameLookupSnapshot):
            return "lookup:" + step.variable_name
        if isinstance(step, monty.MontyComplete):
            return "ok" if step.output is True else "unexpected output"
        raise AssertionError(type(step))


async def restrictions():
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "synthetic.txt"
        marker.write_text("private fixture", encoding="utf-8")
        checks = {
            "file": f"open({str(marker)!r}).read()",
            "path": f"from pathlib import Path\nPath({str(marker)!r}).read_text()",
            "network": "import socket\nsocket.socket()",
            "environment": "import os\nos.getenv('OURO_MONTY_PROBE')",
            "process": "import subprocess\nsubprocess.getoutput('echo fixture')",
            "host_object": "host",
            "other_function": "other()",
            "clock": "import time\ntime.time()",
            "monotonic": "import time\ntime.monotonic()",
            "date": "from datetime import datetime\ndatetime.now()",
            "entropy": "import os\nos.urandom(1)",
            "random": "import random\nrandom.random()",
            "sleep": "import time\ntime.sleep(1)",
            "async_sleep": "import asyncio\nawait asyncio.sleep(1)",
        }
        observations = {key: await classify(code) for key, code in checks.items()}
        for key, event in observations.items():
            assert event.startswith("os:") or event in {
                "lookup:host",
                "external:other",
                "ModuleNotFoundError",
                "AttributeError",
            }, (key, event)
        assert await classify("import time\ntime.process_time() == time.thread_time() == 0") == "ok"
        assert await classify("print('discard this text')\nTrue") == "ok"
        return observations


async def libraries():
    expressions = {
        "re": "re.findall('[a-z]+', 'a1bc') == ['a','bc']",
        "json": "json.loads(json.dumps([None,True,2])) == [None,True,2]",
        "math": "math.sqrt(9) == 3",
        "collections": "collections.Counter('abb')['b'] == 2",
        "itertools": "list(itertools.chain([1],[2])) == [1,2]",
        "functools": "functools.reduce(lambda a,b:a+b,[1,2]) == 3",
        "statistics": "statistics.median([1,2,3]) == 2",
        "decimal": "decimal.Decimal('0.1') * 10 == 1",
        "csv": "list(csv.reader(['a,b'])) == [['a','b']]",
        "numpy": "numpy.sum([1,2]) == 3",
    }
    events = {name: await classify(f"import {name}\n{expr}") for name, expr in expressions.items()}
    assert events["json"] == events["re"] == "ok"
    return events


async def limits():
    measured = {}
    for kind, body, expected in (
        ("loop", "while True: pass", "TimeoutError"),
        ("heap", "[0] * 10_000_000", "MemoryError"),
        ("recursion", "def f(n): return f(n+1)\nf(0)", "RecursionError"),
    ):
        start = perf_counter()
        outcome = await classify(body)
        assert outcome == expected, (kind, outcome)
        measured[kind] = [outcome, elapsed(start)]
    async with managed_session() as (session, _, advance):
        step = await advance(
            session.feed_start(f"for i in range({STEPS + 1}): call('test', {{'i': i}})")
        )
        for i in range(STEPS):
            assert request(step) == ["test", {"i": i}]
            try:
                step = await advance(step.resume({"return_value": {}}))
            except monty.MontyRuntimeError as exc:
                assert i == STEPS - 1 and "suspension limit" in str(exc)
                measured["suspensions"] = str(exc)
                break
        else:
            raise AssertionError("allowed an extra suspension")
    try:
        start = perf_counter()
        outcome = await classify("while True: pass", clock="cpu")
        assert outcome == "TimeoutError"
        measured["cpu"] = [outcome, elapsed(start)]
    except monty.MontyConfigurationError as exc:
        if sys.platform == "linux" or "CPU execution clock" not in str(exc):
            raise
        measured["cpu"] = str(exc)
    async with managed_session() as (session, _, advance):
        step = await advance(session.feed_start("call('wait', {})"))
        assert request(step) == ["wait", {}]
        await asyncio.sleep(1.1)
        assert (await advance(step.resume({"return_value": 42}))).output == 42
        measured["paused_secs"] = 1.1
    # Isolate the feed clock by tightening it below the turn limit.
    async with managed_session(LIMITS | {"max_feed_duration_secs": 0.05}) as (session, _, advance):
        step = await advance(session.feed_start("call('next', {})\nwhile True: pass"))
        assert request(step) == ["next", {}]
        try:
            await advance(step.resume({"return_value": 1}))
        except monty.MontyRuntimeError as exc:
            assert isinstance(exc.exception(), TimeoutError) and "feed time limit" in str(exc)
            measured["feed"] = str(exc)
        else:
            raise AssertionError("feed time limit not enforced")
    return measured


async def byte_limits():
    # Exercise exact UTF-8 boundaries through the real protocol, with all bytes in structured.
    for name, limit in BYTES.items():
        try:
            check_size(name, limit + 1)
        except ValueError:
            continue
        raise AssertionError(f"oversize {name} accepted")
    chars, extra = divmod(BYTES["final"] - len(encode({"value": ""})), len("界".encode()))
    prefix = (
        'for i in range(8):\n    call("edge", {})\n'
        f'return {{"value":"界" * {chars} + "x" * {extra}}}\n#'
    )
    source = prefix + "x" * (BYTES["source"] - len(prefix.encode()))
    async with managed_session() as (session, _, advance):
        step = await advance(session.feed_start(fixture(source)))
        total = 0
        for _ in range(8):
            call = request(step)
            assert call == ["edge", {}]
            size = BYTES["step"] - len(encode(call)) - len(encode(result(data="")))
            row = result(data="x" * size)
            delta = check_size("step", len(encode(call)) + len(encode(row)))
            total = check_size("exchange", total + delta)
            step = await advance(step.resume({"return_value": row}))
        assert total == BYTES["exchange"]
        assert check_size("final", len(encode(step.output))) == BYTES["final"]
    return BYTES


async def observe_exit(worker):
    """Do not consume the exit status. Monty owns the child even after cancellation."""
    start = perf_counter()
    stopped = None
    async with asyncio.timeout(5):
        while worker.is_running():
            try:
                if stopped is None and worker.status() == psutil.STATUS_ZOMBIE:
                    stopped = elapsed(start)
            except psutil.NoSuchProcess:
                break
            await asyncio.sleep(0.002)
    return {"zombie_observed_ms": stopped, "gone_ms": elapsed(start)}


async def wait_for_cpu(workers):
    if not workers:
        return 0
    ticks = 0
    async with asyncio.timeout(1):
        while True:
            await asyncio.sleep(0.005)
            ticks += 1
            if all(worker.cpu_times().user - initial >= 0.025 for worker, initial in workers):
                return ticks


# Distinguish cancellation from the sandbox's own timeout.
CANCEL_LIMITS = LIMITS | {"max_turn_duration_secs": 1.5, "max_feed_duration_secs": 1.5}


async def native_cancel():
    async with monty.AsyncMonty(**POOL) as pool:
        async with pool.checkout(os_policy=POLICY, limits=CANCEL_LIMITS) as session:
            step = await session.feed_start("call('ready', {})\nwhile True: pass")
            assert request(step) == ["ready", {}]
            worker = psutil.Process(session.worker_pid)
            initial = worker.cpu_times().user
            running = asyncio.ensure_future(step.resume({"return_value": {}}))
            ticks = await wait_for_cpu([(worker, initial)])
            start = perf_counter()
            assert ticks and running.cancel()
            try:
                await running
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("computation did not cancel")
    close_ms = elapsed(start)
    exit_info = await observe_exit(worker)
    return {"ticks": ticks, "close_ms": close_ms, **exit_info}


async def finish_operation(operation, interrupt=None):
    """Let Monty finish its protocol I/O and reap, even through repeated caller cancellation."""
    pending = asyncio.ensure_future(operation)
    try:
        await asyncio.wait((pending,))
    except asyncio.CancelledError:
        # Cancel only the observer. Interrupt once, then let Monty consume the exit status.
        interrupted = False
        try:
            if interrupt and not pending.done():
                interrupted = interrupt()
        finally:
            while not pending.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait((pending,))
            error = pending.exception()
        if error and not (
            interrupted and isinstance(error, monty.MontyCrashedError) and not error.timed_out
        ):
            raise error from None
        raise
    return pending.result()


@asynccontextmanager
async def managed_session(limits=LIMITS, on_open=None, *, clock="wall"):
    stack = AsyncExitStack()

    async def open_session():
        pool = await stack.enter_async_context(monty.AsyncMonty(**POOL, execution_clock=clock))
        session = await stack.enter_async_context(pool.checkout(os_policy=POLICY, limits=limits))
        pid = session.worker_pid
        assert type(pid) is int and pid > 0 and pid != os.getpid()
        worker = psutil.Process(pid)
        assert worker.ppid() == os.getpid()
        if sys.platform == "linux":
            fd = os.pidfd_open(pid)
            stack.callback(os.close, fd)

        def interrupt():
            try:
                if not worker.is_running() or worker.ppid() != os.getpid():
                    return False
                if sys.platform == "linux":
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                else:
                    worker.kill()  # psutil also checks the original process creation time.
                return True
            except ProcessLookupError, psutil.NoSuchProcess:
                return False

        if on_open:
            await on_open(worker)
        return session, worker, lambda op: finish_operation(op, interrupt)

    try:
        yield await finish_operation(open_session())
    finally:
        await finish_operation(stack.aclose())


PHASES = ("startup", "feed", "resume", "suspended")


async def run_fixture(phase, ready, proceed, limits):
    async def opening(worker):
        if phase == "startup":
            # Local checkout spawns synchronously. Pause at handoff, before the first Configure.
            ready.set_result((worker, None))
            async with asyncio.timeout(4):
                await proceed.wait()

    async with managed_session(limits, opening) as (session, worker, advance):
        if phase == "startup":
            raise AssertionError("startup cancellation reached the program")
        if phase == "feed":
            compute = session.feed_start("while True: pass")
        else:
            code = "call('ready', {})" + ("\nwhile True: pass" if phase == "resume" else "")
            step = await advance(session.feed_start(code))
            assert request(step) == ["ready", {}]
            if phase in ("suspended", "survivor"):
                ready.set_result((worker, None))
                await proceed.wait()
                assert phase == "survivor", "cancelled suspension resumed"
                done = await advance(step.resume({"return_value": 42}))
                return done.output
            compute = step.resume({"return_value": {}})
        ready.set_result((worker, worker.cpu_times().user))
        await advance(compute)
        raise AssertionError("computation did not cancel")


async def cancel_group(phases, limits):
    loop = asyncio.get_running_loop()
    concurrent = "survivor" in phases
    ready = {phase: loop.create_future() for phase in phases}
    proceed = {phase: asyncio.Event() for phase in phases}
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        tasks = {
            phase: group.create_task(run_fixture(phase, ready[phase], proceed[phase], limits))
            for phase in phases
        }
        await asyncio.gather(*ready.values())
        workers = {phase: future.result() for phase, future in ready.items()}
        assert len({worker.pid for worker, _ in workers.values()}) == len(phases)
        busy = [entry for entry in workers.values() if entry[1] is not None]
        ticks = await wait_for_cpu(busy)
        assert not busy or ticks > 0
        start = perf_counter()
        for phase, task in tasks.items():
            if phase != "survivor":
                assert task.cancel()
                if concurrent:
                    loop.call_soon(task.cancel)
        if "startup" in proceed:
            proceed["startup"].set()
        targets = [task for phase, task in tasks.items() if phase != "survivor"]
        await asyncio.gather(*targets, return_exceptions=True)
        assert all(task.cancelled() for task in targets)
        duration = elapsed(start)
        assert duration < 1000, f"cancellation took {duration} ms"
        for phase, (worker, _) in workers.items():
            assert worker.is_running() == (phase == "survivor"), (phase, worker)
        if concurrent:
            proceed["survivor"].set()
            assert await tasks["survivor"] == 42
            assert not workers["survivor"][0].is_running()
    return {"ticks": ticks, "cancel_ms": duration, "cancelled": len(targets)}


async def cancellation(case):
    if case == "native":
        return await native_cancel()
    if case in PHASES:
        return await cancel_group((case,), CANCEL_LIMITS)
    # A separate owner must retain its own child and its exact exit status.
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stdin.read(1); sys.exit(37)"],
        stdin=subprocess.PIPE,
    ) as other:
        try:
            limits = LIMITS if case == "stress" else CANCEL_LIMITS
            row = await cancel_group((*PHASES, "survivor"), limits)
            assert other.poll() is None
        finally:
            other.stdin.close()
        assert other.wait(timeout=5) == 37
    return row | {"survivor": 42, "other_exit": 37}


def peak_bytes(process):
    if os.name == "nt":
        return process.memory_info().peak_wset
    if sys.platform == "linux":
        for line in Path(f"/proc/{process.pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
        raise RuntimeError("missing Linux VmHWM")
    # macOS reports bytes, and RUSAGE_CHILDREN is read only after pool shutdown.
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


async def replay(session, case, stop_at, advance):
    if case == "short":
        done = await advance(session.feed_start(fixture("return {'value': 42}")))
        assert done.output == {"value": 42}
        return [], done.output, 0
    step = await advance(session.feed_start(fixture(REPLAY)))
    trace, errors, refs = [], [], []
    total = size = 0
    for i in range(STEPS):
        call = request(step)
        expected = ["lookup-1", {"-C": i, "keys": ["a", "b", "z"], "prior": refs[-1:]}]
        assert encode(call) == encode(expected)
        trace.append(call)
        if i + 1 == stop_at:
            return trace, None, total
        payload = "x" * (252 * 1024 if case == "large" and i < 8 else 1)
        error = i % 7 == 3
        media = [f"{i + 1}/1"] if i in (1, 8, 21) else []
        row = result(error=error, refs=media, data=payload)
        if error:
            errors.append(i)
        else:
            refs.extend(media)
            size += len(payload)
        delta = check_size("step", len(encode(call)) + len(encode(row)))
        total = check_size("exchange", total + delta)
        step = await advance(step.resume({"return_value": row}))
    assert step.output == {
        "value": {"errors": errors, "size": size, "tags": ["a", "b", "z"]},
        "resources": refs,
    }
    return trace, step.output, total


async def measure(case):
    durations, workers, prefixes = [], [], []
    # Approval and two successive questions at the same last call, then completion.
    stops = [STEPS, STEPS, STEPS, None] if case == "waits" else [None]
    for stop_at in stops:
        start = perf_counter()
        async with managed_session() as (session, worker, advance):
            trace, output, total = await replay(session, case, stop_at, advance)
            durations.append(elapsed(start))
            if sys.platform != "darwin":
                workers.append(peak_bytes(worker))
        assert not worker.is_running(), "pool did not reap worker after normal close"
        if stop_at:
            prefixes.append(trace)
    if sys.platform == "darwin":
        import resource

        workers.append(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    assert all(encode(p) == encode(trace) for p in prefixes)
    return {
        "trace": trace,
        "output": output,
        "exchange_bytes": total,
        "elapsed_ms": durations,
        "worker_peak": max(workers),
        "host_peak": peak_bytes(psutil.Process()),
    }


async def run_case(case):
    loop = asyncio.get_running_loop()
    errors = []
    loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
    if case in REPLAY_CASES:
        data = await measure(case)
    else:
        data = await cancellation(case)
    assert not errors, errors
    assert asyncio.all_tasks() == {asyncio.current_task()}, "pending task after close"
    assert not psutil.Process().children(), "unexpected child still present"
    return data | {"seed_check": hash("OURO Phase 0")}


async def stress():
    """Keep a single event loop and host alive across repeated groups of five sessions."""
    process = psutil.Process()
    count = process.num_handles if os.name == "nt" else process.num_fds
    await run_case("stress")
    before = count()
    samples = {}
    rows = []
    for group in range(1, 257):
        rows.append(await run_case("stress"))
        if group == 1 or group % 32 == 0:
            samples[group] = [count(), process.num_threads()]
    if os.name == "nt":
        # Allow Tokio's blocking pool to retire after the last pipe operations.
        for delay, idle in ((11, 11), (21, 32)):
            await asyncio.sleep(delay)
            samples[f"idle_{idle}s"] = [count(), process.num_threads()]
        assert count() <= before and process.num_threads() <= samples[1][1], samples
    else:
        assert count() == before, samples
    durations = [row["cancel_ms"] for row in rows]
    return {
        "groups": len(rows),
        "cancelled": sum(row["cancelled"] for row in rows),
        "median_ms": round(statistics.median(durations), 3),
        "max_ms": max(durations),
        "initial_handles_or_fds": before,
        "handles_or_fds_and_threads": samples,
    }


def sample(case, seed, timeout=30):
    stdout = subprocess.check_output(
        [sys.executable, "-P", "-s", "-X", "utf8", __file__, "--case", case],
        env=os.environ | {"PYTHONHASHSEED": str(seed)},
        timeout=timeout,
    )
    return json.loads(stdout)


def collect(case, samples):
    rows, hashes = [], set()
    for seed in range(samples):
        row = sample(case, seed)
        hashes.add(row.pop("seed_check"))
        if case in REPLAY_CASES:
            current = {key: row.pop(key) for key in ("trace", "output", "exchange_bytes")}
            if seed == 0:
                reference = current
            elif encode(reference) != encode(current):
                raise AssertionError(f"{case}: divergent replay at seed {seed}")
        rows.append(row)
    assert len(hashes) == samples, "child interpreters ignored PYTHONHASHSEED"
    if case == "native":
        durations = [round(row["close_ms"] + row["gone_ms"], 3) for row in rows]
        data = {"over_one_second": sum(value >= 1000 for value in durations)}
    elif case in CANCEL_CASES:
        durations = [row["cancel_ms"] for row in rows]
        data = {"cancelled": sum(row["cancelled"] for row in rows)}
    else:
        durations = [sum(row["elapsed_ms"]) for row in rows]
        data = reference | {
            "worker_peak_mib": round(max(row["worker_peak"] for row in rows) / 1024**2, 2),
            "host_peak_mib": round(max(row["host_peak"] for row in rows) / 1024**2, 2),
        }
    return data | {
        "median_ms": round(statistics.median(durations), 3),
        "max_ms": round(max(durations), 3),
        "samples": rows,
    }


REPLAY_CASES = ("short", "replay", "waits", "large")
CANCEL_CASES = (*PHASES, "concurrent")
CASES = (*REPLAY_CASES, *CANCEL_CASES)


async def check_runtime(report):
    report["example"] = await example()
    report["libraries"] = await libraries()
    report["os_requests"] = await restrictions()
    report["interrupts"] = await limits()
    report["byte_limits"] = await byte_limits()


def qualify(args, report):
    target = f"{platform.system()}-{platform.machine()}"
    if args.expect_platform and args.expect_platform != target:
        raise RuntimeError(f"expected {args.expect_platform}, got {target}")
    packages = {
        name: version(name)
        for name in (
            "pydantic-monty",
            "pydantic-monty-client",
            "pydantic-monty-runtime",
        )
    }
    assert set(packages.values()) == {"1.7.0"}
    assert (
        subprocess.check_output([WORKER, "--version"], text=True).strip() == "monty-runtime 1.7.0"
    )
    report.update(
        packages=packages,
        seeds=list(range(args.samples)),
        limits=LIMITS,
        cancel_control_limits=CANCEL_LIMITS,
        request_timeout=POOL["request_timeout"],
        os_policy=POLICY,
    )
    asyncio.run(check_runtime(report))
    for case in CASES:
        report[case] = collect(case, args.samples)
        summary = {k: v for k, v in report[case].items() if k not in {"trace", "samples"}}
        print(case, summary, file=sys.stderr, flush=True)
    assert report["replay"]["trace"] == report["waits"]["trace"] == report["large"]["trace"]
    assert report["replay"]["output"] == report["waits"]["output"]
    for case in ("waits", "large"):
        del report[case]["trace"]
    report["stress"] = sample("stress", 0, timeout=360)
    print("stress", report["stress"], file=sys.stderr)
    # Keep the unmodified client as a separate control, never a fallback or release path.
    report["native"] = collect("native", args.samples)
    report["native_cleanup_ok"] = report["native"]["over_one_second"] == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=8)
    parser.add_argument("--expect-platform")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--case", choices=(*CASES, "native", "stress"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not __debug__ or sys.version_info[:2] != (3, 14):
        parser.error("requires Python 3.14 with assertions enabled")
    if args.samples < 2:
        parser.error("use at least two hash seeds")
    if args.output and args.output.exists():
        parser.error("choose a fresh report path")
    if args.case:
        print(json.dumps(asyncio.run(stress() if args.case == "stress" else run_case(args.case))))
        return
    report = {
        "profile": "managed",
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "passed": False,
    }
    try:
        qualify(args, report)
        report["passed"] = True
    except Exception as error:
        report["failure"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        text = json.dumps(report, indent=2)
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                file.write(text + "\n")
        else:
            print(text)


if __name__ == "__main__":
    main()
