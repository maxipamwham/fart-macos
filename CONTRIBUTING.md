# Contributing to F.A.R.T.

A useful contribution can be a reproducible bug report, a clearer paragraph in the guide, a compatibility test or a code change. For suspected vulnerabilities, use [SECURITY.md](SECURITY.md).

## Report an ordinary bug

Search the [issue tracker](https://github.com/maxipamwham/fart-macos/issues) first. Give the source tag or commit, macOS version, processor, memory, feature and exact steps. Describe what you expected and what happened. For AI issues, include the model name, file variant, provider and whether a vision projector was selected.

Use invented filenames and content. A small sample such as a text file containing “Pier inspection, 8 April” is enough for many reports. Remove names, home paths and identifiers from screenshots and logs. Never attach a real archive.

## Set up a local test

Fork the repository and work on a branch. Use a disposable Mac account when possible. A normal server launch can reopen the last database used by another checkout. Check Settings before registering anything.

From the repository root on a Mac with Python 3.13 installed, run

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-core.txt
.venv/bin/python -m pip check
.venv/bin/python -B -Walways::ResourceWarning -m unittest discover -s tests
```

Some tests start temporary loopback listeners. For manual testing, quit any existing F.A.R.T. server on port 8766, then run `.venv/bin/python -B app/server.py`. See the [setup guide](README.md#development-setup) for optional processing dependencies.

## Submit a change

- Keep the change focused. Explain the user problem, the proposed behavior and any effects on stored data. For schema changes, document backup and recovery.
- Add a regression test for a bug. Test with synthetic data. Keep original evidence separate from generated content and preserve links to sources.
- Update affected documentation and the Unreleased section of the [changelog](CHANGELOG.md).
- Review `git diff --cached` and `git status --short`. Check that intended new files are tracked and that no archives, credentials, private paths, models or generated exports are staged.
- Open a pull request against `main`. Include test results, environment, limitations and any manual verification still needed.

Submit only material you have permission to share under the [project license](LICENSE), AGPL-3.0-only. Identify third-party material, its origin, license and changes. Disclose substantial AI assistance and review the output yourself.
