# How it works

## Call sequence (`agent/cloud_agent.cpp`)

The same order Bambu Studio 02.08.04.61 uses for a cloud-mode printer:

1. `dlopen` the plugin → `create_agent(data_dir)` → `enable_multi_machine(false)` →
   `set_config_dir` → `init_log` → `set_cert_file(cert_dir, "slicer_base64.cer")`
2. `set_extra_http_header` with Studio's `X-BBL-*` headers, including `X-BBL-Device-ID` =
   Studio's `slicer_uuid`
3. Register callbacks. They're queued and run on the main thread, as Studio's `CallAfter` does.
4. `set_country_code` → `start` → `update_cert` → `start_discovery`
5. `connect_server` → wait for `server_connected` → `start_subscribe("app")`
6. `set_user_selected_machine(serial)` → wait for `printer_connected`
7. `pushall`, `get_version` and `get_access_code` via `send_message`
8. Every second: `refresh_connection` + `install_device_cert(serial, false)`, until the plugin
   reports `device_cert_installed`
9. `send_message(serial, json, qos 1)` or `start_sdcard_print(PrintParams)`
10. Deselect the machine → stop discovery → `destroy_agent`

The plugin's API uses C++ `std::string`/`std::function` by value, so the host must be built with
a compatible libstdc++ (any modern g++ is fine). `BBL::PrintParams` is copied verbatim from
`bambu_networking.hpp`. It matches every release from 02.08.02 to 02.09.02, and the agent
refuses to start prints on other plugin versions unless `FORCE=1` is set.

## Gotchas

- **Use the cloud path.** Studio never commands a cloud-mode printer over LAN MQTT, and doing so
  gives `-4` from the plugin.
- **Nothing `print.*` works until `device_cert_installed`.** The plugin rejects it client-side.
- **Always destroy the agent.** A P1S has about 2 LAN MQTT slots, and abandoned sessions hold
  one for about 90 s.
- **`create_agent` takes the data dir**, not a log dir.
- **The plugin statically links OpenSSL with Ubuntu's CA path.** On other distros every HTTPS
  call fails with CURL error 60, which surfaces as `get_user_print_info -11 / http 0`. The agent
  sets `SSL_CERT_FILE`.
- **Stock plugins hardcode `sequence_id` 20001** for `project_file`, so ours are random (20100+).
- **The login may live in `~/.config/BambuStudioBeta`** if you use the beta. Setup tries each
  Studio data directory.
- **The plugin rewrites its config files,** so each run uses a fresh copy in
  `~/.cache/bambu-cloud-cli`.
- **SD path:** `start_sdcard_print` with `dst_file = "sdcard/<file>"` makes the plugin send
  `url: file:///sdcard/<file>` (encrypted as `url_enc`). Firmware 01.10 rejects a plain `url`.

## Error codes (P1S firmware 01.10)

| Code | Meaning |
|---|---|
| 84033543 | Command not signed |
| 84033544 | Plain `url` field, or a reused `sequence_id` |
| 84033545 | Signing cert not trusted |
| 84033546 | Malformed signed envelope |
| 84033547 | Signature or cert rejected |

## Dead ends

- **The expired, publicly leaked Bambu Connect cert:** `security.app_cert_install` accepts it
  (with `sequence_id` ≥ 2000), but every signed `print.*` is rejected with 84033547.
- **Pulling Studio's current app key out of memory:** it never appears as PEM, DER or OpenSSL
  bignums. The plugin's code is packed and encrypted, so static RE isn't practical.
- **Hosting the plugin on the LAN path:** it ends in 84033545 or `-4`.

## Slicing headlessly

The Bambu Studio CLI works, but you must flatten the system profiles' `inherits` chain yourself.
Otherwise it silently uses a 200×200 bed. You also need to merge the printer's
`template *.json` gcode files into the machine profile. Without them the start gcode never loads
AMS filament, and the printer "prints" in the air. Check the output for `M620 S0A` near the start.
