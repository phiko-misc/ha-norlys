# Security policy

## Reporting a vulnerability

Please report security problems **privately** through GitHub:
**Security → Report a vulnerability** on this repository. Do not open a public issue, and
never include Client IDs, Client secrets, tokens, diagnostics with personal data or charging
locations in a report.

You can expect an answer within a week. Fixes are released as a new version in HACS.

## Supported versions

Only the latest release is supported.

## How the repository is protected

- Every pull request is checked by CodeQL, a dependency review, a secret scan of the full
  history (gitleaks) and an audit of the GitHub Actions workflows (zizmor).
- The *PR guard* check fails when someone other than the owner changes workflows, CODEOWNERS,
  packaging or dependencies, adds a new network host or a risky call to the integration's code,
  or adds a binary file. The owner clears it by approving the latest commit and re-running the
  check.
- All actions are pinned to a full commit SHA and updated by Dependabot; workflows run with
  read-only tokens unless a job needs more.
