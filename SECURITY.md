# Security and responsible reporting

Build 29 is designed for one trusted Mac account. Use the latest public revision when checking a problem. The project has no long-term support or response-time commitment.

## Report a security problem

1. Open the [repository Security tab](https://github.com/maxipamwham/fart-macos/security). If **Report a vulnerability** is available, use it to contact the maintainer privately.
2. If private reporting is unavailable, ask **@maxipamwham** through an existing private channel. If none is available, open a [GitHub issue](https://github.com/maxipamwham/fart-macos/issues) asking only for a confidential contact method. Wait for a private channel before sharing details.
3. In private, include the release or commit, macOS version, Intel or Apple silicon, affected feature, observed impact and the smallest reproduction using invented data. Say whether the built-in engine or another local provider was involved.

Do not post sensitive details in issues, pull requests or public comments. Exclude archive databases, real research, identifying paths, tokens and unredacted logs. See [GitHub’s reporting instructions](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability).

## Reduce exposure

- Keep the archive and model servers on loopback. Do not expose them through port forwarding, tunnels or a reverse proxy. Other local processes may reach these services.
- Leave network sharing off unless needed. If pairing a browser, verify the certificate fingerprint on the Mac and stop sharing after review. The reader can see the entire archive.
- Use a separate account for sensitive work on a shared Mac. Protect backups and exports as carefully as the originals.
- Use trusted model publishers and current document and media tools. A matching checksum establishes file identity. It cannot establish safety.
- Before testing unfamiliar material, use a disposable archive and copies of files you have permission to inspect.

If you suspect unintended access, stop the affected services, restrict access to shared copies and preserve relevant records privately. Consult [Privacy](PRIVACY.md) for storage locations.
