# Changelog

All notable changes to this app are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the app uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- The example automation for broken archiving in the documentation clears its notification once archiving works again, keeps it while the app is stopped, and catches up at the start of Home Assistant

## [1.5.8] - 2026-12-30

### Fixed

- After a restart of the MQTT broker the app connects again within seconds. Before, it noticed the lost connection only when the next value changed, and Home Assistant kept showing the last values, even if the app had ended meanwhile. The archive itself was not affected

## [1.5.7] - 2026-12-30

### Changed

- The app's folder is mapped with the current type `app_config`, so the Supervisor no longer warns about the legacy type `addon_config`. The folder and its files stay the same; the documentation and the queue page now call it `/app_configs`, as the Supervisor does. Some apps still show it as `/addon_configs`

## [1.5.6] - 2026-12-22

### Fixed

- A damaged entry of the queue is found at the start of the app: every field of its description and the size of its content are checked, and a bad one goes to the quarantine with the reason in the log. Before, a wrong value (e.g. an invalid day) was noticed only later, where it could stop uploads or summaries. The other entries go on as usual
- An entry that cannot be read because of a disk error is no longer taken for a damaged one, and no longer ends the app: it stays in the queue, the log says so, and the app reads it again every 5 minutes. After 15 minutes *Archiving* turns off, as for every object that waits too long
- An entry that cannot be moved to the quarantine (e.g. a full disk) stays in the queue instead of ending the app
- A new entry in the quarantine no longer replaces an older one of the same number
- Objects still waiting from version 0.1.0 are uploaded instead of going to the quarantine

## [1.5.5] - 2026-12-22

### Fixed

- A damaged state file (`state.json` in the app's data folder, e.g. after a failing disk) no longer keeps the app from starting: the app writes a warning to its log, keeps the old file as `state.json.broken`, starts with an empty state and reads from the bucket what is archived already. Before, some damage ended the app at every start, some showed only later, and a file that was no valid JSON was replaced without a word
- A state file that is there but cannot be read (e.g. a disk error) is no longer overwritten with an empty one: the app says so in its log and stops

## [1.5.4] - 2026-12-22

### Fixed

- The page and the text log in a ZIP export show the right times also while Home Assistant is not connected yet after a start of the app: in the time zone Home Assistant last had. Before, the ZIP's text log took the time zone of the app's container and the page showed UTC without saying so. Until the app has reached Home Assistant for the first time, the times are in UTC, and the page and the text log say so

## [1.5.3] - 2026-12-21

### Changed

- Base image `home-assistant/base-python:3.15-alpine3.24-2026.11.1` (bashio 0.20.0; Python, Alpine and s6-overlay unchanged)
- Python packages: `idna` 3.22, `multidict` 7.3.0
- The description of the option `api_token` names what the token is for: the free tier guard, its own expiry and the log line about the bucket's rules (which the app does not check)

### Fixed

- A message from Home Assistant that is no valid JSON no longer stops the app: the connection counts as lost and the app connects again, as after a restart of Home Assistant. Before, closing that connection raised the error a second time and ended the app

## [1.5.2] - 2026-12-02

### Security

- The page uses `X-Forwarded-Prefix` only when it is exactly an ingress path (`/api/hassio_ingress/<token>`); the check before also let a value like `//host` through, which would have made the page's links point to another host. Only Home Assistant's ingress proxy reaches the page and sets this header itself, so this was not open to anyone else

## [1.5.1] - 2026-12-02

### Removed

- The old addresses of the views, `/overview`, `/details` and `/queue`, no longer lead to `?tab=`; they answer 404. Bookmarks of them from before 1.3.3 need the start page's address

### Security

- The page uses the ingress path of `X-Forwarded-Prefix` in its links only when it is a plain path, as the other apps do; any other value leaves the links relative to the page. It was escaped before, and still is

## [1.5.0] - 2026-12-02

### Changed

- Requires Home Assistant 2026.12 or later
- The page takes its ingress path from the `X-Forwarded-Prefix` header, which Home Assistant's ingress proxy sends since 2026.12, and no longer from `X-Ingress-Path`, which Home Assistant has deprecated and drops in 2027.12

## [1.4.0] - 2026-11-17

### Changed

- The page looks like Home Assistant's own pages and the integrations' pages: on a phone without Home Assistant's extra bar, with the menu button, the views at the bottom and clear of the notch. On a wide screen the views sit centred in the header, each with its icon, and the header shows no icon or name beside them; on a phone (Home Assistant's narrow, below 870 px) the menu button opens Home Assistant's sidebar and the views are a bar at the bottom, kept clear of the home bar. The frame comes from the script shared by all apps, `ha-frame.js`, inline in the page's one script (still allowed by its hash alone)

## [1.3.4] - 2026-11-17

### Security

- The page and its data are never kept by the browser (`Cache-Control: no-store`); only the app's icon and the archived files (pictures and meta files, which never change once uploaded) may stay in its private cache for a day
- The security headers (content security policy, `nosniff`, referrer policy) are on every answer of the page, now also on the day's ZIP download, redirects, errors and refused requests

## [1.3.3] - 2026-11-17

### Changed

- The page's views are in the address as `?tab=overview`, `?tab=details` and `?tab=queue` on the start page, as in the other apps; the old addresses (`/overview`, `/details?month=…`, `/queue`) lead there, and a day's back arrow returns to its month with the new address
- The page uses the shared stylesheet of the apps (`ha.css`) with the header's icon, tabs and bottom bar; the page's own copy of those rules is gone. The look stays the same

## [1.3.2] - 2026-11-14

### Changed

- Home Assistant pulls the app's image from the GitHub Container Registry (`ghcr.io/n-schilling/{arch}-r2-alarm-archive`) instead of building it on your machine: installing and updating are faster, and a backup of the app no longer contains the image (about 81 MB), only its data. The release workflow builds the image for both architectures and pushes it before it tags the version. Restoring a backup pulls the image of the backed-up version, so it needs the registry

## [1.3.1] - 2026-11-11

### Changed

- Python 3.15 base image (home-assistant/base-python 3.15-alpine3.24)
- paho-mqtt 2.2.0

## [1.3.0] - 2026-11-11

### Changed

- The page's views are tabs in the top bar, right after the app's icon and name, styled like Home Assistant's tabs (the active one underlined), as on the pages of the other apps and integrations of this kind; the start page is the first tab, *Overview*, and the address names the tab (`/overview`, `/details`, `/queue`), so a reload or the back button stays on it. On a phone the tabs are a bar at the bottom of the page, icon over name. The menu page is gone; the app's options stay behind the gear on the right
- The top bar shows the app's own icon left of its name, served by the page itself
- The Page check also checks the icon (loaded, 24 px), the tabs (labels, the active one, in the row of the name on desktop, at the bottom on a phone), that a tab goes to its own address and that a reload and back keep it

### Removed

- The badges that counted problems and waiting objects in the menu; the overview shows both

## [1.2.1] - 2026-11-11

### Changed

- The page speaks the language of each viewer's Home Assistant interface (German or English), as the other apps of this kind do, no longer only Home Assistant's configured language: it reads the user's language from Home Assistant around its frame, keeps it in a cookie for the app's ingress path and reloads once when it changes. Without that cookie it follows Home Assistant's configured language as before
- CI builds and tests aarch64 natively on an arm64 runner instead of emulating it, and no longer runs a second time on `main`: the release workflow starts on the push to `main` and checks that CI passed for that commit before it tags

## [1.2.0] - 2026-11-11

### Added

- CI job *Page*: the built image with made-up data in a throwaway container, the page opened as Home Assistant's ingress would and checked in light, dark and at phone width (top bar, version line, no console errors or CSP violations); `scripts/check.sh` runs it too, and the same script draws the screenshots

### Changed

- Every page of the web page has the same top bar as the other apps of this kind: the app's name (a back arrow and the title on a subpage), the time the data were read (*As of*), a refresh button and a gear to the app's options in Home Assistant
- The day's ZIP download is a button under the day's summary instead of an icon in the top bar
- The start page is titled with the app's name, *R2 Alarm Archive*

## [1.1.1] - 2026-11-11

### Security

- The archive no longer runs as root, but as a user of its own, to which the app hands its data folder and its folder in `/addon_configs` on start
- A narrower AppArmor profile: only the capabilities, networks, programs and paths the app uses, tested on a real installation

## [1.1.0] - 2026-11-10

### Added

- The web page shows the app and its version at the bottom of every page
- `scripts/check.sh` runs the CI checks locally; `scripts/screenshots.py` makes the screenshots with made-up data

### Changed

- The bucket's lifecycle and lock rules are the Cloudflare account's business, not the app's: the app no longer checks them against options, and logs what it finds as one INFO line (with `api_token`). The options `retention_*` and `lock_*`, the entity *Bucket rules differ* and the bucket rules on the overview are gone; Home Assistant removes the entity by itself
- The web page uses the stylesheet shared by these apps, with Home Assistant 2026.11's look: colors, cards, top bar, alerts
- Requires Home Assistant 2026.11 or later; the base image is pinned by version and digest (`base-python:3.14-alpine3.24-2026.11.0`) and Dependabot proposes new ones
- The image installs its Python packages only with the hashes pinned in `requirements.txt` (made from `requirements.in` with `uv pip compile`), so a build gets exactly the files reviewed
- Snapshots no longer keep access tokens (`access_token`, `entity_picture`) in the attributes of the states and the panel
- The camera pictures of a snapshot are taken at the same time; a series keeps its interval however long a picture takes
- A ZIP export is built in a temporary file and streamed, reads R2 a few objects at a time and does not empty the page's cache; it needs the free tier guard's room for all its reads up front
- The free tier guard keeps counting its own operations until Cloudflare's analytics show them (10 minutes), instead of forgetting them at every poll
- The state file is written once per batch of uploads instead of after each one
- Without an MQTT broker the app archives anyway and asks the Supervisor for a broker until there is one
- The device's link opens the app's page in Settings → Apps; the panel trigger uses the `trigger` key

### Fixed

- Security: object keys read back from the bucket (when the index is rebuilt) are taken only in the app's own form, so a key with HTML in it can no longer run a script on the web page, and a ZIP export can no longer contain paths that climb out of its folder. Every value on the page is encoded for where it lands, and a Content-Security-Policy lets only the page's own script run
- A connection to Home Assistant that breaks while a message is sent no longer stops the app; an unexpected fault while following Home Assistant is logged and the app connects again
- A refused R2 key (or a deleted bucket) shows at the next connection check in *Archiving*, not only at the next upload
- A queued object whose body file is missing goes to the quarantine instead of stopping the app at every start
- An unreadable answer to a list request is retried instead of stopping the app
- The daily summary counts one Class A operation per page of 1000 keys

## [1.0.0] - 2026-11-08

### Changed

- First public release after a week in use: the app as in 0.8.1

## [0.8.1] - 2026-11-08

### Fixed

- After a restart of Home Assistant the catch-up no longer rebuilds a snapshot for the row Home Assistant writes for the panel's unchanged state when it starts: the history is read from just after the last change, so the state at the start is the one already archived. Read from the change itself, Home Assistant could answer with the state before it, and a restart made a snapshot of a change that never happened

## [0.8.0] - 2026-11-07

### Added

- Snapshots on request: an automation fires the event `r2_alarm_archive_snapshot`, optionally with `reason` in its data, and the app stores a snapshot with a picture series of all `cameras`, whatever the panel's state and `camera_states`, e.g. when a guest opens a forbidden room while the panel is disarmed. Its folder ends in `_request`, `meta.json` has `to: request`, the panel's state as `from` and the `reason` (up to 200 characters). Works also without `alarm_panel`. Events fired while the app is not connected to Home Assistant are not rebuilt
- Web page: snapshots on request show as *on request* with their reason in the day's list and on the snapshot's page; they do not count as alarms

## [0.7.1] - 2026-11-01

### Changed

- A restart of Home Assistant is one plain line in the log when the connection goes ("Home Assistant closed the connection (restart or stop)") and one when it is back, with how long it was away; the Supervisor's 502 answers while Core starts are no longer warnings. A warning comes only after 15 minutes away, and a broken line (no answer to the heartbeat) or a refused login still warns at once

## [0.7.0] - 2026-11-01

### Added

- The app checks the R2 connection at start and every `r2_check_interval` minutes (default 15, one Class B operation each): *R2 connection* no longer stays unknown for hours after a start, and an outage shows also while nothing is uploaded

## [0.6.1] - 2026-11-01

### Fixed

- Reading the index from R2 no longer moves the install date back, which would have written empty summaries for days without entries

## [0.6.0] - 2026-11-01

### Added

- With an empty index, e.g. after a new install, the app reads what the bucket holds once: the web page shows the whole archive again and no summary is written twice
- Picture series: options `camera_pictures` (default 3) and `camera_interval` (default 10 s); the first picture at once, the others after it
- Web page: a day or a month as one ZIP, with the log as readable text and a list of files R2 no longer has; a filter for days with an alarm
- Entity *API token expires soon*, on 14 days before `api_token` expires; the date also on the overview

### Changed

- Unreadable queue entries go to `quarantine` in the app's folder in `/addon_configs`, where they can be looked at and deleted; while any lie there, *Archiving* is off and the queue page lists them

## [0.5.1] - 2026-11-01

### Fixed

- Web page: the header takes the height of Home Assistant's header (`--header-height` of the theme), so both line up

## [0.5.0] - 2026-11-01

### Changed

- Web page in the style of Home Assistant's settings: it takes over the theme in use (colors, dark mode, cards, fonts) and opens with a menu with icons: Overview, Details, Queue and Settings, with badges for problems and waiting objects
- *Details* replaces *Days*: the archived days as a table grouped by month, the newest month open, with entries, snapshots, alarms and summaries per day and month
- *Settings* opens the app's options in Home Assistant

## [0.4.2] - 2026-11-01

### Fixed

- Web page: a user without a person (e.g. the login of a wall display) shows with the user's name instead of the ID

## [0.4.1] - 2026-11-01

### Fixed

- Web page: snapshots in a day's list show their full state (`armed_night` showed as `night`); panel states, the user's name and numbers in German appear as such; times no longer wrap, pictures stand side by side; the R2 connection reads "not used since the start" instead of "unknown" right after a start

## [0.4.0] - 2026-11-01

### Added

- A read-only web page in Home Assistant's sidebar (ingress, administrators only, German or English after Home Assistant's language): overview with the free tier in detail (absolute figures for the account and this bucket, projection to the end of the month, storage growth and days until the guard's limit), the archived days with their log, snapshots with states and pictures, the queue; every file can be downloaded
- Objects read for the page are kept in a cache in `/data` (up to 200 MB); reads count against the free tier guard

### Changed

- The free tier usage also tells this bucket's share of operations and storage

## [0.3.1] - 2026-11-01

### Fixed

- Stopping or restarting the app no longer logs the warning `Home Assistant: websocket closed`: the stop itself was mistaken for a lost connection

## [0.3.0] - 2026-11-01

### Added

- Option `camera_states`: only snapshots of these panel states get camera pictures, by default only `triggered`. A picture is about 0.6 MB; with pictures on every arming and disarming the bucket grows by a few hundred MB a month

### Changed

- The Wrangler commands for the bucket rules name the jurisdiction (`--jurisdiction eu`) for a bucket outside the default jurisdiction
- The descriptions of the list options say to type the full entity ID: the Configuration tab has no entity picker for them

## [0.2.1] - 2026-10-31

### Fixed

- A queued object whose description cannot be read is no longer deleted at start; it is moved to `/data/queue/quarantine` and named in the log

## [0.2.0] - 2026-10-31

### Added

- Entity *Archiving* for dashboards: on while archiving works, off with the reasons in its attribute `problems` (Home Assistant not connected, R2 not reachable, last upload failed, an object waiting longer than 15 minutes, free tier limit reached or no usage figure, a summary more than an hour late)

### Changed

- The free tier guard reads the usage right after the month changes, so uploads do not wait for the next 15-minute poll

## [0.1.0] - 2026-10-31

### Added

- First version: the alarm log from the recorder to a Cloudflare R2 bucket, one object per entry, created once and never overwritten
- Snapshots on changes of the alarm panel: states as gzipped JSON, one picture per camera; snapshots the app missed are rebuilt from the recorder
- A summary of the day before, shortly after midnight, built from the objects in R2
- Free tier guard: keeps the whole Cloudflare account 10 % below every limit of R2's free tier
- Checks the bucket's lifecycle and lock rules against the options
- Status entities through MQTT discovery
