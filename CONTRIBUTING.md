# Contributing to DupFinder

Thanks for helping!

1. Fork the repo and create a branch from `main`.
2. Set up the dev environment (see "Development" in the README).
3. Add or update tests for your change. `pytest` must pass, and so must
   `ruff check .` and `ruff format --check .`.
4. Open a pull request describing what changed and why.

Ground rules:

- DupFinder must never delete or modify user files without an explicit, clearly labelled
  user action. Deletions always go through the trash (`agent/dupfinder_agent/trash.py`) with
  its re-verification steps. Apart from that, the only thing it writes to a drive is the
  `.dupfinder` folder (drive marker and trash).
- Keep the agent free of heavy dependencies; it runs on people's PCs.
- New source files start with `# SPDX-License-Identifier: Apache-2.0`.

By contributing, you agree that your contributions are licensed under the Apache License 2.0
(see section 5 of the [LICENSE](LICENSE)).
