# LexQ Python SDK

The Python client for the [LexQ](https://lexq.io) execution API, to be published on PyPI.
It will need Python 3.11 or later and nothing outside Python's standard library.

**In development. There is nothing to install yet.**

Your backend sends facts, such as an order's amount, and LexQ evaluates your rules and
returns the decision. This package will make that call, with four safeguards:

- Every call has a deadline that covers its retries.
- An attempt that times out or hits a temporary error is sent again with the same
  `Idempotency-Key`. If LexQ has already finished an earlier attempt successfully, it
  returns that result instead of running the decision again. In an organization that
  uses [Fail-open](https://docs.lexq.io/glossary#billing-and-infrastructure), LexQ keeps
  running calls when an outage stops it from checking whether another request holds the
  key. A retry that arrives then, while an earlier attempt is still running or after
  that attempt failed, runs the decision again and is billed again.
- A circuit breaker stops calling LexQ for a while when calls keep failing.
- Every call requires a fallback: the decision your service uses when the call fails.

[spec/SPEC.md](spec/SPEC.md) spells out each safeguard and how the package reads
LexQ's responses. It is an unchanged copy of one version of the LexQ SDK specification.
[CONTRACT.md](CONTRACT.md) says which version that is, where the package does not yet do
what that version says, and how the specification maps onto Python.

To check that the copies in `spec/` match the SHA-256 values in `spec/spec.lock`, and
that `CONTRACT.md` names the version the lock records, run
`python scripts/check_spec.py` from the repository root with Python 3.11 or later.

To build the package and run its tests, run these from the repository root in a virtual
environment with Python 3.11 or later:

```sh
python -m pip install --no-deps -r requirements/build.txt
python -m build --no-isolation
python -m pip install --no-deps --no-index --find-links dist --force-reinstall lexq
python -m unittest discover -s tests
```

The tests import the installed package, so build and install it again after a change to
`src/`. To write `src/lexq/_contract.py` again from `spec/values.json`, run
`python scripts/generate_contract.py` from the repository root.

Run the client on a server. It will refuse to start in a web page that runs Python
through Pyodide, and in iOS and Android apps built with Python 3.13 or later, where the
API key would reach everyone who uses the page or the app. Keep it out of a desktop app,
and out of a mobile app built with Python 3.11 or 3.12, for the same reason.

Until the first release, the [Execution API reference](https://docs.lexq.io/api/execution)
shows how to call the API, and
[When LexQ Is Slow or Unavailable](https://docs.lexq.io/api/execution#when-lexq-is-slow-or-unavailable)
covers what to do when a call fails.

## Maintenance

I'm Sanghyun Park, and I maintain this package. I write most of it with AI coding
tools, mainly Claude Code. I decide each change, read every commit and diff before I
push it, and merge every pull request myself. Dependabot pushes its own branches to
propose new versions of the CI actions and of the packages pinned under `requirements/`,
and I read those changes before I merge them.
The rules for changing the package are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Security

Report a vulnerability privately, as described in [SECURITY.md](SECURITY.md).

## License

[Apache-2.0](LICENSE)
