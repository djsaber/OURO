# Developer tools

Run tools from the repository root with the locked uv environment. Use a disposable OURO home and keep generated reports outside the source tree.

- [Benchmarks](benchmarks/README.md) measure execution, storage, and terminal responsiveness. Record the platform, workload, and sample count.
- [Protocol probes](probes/README.md) can contact live services. Check the target, account, and potential charges before opting in.
- [Distribution check](check_distribution.py) verifies installed packages, CLI entry points, and theme availability in an isolated environment.

Offline measurements describe the tested environment. Check terminal behavior and external services separately.
