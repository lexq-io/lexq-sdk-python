# Contributing

These rules cover every change to this repository. What the package must do is in the
LexQ SDK specification, copied into [spec/SPEC.md](spec/SPEC.md), and how it does that
in Python is in [CONTRACT.md](CONTRACT.md). The repository holds the client, its contract
tests, and the values in `src/lexq/_contract.py`, which is generated from
`spec/values.json` and `pyproject.toml`. `.github/workflows/release.yml` uploads a tagged
version to PyPI.

- No test calls LexQ, and a test that needs a server uses a fake one. A change to how a
  call is sent or read also gets one real call against a live tenant before it lands.
  Outputs pasted into the README or comments come from a real run, and the pull request
  says which run.
- Sanitize pasted output. API keys, tenant IDs, user IDs, and personal data become
  placeholders. Apart from those, decision payloads stay exactly as they came back.
- Response types list only the fields LexQ sends, taken from the Execution API
  reference and a real response. What the client's own result adds is in
  [Returning a decision](spec/SPEC.md#returning-a-decision).
- `spec/` holds `SPEC.md` and `values.json`, unchanged copies of one version of the
  specification, and `spec.lock`, which records that version and the SHA-256 of each
  copy. Never edit these files by hand. To report a problem in the specification, open
  an issue in this repository. Maintainers replace the three files together when the
  package moves to another version of the specification, in one pull request that also
  names that version in `CONTRACT.md` and either changes the code and the tests to match
  or lists in `CONTRACT.md` what the code does not do yet. CI fails when `spec/` does
  not hold exactly the three files, when one of them is not a regular file, when a
  copy's SHA-256 differs from the lock, or when `CONTRACT.md` names a version other than
  the lock's, names the lock's more than once, or leaves it out. Any string written like
  `v1.2.3` counts as a version, even one meant as a tag of this package.
- `spec/values.json` holds the LexQ enums and constants the specification uses, the
  error codes it names, and the defaults. From it, `scripts/generate_contract.py` writes
  every default and the LexQ constants the script lists into `src/lexq/_contract.py`,
  and the tests fail when that file is not what the script writes. Never edit that file
  by hand. When a new version of the specification adds a default, the script and the
  tests fail until the script lists that default.
- The package uses only Python's standard library. Add a runtime dependency only with a
  reason in the pull request. Every dependency ships into every customer's server, and
  pip installs one version of each package per environment, so the version a
  customer's application already pins can replace the one this package was tested with.
- A tool that builds or tests the package goes in a file under `requirements/` with
  every package it needs, each pinned to one version with the SHA-256 of each of its
  files, and the pull request that adds it says why it is needed.
  `requirements/build.txt` holds the tools that build the package and the packages they
  need, and `requirements/typecheck.txt` the type checkers that `scripts/check_types.py`
  runs and the packages they need. The one tool outside those files is the system's
  `openssl` command, which pip cannot install and which the HTTPS tests run to make a test
  certificate authority.
- Errors and logging follow [Errors](spec/SPEC.md#errors) in the specification.
- Publish only from a tag. Raise `version` in `pyproject.toml` inside the pull request,
  where a reviewer sees it beside the change that justifies it, and run
  `scripts/generate_contract.py`, which copies it into `src/lexq/_contract.py` for the
  `User-Agent` the client sends. Point the README's links to this repository's files at
  the new tag too, because PyPI shows each version's README as that version's page.
  After the merge, once CI has passed on the commit that the merge adds to main, push
  the matching `v<version>` tag on that commit. The release workflow checks that CI
  passed on the tagged commit, that main holds it, and that the tag names the version in
  `pyproject.toml`. It then builds and tests that version and uploads it to PyPI as a
  trusted publisher once a maintainer approves the run in the `pypi` environment.
  Approve a run only for a tag you pushed, and only after its build job shows that the
  three checks passed. Never upload a build by hand. PyPI never accepts a file name
  twice, even after the file is deleted, so a mistake is fixed only by releasing another
  version.
- Pick the version number by what breaks. A change is breaking when a call that used
  to work now fails or does something else. That includes removing or renaming an
  option, changing its type, making an optional argument required, narrowing the
  values it accepts, and changing a safeguard in a way a caller notices. Breaking
  changes also include changing a return type, which can fail a caller's type check
  even where the code still runs, and adding a value to a `Literal` type, which fails the
  type check of code that handles every value and calls `assert_never` on the rest.
  Raising the minimum Python version is breaking too. Before `1.0.0`, a breaking change
  raises the minor number. From `1.0.0` on, it raises the major.
- Link only to lexq.io, docs.lexq.io, and public repositories.
- Commit messages take the form `type: description`.

Run commands and supported Python versions belong in the README and `pyproject.toml`.
