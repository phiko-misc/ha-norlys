# Security policy

## Reporting a vulnerability

Please report security problems **privately** through GitHub's form:
<https://github.com/phiko-misc/ha-norlys/security/advisories/new>. Do not open a public issue, and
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
- Every job records its outgoing network connections (StepSecurity Harden-Runner, audit
  mode), and OpenSSF Scorecard rates the repository's practices weekly.
- CI installs its Python packages only from lock files with hashes.
- The parser of Norlys's web page, the only website content the integration reads, is fuzzed
  with Atheris on every pull request and longer once a week (`fuzz/`).

## Verifying a release

HACS installs `norlys_public_charging.zip` from the release. The zip is built by the *Release*
workflow from the tagged commit, and GitHub signs where it was built. To check a downloaded
zip:

```bash
gh attestation verify norlys_public_charging.zip --repo phiko-misc/ha-norlys
```

The release also has `norlys_public_charging.zip.sha256` with the zip's checksum.

## For the maintainer

- Sign commits and release tags (SSH or GPG key added to GitHub as a *signing key*), and turn
  on *Require signed commits* in the ruleset for `main`.
- Protect `main` (no force pushes or deletion, pull requests with the required checks) and
  `v*` tags (no updates or deletion) with rulesets.
- Keep the Actions policy *Allow PR guard* (Settings → Actions → Policies), which allows the
  `pull_request_target` event for `.github/workflows/pr-guard.yml` only. GitHub blocks that
  event by default in public repositories, and without the policy the PR guard does not start.
- Use two-factor authentication with a passkey or an authenticator app.
