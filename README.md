# Hue Bridge Animator (Home Assistant App)

Build and deploy autonomous color animations directly onto your local **Philips Hue Bridge** (via `CLIPGenericStatus` sensors + `ddx` timer rules). Once deployed, the loop runs on your Hue Bridge over Zigbee—even if Home Assistant restarts.

## Features
- **100% Local**: Discovers your Hue Bridge on LAN (`_hue._tcp.local.`) and pairs with one Link-button press—no Hue cloud account required.
- **No-Purple & Neighbor-Safe**: Pre-computes non-matching-neighbor steps and automatically uses `transitiontime: 0` on Red ↔ Blue transitions so bulbs never fade through purple.
- **Home Assistant Sidebar UI**: Runs via Ingress (`Hue Animator`) with Start, Pause, and Remove Bridge Rules controls.

## Installation in Home Assistant
1. Push this repository to GitHub (and update `repository.yaml` with your GitHub URL).
2. In Home Assistant, go to **Settings → Apps → App Store → ⋮ → Repositories**.
3. Add your GitHub repository URL.
4. Install **Hue Bridge Animator**, enable **Show in sidebar**, and click **Start**.
