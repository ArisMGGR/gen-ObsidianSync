# Security Policy

## Reporting a vulnerability

Please **do not** open a public issue for a security problem.

Report it through GitHub's private vulnerability reporting: go to the
[Security tab](https://github.com/ArisMGGR/gen-ObsidianSync/security/advisories/new)
and open a draft advisory. That keeps the report private until a fix is out.

This is a hobby project maintained by one person; expect a reply within a week.

A useful report says what an attacker can do, not just what looks wrong: the
affected version or commit, the steps to reproduce, and the impact you think it
has. Proof-of-concept code is welcome.

## Supported versions

Only the latest commit on `main` is supported.

## Out of scope

- Notes are copied as they are, without encryption. Anyone who has the USB
  drive can read the vault on it; use BitLocker To Go if that matters to you.
- The app works on local folders only and makes no network connections.
- Findings that require an attacker to already have write access to your user account or to the vault folders.
- See the Limitations section of the [README](README.md).
