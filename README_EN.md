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
- **Native Performance & Local-First Data**: In-process Rust Sentinel VM (zero Node.js dependency) paired with [5 domain PyO3 extensions (91 hot-path units)](docs/current/rust-acceleration.md); sharded configs, sessions, and runtime state stay local and Git-ignored.

Current release notes: [v2026.12.19](./docs/releases/release-v2026.12.19.md)

## Sponsor

### PepeIP

<a href="https://app.pepeip.com/login?ref=YR6T"><img width="1024" height="120" alt="PepeIP proxy" src="./docs/sponsors/pepeip.jpg" /></a>

[PepeIP](https://app.pepeip.com/login?ref=YR6T) offers dedicated static IPs and focuses on residential proxy services for account management, web automation, and data collection, with customizable IPs and enterprise direct-purchase discounts.

### IPOasis

<img width="1024" height="120" alt="IPOasis global proxy" src="./docs/sponsors/ipoasis.png" />

[IPOasis](https://www.ipoasis.com/?utm_source=github&utm_medium=sponsor&utm_campaign=github_sponsor&utm_content=GPT-Register-Tool) covers 195+ countries and regions with 80M+ IPs across rotating residential, static residential, mobile, and datacenter proxies.<br>
With flexible geo-targeting, customizable plans, and stable connections for account management, web automation, and data collection, [start your free IPOasis trial](https://www.ipoasis.com/?utm_source=github&utm_medium=sponsor&utm_campaign=github_sponsor&utm_content=GPT-Register-Tool) to unlock reliable global proxy resources.

### Oxylabs

<a href="https://oxylabs.go2cloud.org/aff_c?offer_id=7&aff_id=2970"><img width="728" height="90" alt="Oxylabs" src="./docs/sponsors/oxylabs.png" /></a>

- [Oxylabs Global](https://oxylabs.go2cloud.org/aff_c?offer_id=7&aff_id=2970): 100M+ residential IPs, 2M+ datacenter IPs and 4G mobile proxies across 195+ countries/regions, with country and city-level targeting for account registration, cross-border operations and data collection.
- [Oxylabs China](https://oxylabs.go2cloud.org/aff_c?offer_id=17&aff_id=2970): residential, datacenter and mobile proxies for the China market with a Chinese dashboard for localized onboarding.

### Tencent Cloud International

<a href="https://www.tencentcloud.com/act/pro/cps?intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd"><img width="1024" height="120" alt="Tencent Cloud International" src="./docs/sponsors/tencentcloud.png" /></a>

- [Featured cloud deals](https://www.tencentcloud.com/act/pro/cps?intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): Lighthouse, CVM cloud servers, databases and more at limited-time prices from $1.68/month.
- [Site-wide promo hub](https://www.tencentcloud.com/act/pro/promo?intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): lightweight servers, object storage, agent development platform and more in one place.
- [Lighthouse](https://www.tencentcloud.com/act/pro/lighthouse?from=30720&intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): new-customer pricing up to 80% off, one-click OpenClaw deployment, 200Mbps unmetered plans.
- [CVM cloud servers](https://www.tencentcloud.com/act/pro/cvm?from=30721&intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): exclusive first-order pricing, 22 regions and 64 availability zones, high-network-performance instances, year-round savings for new and existing users.
- [EdgeOne edge security & acceleration](https://www.tencentcloud.com/act/pro/edgeone_anniversary?from=30722&intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): global acceleration covering mainland China, platform-level DDoS protection and baseline WAF, unmetered traffic.
- [COS object storage](https://www.tencentcloud.com/act/pro/cos?from=30723&intl_cps_key=1ef7cc91a00afa2cf91a74f54572c7dd): free 50GB standard storage for 6 months, free image/media/document processing quotas, resource packs up to 75% off.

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
| **Dual-lane registration & OTP** | Built-in protocol lane + browser drivers (Playwright / Camoucat / Roxy / Cloak), unified ReMail / Smailr / CFWorker / Graph / IMAP / Gmail / iCloud mailbox pools, multi-vendor SMS (SMSBower / HeroSMS / Grizzly / NexSMS), pulse scheduling, checkpoint resume, and HTTP 200 AT verification |
| **Protocol consistency & isolation** | Per-account sticky proxy binding, GeoIP-aligned locale & timezone headers, in-process Sentinel token minting, three-hop network preflight, and 403/429 circuit protection before consuming mailboxes or OTPs |
| **Account health & governance** | Session JSON + SQLite dual index; concurrent liveness probing, offline JWT lightweight inspection (`--inspect-accounts`), layered 401 relogin recovery, auto 2FA enrollment, Plus & GPT Team 5-seat trial detection, and Codex / CPA / SUB2API import-export |
| **16 payment methods & card engine** | 15 Plus methods routed via `sms_tool/pay_link/extract_server.py` to an external Paylink Extraction Server (client only: bring your own API base and CDK — see [Paylink Extraction Server](docs/current/paylink-extract-server.md); query the remaining CDK quota from the Payment link extraction window or `python -m sms_tool --extract-server-quota`; optional third-party **Seashore one-stop** adapter (`protocol_payments.seashore_server`, UPI task exchange, not the `/api/v1/extract` contract — `python -m sms_tool --seashore-quota`, section 6 of the same doc)), plus native in-process GPT Team 5-seat trial checkout (`team_trial`) and non-CAPTCHA Stripe `cs_` / ChatGPT `oaics_` protocol card payment (stopping safely on 3DS challenges) |
| **Native Rust acceleration** | `native/sentinel_vm/` compiles to an in-process `sentinel_vm.dll` FFI with **zero Node.js dependency**; 5 domain PyO3 extensions (91 `rust-anything` units) accelerate 204 hot CPU functions with 0 `unsafe` and 0 MinGW runtime DLLs; see [Rust acceleration](docs/current/rust-acceleration.md) |
| **Modern desktop workbench** | Light / Dark / System theme modes and Chinese / English UI switching; live throughput & failure-class metrics bar, collapsible log/task drawer, inline proxy-pool speed testing, system tray & `Ctrl+Alt+R` hotkey, and one-click workspace backup/restore |

## Architecture Overview

<div align="center">
  <img src="./docs/assets/architecture-overview.jpg" alt="GPT-Register-Tool System Architecture Overview" width="100%" />
</div>

- **Five inward-only layers**: Surface → CLI / Command Adapters → Application Workflows → Provider / Driver / Persistence Adapters → Stdlib-only Foundation Kernel (`sms_tool/kernel/`), governed by `scripts/layer_manifest.json`.
- **Dual read/write IPC**: `PythonBackendClient` runs write workflows over versioned `@@SMSWORKBENCH_V2@@` envelopes (passing proxy credentials via environment variables rather than `argv`), while `DesktopReadClient` queries a resident side-effect-free JSONL snapshot server.
- **Native Rust core & CI gates**: `native/sentinel_vm/` provides the in-process Sentinel VM FFI; 5 consolidated domain PyO3 crates (91 `rust-anything` units) under `rust/` accelerate 204 hot functions (27,620 recorded cases 100% matched, 0 `unsafe`; all 91 single-unit bridge crates pass upstream `rust-anything gate` recorded + held-out fuzz checks), guarded end-to-end by pre-commit and GitHub Actions CI ratchets.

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
