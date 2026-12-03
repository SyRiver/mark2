# Agent Pulse Desktop

A native Windows floating card: CPU temperature, memory, network, agent-client process usage, local DSH usage, and an optional relay-dashboard page.

This is the standalone desktop companion. The DSH Web UI plugin lives in [SyRiver/mark1](https://github.com/SyRiver/mark1).

## Run

1. Download `AgentPulse-Desktop.zip` from the [latest release](https://github.com/SyRiver/mark2/releases/latest/download/AgentPulse-Desktop.zip), or build it from source.
2. Unzip it anywhere and run `AgentPulse.exe`.
3. The card appears in the top-right corner. Drag it, pin it, switch to compact mode, or minimize it to the system tray.

The app starts **HWiNFO automatically** when it is not running (Windows shows a UAC prompt because HWiNFO needs administrator rights for shared memory). If HWiNFO is already running, the app reuses it. `HWiNFO64.INI` must have `SensorsSM=1` / Shared Memory Support enabled; the temperature tooltip reports the reason when no value can be read.

No installer is required. Settings and logs are stored in `%APPDATA%\AgentPulse`.

## What it shows

- **CPU temperature** from HWiNFO shared memory, LibreHardwareMonitor WMI, or the ACPI thermal zone. If no real sensor is readable, the card shows `--°C`; it never invents a value.
- **CPU / memory / network** and a CPU sparkline.
- **Agent clients**: Codex, MiMo, DSH, WorkBuddy (configurable in `%APPDATA%\AgentPulse\config.json`).
- **DSH usage**: today's tokens, estimated cost, TPS/first-token latency, and the last three tasks, read from local `~/.dsh/sessions`. The DSH account balance is read through the local DSH login.
- **Relay usage** (optional): balance, today's spend, tokens, request count, auth remaining and the last three calls. The app talks to a relay dashboard that implements the documented `/auth/me`, `/usage/dashboard/stats`, `/usage` and `/auth/refresh` shape. The base URL and Windows Credential Manager target are supplied by the user; no URL, token or key is bundled.
- **Usage carousel**: the DSH and relay cards share one sliding page. When only DSH is generating, the DSH page stays visible; when only a non-DSH client or a recent relay call is active, the relay page stays visible; when both are active, the cards rotate every 5 seconds. Click the dots, drag left/right, or use Shift+wheel; the interval is configurable in Settings.

## Relay configuration

The relay page is **off by default**. Open the gear and set:

| Setting | Meaning |
|---|---|
| 显示中转站 | Enable the relay page. |
| 中转站名称 | Tab/card label. |
| 中转站 Base URL | The relay dashboard origin, for example `https://your-relay.example.com/api/v1`. |
| Windows 凭据目标 | The Windows Credential Manager target holding the relay access/refresh token, for example `AgentPulse:relay`. |

The token pair stays in Windows Credential Manager; it is never written to the config file and never returned to a UI. This build has no relay login window: the token must already exist under that credential target. If the card says “中转站未配置或令牌已失效”, check the base URL/credential target and the stored token.

## Configuration

Open the gear.

| Setting | Meaning |
|---|---|
| Theme | Dark or light. |
| Refresh interval | 500–5000 ms. |
| Opacity | 0.5–1.0. |
| Always on top | Keep the card above other windows. |
| Hide offline agents | Hide clients that are not running. |
| Temperature source | Auto (HWiNFO → LHM → ACPI), HWiNFO, LHM, ACPI, or off. |
| Start HWiNFO with the app | Launch HWiNFO elevated on startup if it is not already running. |
| HWiNFO path | Optional explicit path to `HWiNFO64.exe`; empty uses auto-detection. |
| Usage source | DSH account billing, or token-based estimate only. |
| Mask task titles | Show `Task 1/2/3` instead of session titles. |
| Usage rotation | 3–60 seconds when both usage pages are active. |

Advanced process rules and pricing are in `%APPDATA%\AgentPulse\config.json`.

## Privacy

- No relay base URL, API key, account token, or session title is bundled.
- Settings are local. The app reads local DSH session logs and the local DSH account grant; it sends no data anywhere except the DSH platform billing request made by the local login and the relay base URL you configure.
- Relay tokens live in Windows Credential Manager, not in the config file.
- Logs live in `%APPDATA%\AgentPulse\agentpulse-desktop.log`.

## Build from source

```powershell
python -m pip install -r requirements.txt
python -m pip install pyinstaller
.\build.ps1
```

Output: `dist\AgentPulse-Desktop.zip` (onedir, no Python installation required).

## License

MIT. See [LICENSE](LICENSE).
