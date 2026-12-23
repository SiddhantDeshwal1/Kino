# Alpha Orbit

Alpha Orbit is a private, self-hosted movie and TV streaming service. Request any movie or series from your phone or laptop, let it download and verify automatically in the background, and stream it—or save it for offline viewing—from anywhere.

## Features

- **Request Movies & Shows Easily**
  Search for any movie or TV series and request it right from your browser or mobile app. Choose the quality profile you want—such as **Medium (720p)**, **High (1080p)**, or **Ultra 4K HDR**—so you balance quality and storage on every request.

- **Stream Anywhere & Watch Offline**
  Stream your library smoothly on mobile, tablet, or desktop, or download movies and episodes directly to your phone for offline playback on flights and commutes (with mobile clients like Streamyfin).

- **Private by Default**
  Your media server is never exposed to the public internet. Only devices you invite to your private network can reach it, with automatic HTTPS and individual user accounts.

- **Safe, Verified Downloads**
  All download traffic stays behind a VPN with a built-in kill-switch. Before anything appears in your library, an automated check confirms the video is real, intact, and safe—filtering out broken or suspicious files automatically.

- **Clean Request Queue**
  If no matching release is found for a request within 6 hours, the request is automatically cancelled so dead searches don't pile up. Active downloads are never interrupted by this timeout.

- **Automatic Storage Cleanup**
  To keep disk space free on compact cloud servers, newly added movies and episodes can be automatically removed after 5 days without playback—while protecting active viewers and leaving pre-existing library items untouched.

- **Hands-Off Reliability**
  Services recover automatically after crashes or server reboots, and updates roll out automatically in the background with built-in health checks and rollback if anything fails.

## How It Works

1. **Connect** your phone or laptop to the private network.
2. **Request** a movie or series and pick a quality profile.
3. **Wait a few minutes** while Alpha Orbit finds, downloads over VPN, verifies the media, and imports it into your library.
4. **Watch** immediately or download it to your device for offline playback.

## Documentation

For setup, architecture diagrams, server operations, and troubleshooting:

- [Architecture & Media Pipeline](docs/ARCHITECTURE.md)
- [Operations & Cutover Runbook](docs/RUNBOOK.md)
- [OCI Deployment & Auto-Deploy](docs/OCI_DEPLOYMENT.md)
- [Shared Host Tailscale Infrastructure](docs/HOST_TAILSCALE_INFRA.md)
- [Credentials & Access](docs/CREDENTIALS.md)
- [Engineering & CI Rules](rules.md)

## Tech Stack

- **Streaming & Requests:** Jellyfin, Seerr (with Streamyfin for mobile streaming & offline downloads)
- **Media Automation & Downloads:** Radarr, Sonarr, Prowlarr, qBittorrent, Gluetun VPN
- **Validation & Automation Worker:** Python 3 (standard library), SQLite, FFprobe
- **Runtime & Private Networking:** Rootless Podman Quadlets, systemd, Tailscale Serve (Oracle Linux ARM64)
- **CI/CD:** GitHub Actions, GitHub Container Registry (GHCR), digest-pinned pull deploys
