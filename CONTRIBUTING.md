# Contributing

Thanks for looking. mock-acme is the code between the mocks: worked integrations,
kept in one place so that there is one copy of each. Everything below follows from
that.

## What the project values

These are not style preferences; they decide what gets merged.

**Over HTTP, as the real thing would.** Every module talks to the mocks over HTTP
and imports none of them, as it would talk to a real SAP system and a real bank.

**SAP and the bank are the record.** What a module must not get wrong, that an
invoice is posted once and paid once, has to survive a restart and a lost answer.
So it asks the system that knows, and does not trust its own memory.

**Say what went wrong.** A refusal, an error and a host that does not answer are
reported in words against the item they are about. None of them stops a run half
way, and none is silent.

**Say what is known to be wrong.** It is in the README, under
[Known to be wrong](README.md#known-to-be-wrong).

**No dependencies.** The Python standard library, nothing else.

## Getting set up

```bash
git clone https://github.com/rseufert/mock-acme
cd mock-acme
python3 -m pip install -e ".[test]"                # the four mocks, for the tests
python3 -m unittest discover -s tests -t . -v
PAYMENT_RUN_FORMAT=nacha python3 -m unittest -v tests.test_payment_run
```

Python 3.8 or newer, so avoid syntax that is newer than that. Importing `tests`
starts the four mocks, each on a port the operating system chose, and stops them
afterwards. [`tests/__init__.py`](tests/__init__.py) says how to point the tests at
a mock that is already running.

## What a good pull request looks like

- **A branch and a pull request.** `main` takes neither a push nor a merge that
  has not passed `CI passed`.
- **One change.** Small, focused pull requests are easier to take than large
  ones. If you are unsure whether something fits, open an issue first.
- **A test against the mocks, that fails without the change.** Not a stand-in for a
  mock, unless the point is an answer no mock will give.
- **The fault in the right repository.** If a mock answers wrongly, the fix and its
  issue belong there, and not in a workaround here.
- **The README kept true**, and a line in [`CHANGELOG.md`](CHANGELOG.md) under
  `## [Unreleased]` when the package behaves differently.
- **No new dependencies.** See above.
- **A commit message that says what changed and why.** The why is the part a
  reader cannot reconstruct. Wrap at 72 characters.

**Merging.** The maintainer merges, after CI is green. **Squash is the only merge
method here**: one commit per pull request on `main`, so a change is reverted with
one revert and a bisect lands on a whole change. A squash writes a *new* commit,
so `git branch --merged` does not list a squashed branch; its pull request says
whether it was merged.

## Reporting a fault

Say which module, which versions of the mocks, and what each side held afterwards:
the invoice in SAP, the payment at the bank. A few lines that start the mocks and
show it are worth more than a description.

Anything that could be a vulnerability goes to [`SECURITY.md`](SECURITY.md) first,
and not into a public issue.

## Releasing (maintainer)

The steps are in the README, under [Releasing](README.md#releasing). A `v*` tag
cannot be moved or deleted afterwards.

## Licence

By contributing you agree that your work is licensed under the
[MIT Licence](LICENSE), like the rest of the project.
