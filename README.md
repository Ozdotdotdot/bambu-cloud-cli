# bambu-cloud-cli

Start, stop and pause prints on a Bambu Lab printer **from the command line, with the printer
left in normal cloud mode.** Bambu Handy keeps working. No LAN-only mode, no Developer Mode,
no leaked keys.

```sh
bambu status                                    # FINISH  my-part  100%  layer 127/127 ...
bambu print my-part.gcode.3mf --bed-is-clear    # upload + start
bambu pause | resume | stop
```

## How it works

Current firmware only accepts print commands that are signed by Bambu software. Instead of
extracting the signing key, this loads **Bambu's own network plugin** (the
`libbambu_networking.so` that Bambu Studio downloads) and drives it with the same call sequence
Studio uses. The plugin logs in with your Studio session, signs the command, and sends it
through Bambu's cloud, exactly as Studio would.

```
bambu print ──FTPS (LAN)──▶ printer SD card
     └──▶ cloud_agent ─▶ Bambu's plugin ─▶ Bambu cloud ─▶ printer   (signed start)
```

## Setup (about 2 minutes)

You need: **Linux x86_64**, [Bambu Studio](https://github.com/bambulab/BambuStudio/releases)
installed and **logged in** (let it install the network plugin), the printer bound to that
account and on your LAN, plus `g++`, `curl` and [`uv`](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/Ozdotdotdot/bambu-cloud-cli && cd bambu-cloud-cli
./setup.sh          # builds, fetches Bambu's public CA certs, finds your printer + login
bambu check         # ok: logged in, printer connected, device cert installed
```

Bambu Studio doesn't need to be running. If auto-detection fails, use
`./setup.sh --ip 192.168.1.50 --serial 01P00A...`. China-region accounts add `--region CN`.

## Usage

| Command | Does |
|---|---|
| `bambu status` | State, progress and temps (LAN) |
| `bambu print FILE.gcode.3mf --bed-is-clear` | Upload and start. Refuses if the printer is busy |
| `bambu print FILE --no-upload --bed-is-clear` | Start a file already on the SD card |
| `bambu pause` / `resume` / `stop` | Signed control commands |
| `bambu send '<json>'` | Any printer command, signed |
| `BAMBU_DEBUG=1 bambu ...` | Show everything the plugin and printer say |

Get a `.gcode.3mf` from Studio or Orca with **Export plate sliced file**.

## Limits

- **Tested on one printer:** a P1S on firmware 01.10.00.00 with plugin 02.08.04.60, on
  Arch-based Linux. Other models should work the same way. Reports welcome.
- **Single-filament prints only:** plate 1, AMS slot 1.
- **Linux x86_64 only,** because that's what Bambu ships the plugin for.
- **Bambu can break this** with any plugin or firmware update. If it does, pin your versions.

## Is this what OrcaSlicer does?

Partly. Orca's command-line mode only slices; it can't send. Orca's GUI used to print to
cloud-mode printers through this same plugin, but since the 2025 authorization firmware it
needs Bambu Connect or LAN-only + Developer Mode. This project runs the plugin headless, so it
works from scripts, cron, Home Assistant shell commands and so on.

## More

- [docs/how-it-works.md](docs/how-it-works.md): the call sequence, gotchas, error codes and
  dead ends.
- `tools/decrypt_plugin_log.py`: decrypts the plugin's encrypted debug logs. They contain
  account data, so don't post them.

Not affiliated with Bambu Lab. Use it with your own printer and account. MIT licensed.
