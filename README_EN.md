<div align="center">
  <img src="./SmsWorkbench/Assets/black-kitten.png" width="140" alt="GPT-Register-Tool logo" />
  <h1>GPT-Register-Tool</h1>
  <p><strong>A Windows desktop workbench for ChatGPT account registration, email OTP, account management, and payment-link extraction</strong></p>
  <p>
    <a href="./README.md">简体中文</a> · <a href="./README_EN.md">English</a>
  </p>

  [![CI](https://github.com/2951461586/GPT-Register-Tool/actions/workflows/ci.yml/badge.svg)](https://github.com/2951461586/GPT-Register-Tool/actions/workflows/ci.yml)
  [![Latest Release](https://img.shields.io/github/v/release/2951461586/GPT-Register-Tool?logo=github&color=6A20D0)](https://github.com/2951461586/GPT-Register-Tool/releases)
  [![License: MIT](https://img.shields.io/github/license/2951461586/GPT-Register-Tool?color=22C55E)](./LICENSE)
  [![GitHub Stars](https://img.shields.io/github/stars/2951461586/GPT-Register-Tool?logo=github)](https://github.com/2951461586/GPT-Register-Tool/stargazers)
  [![GitHub Downloads](https://img.shields.io/github/downloads/2951461586/GPT-Register-Tool/total?logo=github&color=0EA5E9)](https://github.com/2951461586/GPT-Register-Tool/releases)
  [![Buy me AI tokens](https://buymeatokens.com/api/badge/2951461586?style=flat)](https://buymeatokens.com/2951461586?ref=badge-gpt-register-tool)

  <p>
    <img src="https://img.shields.io/badge/Windows-10%2F11-0078D4?logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/.NET-10-512BD4?logo=dotnet&logoColor=white" alt=".NET 10" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Rust-Native%20FFI%20%26%20PyO3-CE422B?logo=rust&logoColor=white" alt="Rust Native FFI & PyO3" />
  </p>
</div>

## Introduction

**GPT-Register-Tool** is a Windows desktop workbench built on **WPF (.NET 10), Python 3.12+, and native Rust** for end-to-end ChatGPT account automation and operations:

- **Registration & OTP**: Dual-lane registration (built-in protocol + browser drivers), unified multi-provider email OTP and SMS verification, resumable checkpoints, and HTTP 200 AT verification.
- **Account & Payment Workflows**: Liveness probing, layered 401 recovery, offline JWT inspection, Plus & GPT Team 5-seat trial detection, native Team hosted checkout extraction, protocol card payment, unified external paylink-server integration, and Codex / CPA / SUB2API import-export.
- **Native Performance & Local-First Data**: In-process Rust Sentinel VM (zero Node.js dependency) paired with [5 domain PyO3 extensions (88 hot-path units)](docs/current/rust-acceleration.md); sharded configs, sessions, and runtime state stay local and Git-ignored.

Current release notes: [v2027.01.01](./docs/releases/release-v2027.01.01.md) (Happy New Year!)

## Sponsor

| Sponsor | Banner & Introduction |
| :--- | :--- |
| PepeIP | <a href="https://app.pepeip.com/login?ref=YR6T"><img src="./docs/sponsors/pepeip.jpg" width="1024" alt="PepeIP proxy" /></a><br>**[PepeIP](https://app.pepeip.com/login?ref=YR6T)** Offers dedicated static IPs and focuses on residential proxy services for account management, web automation, and data collection, with customizable IPs and enterprise direct-purchase discounts. |
| 2chat.cc | <a href="https://2chat.cc/register?aff=4GAFVGKUWLAK"><img src="./docs/sponsors/2chat.png" width="1024" alt="2chat.cc" /></a><br>**[2chat.cc](https://2chat.cc/register?aff=4GAFVGKUWLAK)** One endpoint for mainstream AI models. Unified API access, flexible token relay, simple and efficient, no downgrade, GPT from 0.07x. [Learn more about 2chat.cc](https://2chat.cc/register?aff=4GAFVGKUWLAK) |
| IPOasis | <a href="https://www.ipoasis.com/?utm_source=github&utm_medium=sponsor&utm_campaign=github_sponsor&utm_content=GPT-Register-Tool"><img src="./docs/sponsors/ipoasis.png" width="1024" alt="IPOasis global proxy" /></a><br>**[IPOasis](https://www.ipoasis.com/?utm_source=github&utm_medium=sponsor&utm_campaign=github_sponsor&utm_content=GPT-Register-Tool)** Covers 195+ countries and regions with 80M+ IPs across rotating residential, static residential, mobile, and datacenter proxies. With flexible geo-targeting, customizable plans, and stable connections for account management, web automation, and data collection, [start your free IPOasis trial](https://www.ipoasis.com/?utm_source=github&utm_medium=sponsor&utm_campaign=github_sponsor&utm_content=GPT-Register-Tool) to unlock reliable global proxy resources. |
| Browser302 | <a href="https://browser302.com/?ref=0a1860d671cd05b69e&lang=en&utm_source=github&utm_medium=sponsor&utm_campaign=gpt_register_tool"><img src="./docs/sponsors/browser302.png" width="1024" alt="Browser302 Cloud Anti-Detect Browser" /></a><br>**[Browser302 Cloud Anti-Detect Browser](https://browser302.com/?ref=0a1860d671cd05b69e&lang=en&utm_source=github&utm_medium=sponsor&utm_campaign=gpt_register_tool) × [Proxy302 Global Residential Proxies](https://proxy302.com/?ref=0a1860d671cd05b69e&utm_source=github&utm_medium=sponsor&utm_campaign=gpt_register_tool)** 195+ country sticky dynamic & dedicated static residential IPs paired with C++-patched Chromium 159 cloud containers (Win32 Direct3D11, 0 Runtime.enable leak, ?humanize=guard kinematics) over 1-line Stealth CDP with 0 MB local RAM. First month Pro for $5 with code `XMAS5`. |

[![Buy me AI tokens](https://buymeatokens.com/api/badge/2951461586)](https://buymeatokens.com/2951461586?ref=badge)

## Interface Overview

<div align="center">
  <img src="./docs/assets/ui-overview-workbench.jpg" alt="GPT-Register-Tool Dark Mode Workbench Overview" width="100%" />
  <br><br>
  <img src="./docs/assets/ui-overview-themes.jpg" alt="GPT-Register-Tool Dual-Theme & Bilingual Interface Overview" width="100%" />
</div>

## Highlights

| Area | Core Capabilities |
| --- | --- |
| **Dual-lane registration & OTP** | Built-in protocol lane + browser drivers (Playwright / Camoucat / Roxy / Cloak / Browser302 cloud browser), unified ReMail / Smailr / CFWorker / Graph / IMAP / Gmail / iCloud mailbox pools, multi-vendor SMS (SMSBower / HeroSMS / Grizzly / NexSMS), pulse scheduling, checkpoint resume, and HTTP 200 AT verification |
| **Protocol consistency & isolation** | Per-account sticky proxy binding, GeoIP-aligned locale & timezone headers, in-process Sentinel token minting, three-hop network preflight, and 403/429 circuit protection before consuming mailboxes or OTPs |
| **Account health & governance** | Session JSON + SQLite dual index; concurrent liveness probing, offline JWT lightweight inspection (`--inspect-accounts`), layered 401 relogin recovery, auto 2FA enrollment, Plus & GPT Team 5-seat trial detection, and Codex / CPA / SUB2API import-export |
| **16 payment methods & card engine** | 14 methods routed via `sms_tool/pay_link/extract_server.py` to an external Paylink Extraction Server (`upi` runs in-process via `native_upi` in `sms_tool/upi_link` since 2026-12-23) (client only: bring your own API base and CDK — see [Paylink Extraction Server](docs/current/paylink-extract-server.md); query the remaining CDK quota from the Payment link extraction window or `python -m sms_tool --extract-server-quota`; optional third-party **Seashore one-stop** adapter (`protocol_payments.seashore_server`, UPI task exchange, not the `/api/v1/extract` contract — `python -m sms_tool --seashore-quota`, section 6 of the same doc; only intercepts methods on the `extract_server` adapter)), plus native in-process GPT Team 5-seat trial checkout (`team_trial`) and non-CAPTCHA Stripe `cs_` / ChatGPT `oaics_` protocol card payment (stopping safely on 3DS challenges) |
| **Native Rust acceleration** | `native/sentinel_vm/` compiles to an in-process `sentinel_vm.dll` FFI with **zero Node.js dependency**; 5 domain PyO3 extensions (88 `rust-anything` units) accelerate 199 hot CPU functions with 0 `unsafe` and 0 MinGW runtime DLLs; see [Rust acceleration](docs/current/rust-acceleration.md) |
| **Modern desktop workbench** | Light / Dark / System theme modes and Chinese / English UI switching; live throughput & failure-class metrics bar, collapsible log/task drawer, inline proxy-pool speed testing, system tray & `Ctrl+Alt+R` hotkey, and one-click workspace backup/restore |

## Architecture Overview

<div align="center">
  <img src="./docs/assets/architecture-overview.jpg" alt="GPT-Register-Tool System Architecture Overview" width="100%" />
</div>

- **Five inward-only layers**: Surface → CLI / Command Adapters → Application Workflows → Provider / Driver / Persistence Adapters → Stdlib-only Foundation Kernel (`sms_tool/kernel/`), governed by `scripts/layer_manifest.json`.
- **Dual read/write IPC**: `PythonBackendClient` runs write workflows over versioned `@@SMSWORKBENCH_V2@@` envelopes (passing proxy credentials via environment variables rather than `argv`), while `DesktopReadClient` queries a resident side-effect-free JSONL snapshot server.
- **Native Rust core & CI gates**: `native/sentinel_vm/` provides the in-process Sentinel VM FFI; 5 consolidated domain PyO3 crates (88 `rust-anything` units) under `rust/` accelerate 199 hot functions (32,252 recorded cases 100% matched, 0 `unsafe`; all 88 single-unit bridge crates pass upstream `rust-anything gate` recorded + held-out fuzz checks), guarded end-to-end by pre-commit and GitHub Actions CI ratchets.

See [architecture and boundaries](docs/architecture.md), [desktop UI architecture](docs/current/ui-architecture.md), [Rust acceleration](docs/current/rust-acceleration.md), and [directory map](docs/directory-map.md).

## Installation

### Requirements

- Windows 10/11 x64.
- Python 3.12 or later (matches the interpreter pinned in `scripts/runtime_manifest.json`; 3.10/3.11 were never verified by any gate).
- .NET 10 Desktop Runtime; the .NET 10 SDK is required when building from source.
- **No Node.js required**: Sentinel runs in-process via the bundled Rust FFI library (`sms_tool/sentinel/runtime/sentinel_vm.dll`). A Rust toolchain is only needed if you rebuild `native/sentinel_vm/` or `rust/*-rs/` from source.
- Playwright Chromium (optional) for browser-assisted PayPal workflows and browser registration.

### Installation

Download the latest installer or portable archive from [GitHub Releases](https://github.com/2951461586/GPT-Register-Tool/releases), or build the desktop application from source:

```powershell
git clone https://github.com/2951461586/GPT-Register-Tool.git
cd GPT-Register-Tool
python -m pip install -r requirements.txt -c constraints.txt
python -m sms_tool --init-config
powershell -ExecutionPolicy Bypass -File .\SmsWorkbench\build_dotnet.ps1
.\dist\net10\SmsWorkbench.exe
```

The supported desktop build command is `SmsWorkbench/build_dotnet.ps1`. Its output is written to `dist/net10/SmsWorkbench.exe`.

### Configuration ownership

The active configuration lives in `proxy.json`, `runtime.json` and
`payment.json`. If any shard exists, only existing shards are merged, in that
order. Legacy `config.json` is used and migrated only when no shards exist.
Do not edit a legacy file expecting it to override active shards.

`config_schema.json` is a shared ownership manifest, not JSON Schema. Runtime
validation remains in Python config/driver preflight. Local configuration files
contain credentials and must stay ignored. See
[configuration ownership](docs/current/configuration.md).

Desktop icons come from [tabler-icons](https://github.com/tabler/tabler-icons) v3.50.0
(MIT License). The path data is copied verbatim from the upstream outline SVGs, and each
key in `SmsWorkbench/Themes/Glyphs.xaml` names the icon it came from.

## License And Responsible Use

Released under the **MIT License**; the full text is in [LICENSE](LICENSE).

Use this project only with authorization and in compliance with applicable service terms, regional laws, and organizational policies. You are responsible for third-party mailbox, proxy, SMS and payment costs, account security, and data compliance; the sample configuration contains no real credentials.
