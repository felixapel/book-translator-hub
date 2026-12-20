<p align="center">
  <img src="docs/assets/logo.svg" alt="Book Translator Hub mascot: a red-and-white Shiba Inu reading an open book" width="140">
</p>

<h1 align="center">Book Translator Hub</h1>

<p align="center">
  <b>Read DRM-free EPUBs next to their translation, inside the stock Calibre-Web-Automated and Kavita web readers you already run.</b><br>
  Self-hosted. Translated by your own LLM server or a cloud API you choose. No reader fork.
</p>

<p align="center">
  <a href="https://github.com/felixapel/book-translator-hub/releases/latest"><img src="https://img.shields.io/github/v/release/felixapel/book-translator-hub?style=flat-square" alt="Latest release"></a>
  <a href="https://github.com/felixapel/book-translator-hub/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/felixapel/book-translator-hub/ci.yml?branch=main&style=flat-square&label=CI" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue.svg?style=flat-square" alt="License: GPL-3.0"></a>
  <img src="https://img.shields.io/badge/Runtime-Rust-b7410e.svg?style=flat-square&logo=rust&logoColor=white" alt="Rust runtime">
  <img src="https://img.shields.io/badge/Docker-linux%2Famd64-2496ed.svg?style=flat-square&logo=docker&logoColor=white" alt="Docker linux/amd64">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/README.md">Documentation</a> ·
  <a href="docs/reference/compatibility.md">Compatibility</a> ·
  <a href="https://github.com/felixapel/book-translator-hub/discussions">Discussions</a> ·
  <a href="https://github.com/felixapel/book-translator-hub/releases">Releases</a>
</p>

<p align="center">
  <img src="docs/assets/screenshot-cwa-bilingual.png" alt="Stock Calibre-Web-Automated web reader showing Alice's Adventures in Wonderland, each English paragraph followed by its Spanish translation, with the translator toolbar at the bottom" width="100%">
  <br><sub>Real screenshot: the stock CWA 4.0.8 web reader in bilingual mode, English → Spanish, translated by a local Qwen model.
  Book: <i>Alice's Adventures in Wonderland</i> (public domain, Project Gutenberg).</sub>
</p>

## Why Book Translator Hub

- **Your readers stay stock.** A proxy injects one script tag into the stock
  CWA or Kavita page. Upstream images and libraries are never modified, and
  translations are never written back.
- **Your model, your choice.** Use any local OpenAI-compatible server (vLLM,
  Ollama, LM Studio) or a cloud API you trust.
- **Private by default.** No telemetry, ads or accounts. With a local LLM and
  no cloud fallback, book text stays on your network. Provider keys stay on
  the server and never reach the browser.
- **One managed hub.** `btctl` plans, installs, checks and removes CWA,
  Kavita or both in one hardened container on Unraid or Linux with Docker.
- **A lean runtime.** Fresh installs run a Python-free Rust runtime, checked
  for parity against the Python reference on every change.

## Features

- **Three reading modes:** Original, Bilingual (each paragraph followed by its translation) and Translated, cycled from a small floating toolbar.
- **102 target languages:** The source language is detected from book metadata and HTML, with a manual override.
- **Per-book glossary:** Pin how names and terms are translated so they stay consistent across chapters.
- **Visible work first:** The first visible paragraph is sent on its own, and visible paragraphs go ahead of a bounded lookahead window. Latency still depends on the provider, model, network and cache.
- **Layered cache:** An in-memory cache in the browser and a private SQLite (WAL) cache on the server, so a re-read chapter is not translated again. Managed profiles do not store translated text in browser storage.
- **Export:** Save the translated chapter as an EPUB. A partial export shows the translated and missing counts and asks for confirmation first. If the chapter needs several files, download each numbered part in order.
- **Manual activation:** Every book opens with translation off. Book text is sent only after the reader turns a mode on.
- **Text styles:** Default, High contrast and Large text presets for the translations. Overlay animations switch off when the system asks for reduced motion.

## See it in action

<p align="center">
  <img src="docs/assets/reading-modes.webp" alt="The same Alice chapter cycling through Original, Bilingual and Translated modes in the stock CWA web reader" width="100%">
</p>

| Settings menu | Partial export |
|---|---|
| <img src="docs/assets/settings-menu.png" alt="Translator settings menu with source and target language, text style, smooth reading, export and cache controls"> | <img src="docs/assets/partial-export.png" alt="Partial chapter export dialog reporting 17 of 513 paragraphs translated, with download, translate-missing and cancel buttons"> |

<sub>Screenshots from Book Translator Hub v3.0.1 on the Rust runtime, stock CWA web
reader, English → Spanish. Book: an illustrated EPUB edition of <i>Alice's
Adventures in Wonderland</i> (text and Tenniel illustrations are public domain).</sub>

## How it works

```mermaid
flowchart LR
  B["Browser"] --> P["Injection proxy (nginx)"]
  P --> R["Stock CWA or Kavita"]
  P -->|"/bt-api"| A["Translation API (Rust or Python)"]
  A --> L["Local or cloud LLM"]
  A --> C[("Private SQLite cache")]
```

Managed profiles exchange existing CWA or Kavita proof for a short-lived,
opaque translator session. Raw reader credentials are confined to the exact
exchange endpoint; ordinary translation calls never receive them. Do not
publish the API, disable authentication, or add a route that bypasses the
managed proxy. See the [architecture](docs/reference/architecture.md).

## At a glance

| | |
|---|---|
| **Readers** | Stock [Calibre-Web-Automated](https://github.com/crocodilestick/Calibre-Web-Automated) 4.x (`4.0.6` contract reference, `4.0.8` browser-accepted) and stock [Kavita](https://www.kavitareader.com/) `0.9.0.2` / `0.9.1.4`, plus `0.9.2.0` in this checkout only. EPUB web reader only. Manga, PDF and library writeback are not supported. See the [compatibility matrix](docs/reference/compatibility.md). |
| **LLM providers** | Any local OpenAI-compatible server; OpenAI, Anthropic, Gemini, Groq, Together, DeepSeek, MiniMax and OpenRouter; or a custom OpenAI-compatible endpoint. |
| **Installation** | `btctl` universal hub on Unraid or Linux with Docker (CWA, Kavita or both), or the CWA-only Community Applications template on Unraid. |
| **Runtime engines** | Fresh `btctl` installs run the Rust runtime. The 2.5 maintenance line, installs that started on it and the Community Applications image run the Python engine. See [runtime engine selection](docs/install/btctl.md#runtime-engine-selection). |
| **Community Applications image** | `ghcr.io/felixapel/cwa-ebook-translate-plugin`, `linux/amd64`, pinned by digest, with SBOM and provenance attestations. |

## Quick start

**You need:** a Docker host (stock Unraid 7.3.x or Linux with Docker Engine and the Compose plugin, x86_64), a running stock CWA and/or Kavita, and an LLM endpoint or a cloud API key.

The production path is the universal `btctl` hub. It builds an immutable local
image from an exact clean checkout and runs CWA, Kavita or both through one
hardened container, with separate internal API processes, caches, keys and
cookies per reader. Choose a tag from the
[published releases](https://github.com/felixapel/book-translator-hub/releases);
`VERSION` identifies the checked-out source, and `main` may be ahead of the
latest release.

```bash
git clone https://github.com/felixapel/book-translator-hub.git book-translator-hub
cd book-translator-hub
# Select an immutable published tag from the GitHub Releases page before installing.
git switch --detach vX.Y.Z
```

Copy the managed configuration outside the checkout and make it private:

```bash
install -d -m 0700 /absolute/private/path
cp .env.hub.example /absolute/private/path/book-translator-hub.env
chmod 0600 /absolute/private/path/book-translator-hub.env
```

Set each enabled reader's exact container, network, version, public origin and
storage paths, then replace the placeholder provider endpoint and model:

```dotenv
BT_ENABLE_CWA=true
BT_ENABLE_KAVITA=true
LLM_PROVIDER=local
LLM_MODEL=local-model
LLM_API_KEY=
BT_LOCAL_URL=http://local-llm:8000/v1/chat/completions
```

A named cloud provider uses its fixed HTTPS endpoint and a server-side API key;
review its privacy and quota implications first. A ChatGPT, Codex, Gemini or
Antigravity consumer subscription is not an API credential. Then run:

```bash
./btctl plan --env /absolute/private/path/book-translator-hub.env
./btctl install --env /absolute/private/path/book-translator-hub.env --yes
./btctl doctor --env /absolute/private/path/book-translator-hub.env
```

`plan` validates and reports the intended resources without changing the
reader or deployment state, `install` commits state only after live
postconditions pass, and every `doctor` check must report `ok`. Open your reader through the
configured public origin, open an EPUB and click **Original** on the toolbar
to switch modes.

Stock Unraid requires root, Bash, Docker and a full checkout including `.git`.
It does not require host Python, host Git or NerdTools to run `./btctl`; the
launcher uses a temporary containerized operator when needed. Linux hosts use
`BT_INSTALL_PROFILE=compose-existing`. The full walkthrough and the split
profile are in the [`btctl` guide](docs/install/btctl.md); provider changes,
upgrades and rollback are in [lifecycle and recovery](docs/operations/lifecycle.md).

**Coming from the 2.5 line?** An existing install keeps the Python engine
until you convert it with the journaled `switch-engine` command or reinstall
from a current checkout; see [lifecycle and recovery](docs/operations/lifecycle.md).

**Community Applications:** a separate CWA-only profile with a digest-pinned
image; search for **book-translator-hub** in the Apps tab and read the
[Community Applications guide](docs/install/community-applications.md) first.

## Documentation

| Install | Operate | Reference |
|---|---|---|
| [Universal CWA and Kavita hub](docs/install/universal-hub.md) | [Lifecycle and recovery](docs/operations/lifecycle.md) | [Compatibility](docs/reference/compatibility.md) |
| [Managed `btctl` install](docs/install/btctl.md) | [Troubleshooting](docs/operations/troubleshooting.md) | [Configuration](docs/reference/configuration.md) |
| [Kavita managed install](docs/install/kavita.md) | | [Architecture](docs/reference/architecture.md) |
| [Community Applications](docs/install/community-applications.md) | | [Decisions (ADRs)](docs/decisions/README.md) |
| [Authentik integration](docs/install/authentik.md) | | [Documentation map](docs/README.md) |

## Community and support

- **Questions and setup help:** [GitHub Discussions](https://github.com/felixapel/book-translator-hub/discussions). The [support guide](.github/SUPPORT.md) lists what to include and what is out of scope.
- **Bugs and feature requests:** the [issue forms](https://github.com/felixapel/book-translator-hub/issues/new/choose). Start bug reports with `./btctl doctor --json` on managed installs.
- **Security:** report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
- **Contributing:** read [CONTRIBUTING.md](CONTRIBUTING.md) and the [development guide](docs/maintainers/development.md) first.

## Sponsors

Book Translator Hub is free GPL-3.0 software with no telemetry, ads or
subscription, maintained independently. If it helps your reading, you can
support hardware for E-Ink device testing and local GPU benchmarks:

<p align="center">
  <a href="https://github.com/sponsors/felixapel">
    <img src="https://img.shields.io/badge/Sponsor%20on-GitHub%20Sponsors-ea4aaa?style=for-the-badge&logo=github&logoColor=white" alt="GitHub Sponsors">
  </a>
  &nbsp;&nbsp;
  <a href="https://ko-fi.com/felixapel">
    <img src="https://img.shields.io/badge/Support%20on-Ko--fi-ff5e5b?style=for-the-badge&logo=kofi&logoColor=white" alt="Support on Ko-fi">
  </a>
</p>

The project is not affiliated with or endorsed by CWA, Kavita, Calibre, Google
or any LLM provider. See [LICENSE](LICENSE) for the license text.
