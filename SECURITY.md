# Security

Stop Time handles a parent's portal password and a child's bus
location, so security reports are welcome.

## Reporting a problem

Use GitHub's **Report a vulnerability** button on this repository's
Security tab. That opens a private report only the maintainer can see. Please
don't open a public issue for a security problem, and don't include real
account details, student information, or locations in a report.

This is a one-person side project, so there is no response-time promise, but
reports are read.

## What the project is designed to protect

- Your portal password is passed only to the data-source adapter you
  configure, in memory. On a Mac it lives in the Keychain; elsewhere it lives
  in a file only your user can read. It is never written to config, logs, or
  command-line arguments.
- The bundled HTTP helper refuses redirects. An adapter you write is
  responsible for sending credentials only to your own portal over HTTPS.
- The collector only reads. The data-source interface has no way to change
  anything in a portal.
- The parent page publishes a reduced snapshot (times and states, no
  coordinates, names, or IDs) behind a shared access code.
