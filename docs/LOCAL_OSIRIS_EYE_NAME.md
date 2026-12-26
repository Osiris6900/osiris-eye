# Local Osiris Eye name (no domain or hosting)

Run from the WSL repository root:

    bash scripts/start_osiris_eye_named.sh

On first run, Windows asks for administrator approval to add
`127.0.0.1 osiris-eye` to the Windows hosts file and flushes its DNS cache.
Then the existing paper-only quickstart starts unchanged. Open:
**http://osiris-eye:5173/** in the Windows browser.

This is a local convenience hostname only. It does not publish the dashboard,
create public DNS, expose a port to the internet, or add a central server to
the P2P protocol. Vite remains on port 5173 and the API remains bound to
127.0.0.1:8000. To undo it, remove the `127.0.0.1 osiris-eye` line from
the Windows hosts file.

No firewall rules, router forwarding, existing quickstart behavior, or
paper/live-trading authorization are changed.
