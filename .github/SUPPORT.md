# Getting help

Book Translator Hub is maintained by one person in their spare time. There is
no paid support or response-time guarantee, but clear reports get answered
first.

## Start with the documentation

- [Documentation map](../docs/README.md) — every install, operations and
  reference guide.
- [Troubleshooting](../docs/operations/troubleshooting.md) — symptom-led
  diagnosis and safe evidence collection.
- [Compatibility matrix](../docs/reference/compatibility.md) — supported reader
  versions, hosts, engines and providers.

## Where to ask

| You have | Go to |
|---|---|
| A question about installing, configuring or using the project | [Discussions Q&A](https://github.com/felixapel/book-translator-hub/discussions/categories/q-a) |
| A reproducible bug | [Bug report](https://github.com/felixapel/book-translator-hub/issues/new?template=bug_report.yml) |
| An idea or a missing workflow | [Feature request](https://github.com/felixapel/book-translator-hub/issues/new?template=feature_request.yml) or [Discussions Ideas](https://github.com/felixapel/book-translator-hub/discussions/categories/ideas) |
| A security vulnerability | The private channel in [SECURITY.md](../SECURITY.md), never a public issue |

## What to include

- The exact tag or commit you installed from, the install path and the runtime
  engine (Rust or Python).
- The reader and its exact version, your host, browser and LLM provider.
- For managed installs, the failed checks from `./btctl doctor --json`.

Remove cookies, tokens, provider keys, book text, public IPs and private paths
before posting anything.

## Out of scope

DRM-protected books, manga and PDF reading, writing translations back into
the library, forked reader frontends and consumer chat subscriptions used as
API credentials are outside the supported boundary. See the
[compatibility matrix](../docs/reference/compatibility.md) for the exact
boundary.
