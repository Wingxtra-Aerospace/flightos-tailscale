# Tailscale for FlightOS

A [FlightOS](https://github.com/Wingxtra-Aerospace/FlightOS) extension that puts the vehicle on your
[Tailscale](https://tailscale.com) network, so you can reach FlightOS, Cockpit and SSH from anywhere the
vehicle has internet (4G, Wi-Fi, Ethernet), without opening ports.

It runs the official Tailscale binaries (version pinned in the [Dockerfile](Dockerfile), checksums
verified at build time) on the host network, so the vehicle gets a normal `tailscale0` interface.

## Install

Install **Tailscale** from the FlightOS extension store, then open **Tailscale** in the FlightOS sidebar.
Sign in one of two ways:

- **Login link:** optionally enter a device name, click **Get a login link**, open the link, sign in to
  Tailscale and approve the vehicle.
- **Auth key:** create an auth key in the [Tailscale admin console](https://login.tailscale.com/admin/settings/keys)
  and paste it. Handy for setting up many vehicles. The key is used once and is not stored.

The page then shows the vehicle's Tailscale IP and name. To keep a vehicle signed in for good, disable key
expiry for it in the Tailscale admin console.

The extension does not change the vehicle's DNS (`--accept-dns=false`), so FlightOS keeps resolving names
as before.

The node's identity is kept in `/usr/blueos/extensions/wingxtra-tailscale` on the vehicle, so it survives
extension updates and FlightOS updates.

## Running next to a host install of Tailscale

A vehicle that already runs Tailscale on the host owns `tailscale0` and UDP port 41641. While it does, the
extension leaves it alone: its page says it is waiting, and it starts by itself once the host Tailscale
stops. To try the extension alongside it, put this in `/usr/blueos/extensions/wingxtra-tailscale/options.json` and restart the
extension:

```json
{"tun": "userspace-networking", "port": 41642}
```

In userspace mode the vehicle is reachable on its new Tailscale IP (connections are passed to the vehicle's
own ports), but it does not get a `tailscale0` interface. To move over for good, disable the host install
(`sudo systemctl disable --now tailscaled`), delete `options.json` and restart the extension: it keeps the
same Tailscale identity and IP.

## Development

```sh
python -m unittest discover -s tests -v
docker build -t flightos-tailscale .
```

CI builds amd64 and arm64 images. Tags `v*` publish `ghcr.io/wingxtra-aerospace/flightos-tailscale:<version>`
for the FlightOS extension store.

Tailscale is a trademark of Tailscale Inc. This extension is not affiliated with Tailscale. The Tailscale
client is [open source](https://github.com/tailscale/tailscale) under the BSD 3-Clause licence.
