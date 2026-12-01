# Security policy

Keyladder holds provider API keys and controls spending, so security reports are welcome and taken seriously.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **"Report a vulnerability"** button on the
repository's Security tab (private vulnerability reporting). Do not open a public issue for a
security problem.

Useful things to include:

- the Keyladder version or commit;
- your configuration, with every secret removed (database type, remote access on or off, proxy setup);
- steps to reproduce, and what you expected to happen;
- the impact as you understand it.

Never send real provider keys, virtual keys, master keys or database files. If a reproduction needs
a credential, use the mock upstream (`keyladder mock-upstream`) or the demo mode (`keyladder serve --demo`).

## Supported versions

Keyladder is pre-1.0. Only the latest release and `main` receive security fixes.

## Scope

In scope:

- the gateway process;
- the bundled dashboard;
- the CLI;
- the official Docker image and compose file.

Some examples of what counts:

- reading a stored provider secret through any API, log, trace, export or error message;
- a virtual key reaching the control plane, or a session reaching the data plane;
- admitting a request past a hard limit, or spending on a paid model without the documented opt-ins;
- SSRF through provider base URLs;
- CSRF, XSS or session fixation in the dashboard;
- authentication bypass or privilege escalation.

Out of scope:

- vulnerabilities in upstream providers;
- deployments that disable the documented safety switches (for example `KEYLADDER_INSECURE_HTTP=true`
  on an untrusted network);
- denial of service from a client that already holds a valid virtual key and stays within its limits.

The design and its known limitations are described in [docs/security/threat-model.md](docs/security/threat-model.md).

## If you run Keyladder and something went wrong

Incident runbooks for operators (a leaked provider key, a leaked virtual key, a stolen dashboard
session, unexpected spend, data loss or corruption, a compromised provider, a dependency advisory) are
in [docs/operations.md](docs/operations.md#incident-runbooks). Each starts with the step that stops the
damage. How to verify a release image and its SBOM and provenance: [docs/release.md](docs/release.md#verifying-a-release).
