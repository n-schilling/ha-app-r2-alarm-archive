# R2 Alarm Archive

[![Release](https://img.shields.io/github/v/release/n-schilling/ha-app-r2-alarm-archive)](https://github.com/n-schilling/ha-app-r2-alarm-archive/releases)
[![CI](https://github.com/n-schilling/ha-app-r2-alarm-archive/actions/workflows/ci.yaml/badge.svg?branch=main)](https://github.com/n-schilling/ha-app-r2-alarm-archive/actions/workflows/ci.yaml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Home Assistant app](https://img.shields.io/badge/Home%20Assistant-app-41BDF5?logo=homeassistant&logoColor=white)
![Supports aarch64](https://img.shields.io/badge/aarch64-yes-green.svg)
![Supports amd64](https://img.shields.io/badge/amd64-yes-green.svg)

A Home Assistant app that keeps the alarm log outside the house: it follows the log in the recorder and puts every entry into a Cloudflare R2 bucket, adds a snapshot of states and camera pictures whenever the alarm panel changes or an automation asks for one, and writes a summary of each day. Objects are created once and never overwritten; an optional free tier guard keeps the whole Cloudflare account 10 % below the limits of R2's free tier. A read-only page of its own in Home Assistant shows the archive, its days, snapshots and pictures, and the free tier in detail, without going to the Cloudflare dashboard.

Requires Home Assistant 2026.12 or later.

## Screenshots

The page looks like Home Assistant's settings, takes over the theme in use and speaks the language of Home Assistant's interface (German or English). The data in the pictures is made up for these pictures.

<img src="docs/screenshots/overview.png" alt="Overview, the first of three tabs centred in the header: status and free tier usage of the account and the bucket" width="700">

<img src="docs/screenshots/details.png" alt="Details: archived days as a table grouped by month" width="700">

<img src="docs/screenshots/alarm-filter.png" alt="Details filtered to days with an alarm" width="700">

<img src="docs/screenshots/day.png" alt="One day: log, snapshots and summary file" width="700">

<img src="docs/screenshots/snapshot.png" alt="A snapshot of an alarm: change, picture series of two cameras and the states" width="700">

<img src="docs/screenshots/queue.png" alt="Queue: objects waiting for R2" width="700">

<img src="docs/screenshots/overview-dark.png" alt="Overview in dark mode" width="700">

<img src="docs/screenshots/overview-phone.png" alt="Overview on a phone, with the menu button and the tabs at the bottom" width="300"> <img src="docs/screenshots/day-phone.png" alt="One day on a phone" width="300">

## Overview

```mermaid
flowchart LR
    log["logbook.log entries<br>of log_entity"] --> follow
    panel["alarm_control_panel<br>changes"] --> follow
    request["event<br>r2_alarm_archive_snapshot"] --> follow
    cams["camera pictures,<br>states and history"] --> follow
    subgraph app["R2 Alarm Archive app"]
        follow["follow Home Assistant"] --> queue["queue in /data"]
        queue --> guard{"free tier<br>guard"}
        summary["daily summary<br>00:05"]
        page["web page<br>(ingress)"]
    end
    guard --> bucket[("Cloudflare R2 bucket<br>protokoll/ snapshots/<br>zusammenfassung/")]
    bucket --> summary --> bucket
    bucket --> page
    analytics["Cloudflare API<br>usage, token"] --> guard
    app --> mqtt["MQTT entities:<br>Archiving, R2 connection,<br>Queue, Free tier …"]
    mqtt --> auto["Your automations"]
```

How the log, snapshots, summaries and the free tier guard work is in [the documentation](r2_alarm_archive/DOCS.md); changes are in the [changelog](r2_alarm_archive/CHANGELOG.md).

## Installation

1. Add the repository to your Home Assistant instance:

   [![Add the repository to My Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fn-schilling%2Fha-app-r2-alarm-archive)

   Or add it manually: **Settings → Apps → Install app → ⋮ → Repositories**, then paste:

   ```text
   https://github.com/n-schilling/ha-app-r2-alarm-archive
   ```

2. Install **R2 Alarm Archive** from the app store.
3. Prepare Cloudflare and Home Assistant as in [Requirements](r2_alarm_archive/DOCS.md#requirements), fill in the options and start the app.

## Development

The app is a Python package in [`r2_alarm_archive/rootfs/usr/lib/r2_archive`](r2_alarm_archive/rootfs/usr/lib/r2_archive); the page's look comes from the stylesheet shared by these apps, [`ha.css`](r2_alarm_archive/rootfs/usr/local/share/ha-app/ha.css), its language from the script shared by them, [`ha-lang.js`](r2_alarm_archive/rootfs/usr/local/share/ha-app/ha-lang.js), and its place in Home Assistant's frame (narrow, a phone's notch, the menu button) from [`ha-frame.js`](r2_alarm_archive/rootfs/usr/local/share/ha-app/ha-frame.js); all three stay identical in every app.

```bash
python3.15 -m venv .venv
.venv/bin/pip install --require-hashes -r r2_alarm_archive/requirements.txt
.venv/bin/pip install -r requirements_test.txt
scripts/check.sh
```

`scripts/check.sh` runs what CI runs (changelog, links of the documents, shellcheck, ruff, strict typing with mypy (`mypy.ini`; needs [uv](https://docs.astral.sh/uv/)), tests with their coverage threshold, and when Docker runs the image built and started, the AppArmor test and the Page check; `--no-image` skips those). The AppArmor test, `tests/apparmor.sh`, starts the image under the app's profile against stand-ins for the Supervisor, Home Assistant, R2 and the MQTT broker (`tests/apparmor_standin.py`), lets it archive a log entry and a snapshot, open its page and stop, and fails on any DENIED line of the kernel for the profile; a copy of the profile without the rule for `/data` must make it fail. Without AppArmor in the kernel (Docker Desktop) it runs the same without the profile; CI runs it with the profile on both architectures. The Page check and the screenshots are one script, `scripts/screenshots.py` (see its header for the setup): it starts the built image in a throwaway container with made-up data (`scripts/demo.py`), opens the page with headless Chromium as Home Assistant's ingress would, and checks every page in light, dark and at phone width: the top bar as Home Assistant's own pages draw it (the menu button, shown on a phone; the name, hidden beside the tabs; the tabs centred in the header with the right one active and at the bottom on a phone, *As of* stamp, refresh, settings link with `target="_top"` and the slug), Home Assistant's part of the frame (a stand-in plays it: no kiosk mode on a wide screen; on a phone with a notch and a home bar kiosk mode, no bar of Home Assistant above the app, the top bar from the top and 56 px plus the notch, the bottom bar clear of the home bar, the menu button opening the sidebar), that a tab keeps its address over a reload and back, the version line, and no console errors or CSP violations. With `--out docs/screenshots` it also draws the screenshots. The page check is not part of CI: run `scripts/check.sh` before a release that changes the page.

The image's packages are listed in [`requirements.in`](r2_alarm_archive/requirements.in); [`requirements.txt`](r2_alarm_archive/requirements.txt) pins them and everything they pull in with their hashes, and the image installs it with `--require-hashes`. After changing `requirements.in`, run `uv pip compile requirements.in --generate-hashes --universal --python-version 3.15 -o requirements.txt` in `r2_alarm_archive`.

Releases: work on `dev`, raise `version` in `r2_alarm_archive/config.yaml` and add its section to the changelog. CI runs on `dev` (amd64 and aarch64 each on a runner of its own kind); once it is green, push that commit to `main`. CI does not run again there: the release workflow checks that CI passed for the commit, then tags the version and publishes the release with that section.

## Support

Questions, bugs and ideas: [open an issue](https://github.com/n-schilling/ha-app-r2-alarm-archive/issues/new/choose) in this repository. Security problems: see [SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE)
