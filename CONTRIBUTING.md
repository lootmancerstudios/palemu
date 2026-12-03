# Contributing to Palemu

Thanks for helping. Bug reports, fixes, games that need work and clearer docs are all welcome.

## Reporting a problem

Open an [issue](https://github.com/lootmancerstudios/palemu/issues) and include:

- what you did, what you expected, and what happened instead;
- the file `palemu report` makes (or About Palemu › Troubleshooting in the app): your system,
  graphics and logs in one file, without your name or the computer's.

A security problem goes to [SECURITY.md](SECURITY.md) instead, not to a public issue.

## Working on the code

Palemu is Python 3 with GTK 4 for the app. The parts:

- `palemu/daemon/`: the system service (root) that builds and runs devices in LXC containers;
- `palemu/session/`: what runs as you while a device's window is open, including the Wayland proxy
  that draws the window, the toolbar and the game controls;
- `palemu/gui/`: the app; `palemu/cli/`: the `palemu` command; `palemu/mcp/`: the agent server;
- `scripts/`: the installer, setup and uninstaller; `tests/unit/`: the tests.

Run the tests (no root, no running device needed):

```bash
python3 -m unittest discover -s tests
```

Changes to `palemu/session/` and the app can be tried on a device from your checkout, without
installing:

```bash
PYTHONPATH=$PWD python3 -P -m palemu start 1
```

Changes to `palemu/daemon/` need an install from your checkout (`sudo sh scripts/install.sh`),
since the daemon runs as root.

## Pull requests

- One change per pull request, against `main`, with tests for what it fixes or adds.
- Follow [docs/style.md](docs/style.md): short functions, plain names, type hints, comments that
  say why.
- Every file starts with `# SPDX-License-Identifier: GPL-3.0-or-later`; by contributing you agree
  your work is published under the GPL 3.0 or later, like the rest of Palemu.
- Commit messages say what changed and why, in plain words. Add a line to the `Unreleased`
  section of `CHANGELOG.md` for anything a user would notice.
- Check your commits carry the e-mail address you want public (GitHub's no-reply address works).

