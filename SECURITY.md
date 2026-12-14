# Security policy

`anarchy-bot-sdk` is an **unofficial** SDK for the Anarchy Bot API v1 and is not affiliated with or
endorsed by Anarchy.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Use the private vulnerability reporting
feature of the repository host (GitHub: *Security → Report a vulnerability*) or contact the maintainers
through the private channel listed on the repository profile. Include the SDK version, Python version,
a minimal reproduction and the impact. We aim to acknowledge reports within 3 business days and to ship
a fix or mitigation for confirmed high-severity issues within 14 days.

Never include real bot tokens or webhook secrets in a report. If you believe a token leaked, rotate it
immediately in *Settings › Developers* (the old token stops working at once).

## Supported versions

| Version | Supported |
|---------|-----------|
| 0.1.x   | yes       |

## What the SDK defends against

See [`docs/security.md`](docs/security.md) for the threat model, the controls (token redaction, no redirects,
HMAC verification with replay protection, SSRF-safe media handling, bounded queues and payloads, fail-closed
authorization helpers) and the residual risks. Applications remain responsible for authorizing who may
command their bot, for storing as little chat content as possible, and for deleting stored content when a
`message.deleted` event arrives.

## Scope

Vulnerabilities in the Anarchy service itself must be reported to Anarchy, not to this project.
