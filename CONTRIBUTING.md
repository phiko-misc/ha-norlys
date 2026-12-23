# Contributing

Bug reports, ideas and pull requests are welcome, in English or Danish.

## Reporting a bug or suggesting a change

Open an [issue](https://github.com/phiko-misc/ha-norlys/issues). For a bug, include the version
of the integration and of Home Assistant, what you expected, what happened, and the relevant log
lines. Never include Client IDs, Client secrets, tokens, account details or charging locations.

Report security problems privately instead, as described in [SECURITY.md](SECURITY.md).

## Pull requests

1. For anything larger than a small fix, open an issue first so the approach can be agreed on.
2. Fork the repository, make the change on a branch and open a pull request against `main`.
3. The checks must pass, and the owner reviews and merges the pull request. Changes to
   workflows, packaging and dependencies are flagged for extra review.

What a change must meet:

- **Tests:** new functionality and bug fixes come with automated tests. A test for a bug fix
  must fail without the fix.
- **Style:** `ruff check .` and the type check `mypy` report nothing.
- **Panel:** `npm test` in `tests/panel` passes (see the README).
- **Language:** the user interface, code and documentation are in English. The guide also has a
  Danish version (`docs/guide.da.md`); keep the two in step.
- **Data:** only the documented Monta Public API is used. Missing information is never turned
  into 0, and test data must be made up or free of personal data.
- **Changelog:** describe changes that users notice in `CHANGELOG.md`.

How to install the dependencies and run the tests is described in the
[README](README.md#development-and-tests).
