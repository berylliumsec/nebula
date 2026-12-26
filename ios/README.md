# Nebula for iPhone

Private UIKit/WKWebView shell for your existing Nebula server. iOS 17 or later.
Persistent WebKit storage retains web pairing. Native settings save only the server
address. Chats, tools, permissions, and session state remain in Nebula Core.

## Build on the Mac

Use Xcode 27 on macOS 27. Install XcodeGen with `brew install xcodegen`, then:

```sh
xcodegen generate
open Nebula.xcodeproj
```

Select the Nebula target, Signing & Capabilities, and your development team.
Choose the attached iPhone and Run. Developer Mode must be enabled on the phone.
A free Personal Team can require periodic rebuilding when its profile expires.

The first launch shows a native Connect screen; the suggested WireGuard address
(`http://10.10.0.2:8000`) is editable, and every address that loads is remembered
(most recent first, up to three) as one-tap chips. Allow local network access and
complete Nebula's web pairing. HTTP is unencrypted; use it only on your trusted LAN
or VPN. The app keeps normal TLS validation. External HTTP(S) links require
confirmation and open in a Safari sheet.

The selected server address is saved as soon as Connect is tapped, so an app restart
or temporary network failure returns to that address. The recent-server chips and
last-connected time update only after a page loads successfully.

With native build 4 or later, the web view runs edge to edge with no native bar.
Build 6 bundles the web UI inside the app. `LocalUIServer` serves it on
`http://127.0.0.1:48173` (this device only, checked Host header) and tunnels only
`/api/*` — HTTP and WebSocket — to the selected server, rewriting Host, Origin and
Referer so Core sees its own origin. Core cookies bind to the loopback origin (the
`Secure`/`Domain` attributes are dropped because the hop is on-device); an existing
pairing is copied over once, so a paired phone does not pair again. Build the UI
from the Core commit the phone talks to, then bundle it before `xcodegen`:

```sh
(cd ../ui && npm ci && npm run build) && ./bundle-web-ui.sh ../ui/dist
```

If the bundle is missing or the port cannot be opened, the app loads the server's
own UI as before.

In the background (build 12+) the app keeps its Core stream for the short grace
period iOS allows, then iOS suspends it and reclaims the loopback port; Butler
alerts still arrive as notifications. On return the app always binds the port
again, and a port that fails while open binds again by itself, so the page
reconnects on its own and Retry works. The page is not reloaded, so unsent input
stays.

The app's UI is the bundle built into it: Core deploys do not update it. Rebuild
and reinstall the app after Butler UI changes, or the phone keeps the old features.

The installed app is Butler mode: it opens Butler mode (`/butler?project=<id>`, the
same page desktop shows, laid out for the phone) and every link other than a goal
chat, including `/projects`, lands back there. Everything desktop Butler mode does
works on the phone: the goal-chat status line under the title; chat briefs with
Project Snapshot (a sheet whose footer asks Butler about the project), tappable
files and Open full chat; More → All projects (stage filter, search, a card per
project that opens its Snapshot) and Code & files (folders, a read-only file view,
who changed it, Ask Butler). Open full chat shows the goal chat itself
(`/projects/<id>/workbench?view=chat&session=<id>`, chat only) with Back to Butler.
There is no Exit Butler mode.

Butler notifications (build 9+): on launch the app asks for notification permission,
gets an APNs device token and hands it to the page through a one-way user script
(`window.__nebulaShellPush`); the page registers it with Core through its pairing.
Core sends one alert per new Butler incident (needs you, blocked, stuck, failed
recovery…); tapping it opens that project's Oversight. The app is signed with the
`aps-environment` entitlement in `Nebula/Nebula.entitlements`, so the signing team
needs the Push Notifications capability (Xcode adds it with
`-allowProvisioningUpdates`). Core needs an APNs `.p8` key; see
`docs/PUSH-NOTIFICATIONS.md`.

Editing files, Terminal, Missions, Activity, project settings and other Workbench
tools stay in full Nebula on desktop or mobile web; ask Butler to act on them from
the phone.
Build 5 adds the microphone permission description for Nebula Voice. The Core UI
also exposes the Nebula assistant and Voice from this shell. Voice needs a trusted
HTTPS server address; HTTP LAN addresses continue to support text chat and show
an in-place HTTPS recovery message if Voice is started.
The page's `theme-color` controls the status bar. Native UI appears only for:

- **Connect** — first launch, or App connection in the conversation drawer,
  which opens `nebula://settings` (server address, pairing link, reload).
- **Offline** — a failed page load explains what failed and offers Try again,
  the other saved address, or Change server; the web view stays underneath.

The page learns it runs in the shell through the user-agent token
`NebulaShell/1.0`. Apart from the one-way push-token user script, there is no
script bridge: the page cannot send messages to native code.

## Verification

```sh
xcrun swiftc Nebula/ServerAddress.swift Nebula/ProxyRewrite.swift Nebula/PushPolicy.swift Nebula/LocalUIServer.swift Tests/main.swift -o /tmp/nebula-address-tests
/tmp/nebula-address-tests
xcodebuild -project Nebula.xcodeproj -scheme Nebula -configuration Release \
  -sdk iphoneos -derivedDataPath build CODE_SIGNING_ALLOWED=NO build
```

App source and unsigned build are not physical-device acceptance. See QUALITY.md
for required pairing, chat, reconnect, keyboard, rotation, and browser evidence.
Files the page builds or offers for download open the iOS share sheet; that has
not been checked on a device yet. External authentication redirects and
permission-dependent media workflows have not yet been validated in this shell.

## Pairing

Tap Pair to paste the link generated by Nebula's host-side Paired devices settings.
The link must belong to the server selected in the app. Confirm the matching code
in the web form and tap Pair device. Native deep links use
`nebula://pair?url=<percent-encoded Nebula pairing URL>` and open that same form;
they never automatically grant authorization.
