# TailFocus

Block distracting sites (YouTube, X, Instagram, ...) on your iPhone, without installing a blocker app or a second VPN.

TailFocus is a tiny DNS server you run on your own server inside your [Tailscale](https://tailscale.com) network. Your iPhone already uses Tailscale, so it sends its DNS lookups to TailFocus. During a focus session, blocked domains resolve to `0.0.0.0` and stop loading, in Safari and in the apps. Everything else passes through to Cloudflare and Quad9.

- One Python file, standard library only. No dependencies.
- A simple web interface you can add to your iPhone home screen.
- Your data stays on your server.

## Features

- **Blocklists**: matched by suffix, so `youtube.com` also blocks `m.youtube.com`. Ships with Social media, Video, News and Shopping lists. Add your own.
- **Focus sessions**: start now for N minutes.
- **Recurring schedules**: days plus a time window. Overnight windows work.
- **Per device**: each session picks which devices it filters. Devices you don't pick are never touched.
- **Locked mode**: while a locked block is active, you can't stop it, remove domains or delete lists. You can only add more blocking.
- **Bypass protection**: always blocks iCloud Private Relay (`mask.icloud.com`), so Safari can't route around the filter.
- **Fast changes**: forwarded TTLs are capped at 60 seconds, so a new session takes effect within about a minute.

## Requirements

- A Linux server (any small VPS works) with Docker and Tailscale installed.
- Tailscale on your iPhone, signed in to the same tailnet.

## Setup

**1. Get the code onto your server**

```bash
git clone https://github.com/riccardovandra/tailfocus.git
cd tailfocus
```

**2. Configure it**

```bash
cp .env.example .env
tailscale ip -4      # your server's tailnet IP -> BIND_IP
tailscale status     # your iPhone's tailnet IP -> DEVICES
```

Edit `.env`:

```
BIND_IP=100.x.y.z
DEVICES={"100.a.b.c": "iPhone"}
TZ_NAME=Europe/London
```

**3. Start it**

```bash
docker compose up -d
```

Open `http://<BIND_IP>:8053` from any device on your tailnet. The interface is only reachable inside Tailscale, never from the public internet.

**4. Point your tailnet's DNS at it**

In the Tailscale admin console, go to **DNS**:

1. Under **Nameservers**, add a custom nameserver with your server's tailnet IP (`BIND_IP`).
2. Turn on **Override local DNS**.

On the server itself, stop Tailscale from using that DNS, so the server never depends on TailFocus:

```bash
sudo tailscale set --accept-dns=false
```

**5. Add it to your iPhone home screen**

Open `http://<BIND_IP>:8053` in Safari, tap Share, then **Add to Home Screen**.

**6. Test it**

Start a 5-minute session with the Video list and your iPhone selected. Within a minute, YouTube should stop loading on the phone. Stop the session and it comes back within a minute.

## Use it from iOS Shortcuts

```
POST http://<BIND_IP>:8053/api/sessions
{"lists": ["video"], "minutes": 60, "locked": false}

GET  http://<BIND_IP>:8053/api/state
```

Use the Shortcuts app's "Get contents of URL" action. Combine it with a Focus mode automation to start blocking when you enter Work Focus.

## Good to know

- **Keep Tailscale connected on the phone.** If you switch Tailscale off, blocking stops. Locked mode protects the rules, not the VPN toggle. For stricter control, use iOS Screen Time to restrict changes to VPN settings.
- **Your server becomes your tailnet's DNS.** If it goes down, devices that use it lose name resolution until it's back or you remove the nameserver in the Tailscale admin. The container restarts automatically.
- **Apps can cache.** A few apps keep content or connections open for a while. Force-quitting the app makes the block take effect immediately.
- **State** (lists, sessions, schedules, devices) lives in `data/state.json`, which is git-ignored.

## Configuration reference

| Variable    | Default           | Meaning                                         |
| ----------- | ----------------- | ----------------------------------------------- |
| `BIND_IP`   | required          | Tailnet IP to bind DNS and the web UI to        |
| `DEVICES`   | `{}`              | JSON map of tailnet IP to device name           |
| `TZ_NAME`   | `UTC`             | Timezone for schedules                          |
| `UPSTREAMS` | `1.1.1.1,9.9.9.9` | Resolvers for allowed queries (in compose file) |

## License

MIT
