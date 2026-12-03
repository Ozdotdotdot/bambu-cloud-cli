#!/usr/bin/env python3
"""bambu: control a cloud-mode Bambu Lab printer from the command line.

  bambu.py configure [--ip IP] [--serial SN] [--studio-dir DIR]   (setup.sh runs this)
  bambu.py check                                 log in via the plugin, connect, install cert
  bambu.py status                                printer state over LAN
  bambu.py print FILE.gcode.3mf --bed-is-clear   upload over FTPS, then start (plate 1, AMS slot 1)
  bambu.py stop | pause | resume
  bambu.py send '{"print":{"command":"...","sequence_id":"20500"}}'

Signed commands go through Bambu's own network plugin (agent/cloud_agent), logged in with your
Bambu Studio session, via Bambu's cloud. Status and upload use the LAN.
"""
import argparse, glob, json, os, random, re, shutil, socket, ssl, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "agent", "cloud_agent")
CERTS = os.path.join(HERE, "agent", "res", "cert")
CONF = os.path.expanduser("~/.config/bambu-cloud-cli/config.json")
CACHE = os.path.expanduser("~/.cache/bambu-cloud-cli/plugin-data")
STUDIO_DIRS = ["~/.config/BambuStudio", "~/.config/BambuStudioBeta",
               "~/.var/app/com.bambulab.BambuStudio/config/BambuStudio"]
PLUGIN = "plugins/libbambu_networking.so"


# ---------- config ----------
def load_conf():
    if not os.path.exists(CONF):
        sys.exit("not configured: run ./setup.sh (or bambu.py configure)")
    return json.load(open(CONF))


def studio_conf(studio_dir):
    t = open(os.path.join(studio_dir, "BambuStudio.conf")).read()
    return json.loads(t[t.find("{"): t.rfind("}") + 1])  # file has a trailing checksum line


def access_code(c):
    code = os.environ.get("BAMBU_ACCESS_CODE") or studio_conf(c["studio_dir"]).get("access_code", {}).get(c["serial"])
    if not code:
        sys.exit("no access code: open the printer once in Bambu Studio's Device tab, or set BAMBU_ACCESS_CODE "
                 "(printer screen: Settings > Network)")
    return code


def discover(timeout=15):
    """Bambu printers announce themselves with SSDP NOTIFY on UDP 2021 every few seconds."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", 2021))
    s.settimeout(1)
    found, end = {}, time.time() + timeout
    while time.time() < end:
        try:
            data, _ = s.recvfrom(4096)
        except socket.timeout:
            continue
        h = dict(re.findall(r"^([\w.\-]+):\s*(.*?)\r?$", data.decode(errors="replace"), re.M))
        if "USN" in h and "Location" in h:
            found[h["USN"]] = {"ip": h["Location"], "model": h.get("DevModel.bambu.com", "?"),
                               "name": h.get("DevName.bambu.com", "?")}
    return found


# ---------- LAN: status + upload ----------
def printer_state(c, timeout=15):
    import paho.mqtt.client as mqtt
    got = {}
    def on_connect(cl, *_):
        cl.subscribe(f"device/{c['serial']}/report")
        cl.publish(f"device/{c['serial']}/request", json.dumps({"pushing": {"sequence_id": "1", "command": "pushall"}}))
    def on_message(cl, u, m):
        p = json.loads(m.payload).get("print", {})
        if "gcode_state" in p:
            got.update(p)
    tls = ssl.create_default_context()
    tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE  # printer uses a self-signed cert
    cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    cl.username_pw_set("bblp", access_code(c))
    cl.tls_set_context(tls)
    cl.on_connect, cl.on_message = on_connect, on_message
    cl.connect(c["ip"], 8883, 30)
    cl.loop_start()
    end = time.time() + timeout
    while time.time() < end and not got:
        time.sleep(0.3)
    cl.loop_stop()
    cl.disconnect()  # the printer only has ~2 LAN MQTT slots; always release ours
    return got


def upload(c, path):
    url = f"ftps://{c['ip']}:990/{os.path.basename(path)}"
    cfg = f'user = "bblp:{access_code(c)}"\n'  # via stdin so the code never shows up in `ps`
    r = subprocess.run(["curl", "-sSk", "--ftp-ssl-reqd", "-K", "-", "-T", path, url], input=cfg, text=True)
    if r.returncode:
        sys.exit(f"upload failed (curl exit {r.returncode})")


# ---------- cloud: signed commands via the plugin ----------
def run_agent(c, mode, args, extra_env=None, studio_dir=None, quiet=False):
    sd = studio_dir or c["studio_dir"]
    # fresh copy of Studio's login each run: the plugin rewrites its config files
    shutil.rmtree(CACHE, ignore_errors=True)
    os.makedirs(CACHE, mode=0o700)
    for f in ("BambuNetworkEngine.conf", "BambuStudio.conf"):
        shutil.copy2(os.path.join(sd, f), CACHE)
    if os.path.isdir(os.path.join(sd, "user")):
        shutil.copytree(os.path.join(sd, "user"), os.path.join(CACHE, "user"))
    env = dict(os.environ, SLICER_UUID=studio_conf(sd).get("app", {}).get("slicer_uuid", ""),
               BAMBU_REGION=c.get("region", "US"), **(extra_env or {}))
    p = subprocess.run([AGENT, os.path.join(sd, PLUGIN), CACHE, CERTS, c["serial"], mode, *args],
                       env=env, capture_output=True, text=True, timeout=240)
    if not quiet or os.environ.get("BAMBU_DEBUG"):
        for line in p.stdout.splitlines():
            if re.match(r"\s*\d+\. \S+\s*:", line) or not line.strip():
                continue  # the plugin's network-interface listing
            if os.environ.get("BAMBU_DEBUG") or line.startswith(("[cloud_msg] {\"print\"", "[print_status]",
                                                                 "device_cert", "start_sdcard", "cloud not",
                                                                 "printer never", "not starting", "plugin version")):
                print("  " + re.sub(r'"access_code":"[^"]*"', '"access_code":"***"', line)[:1200])
        if p.stderr.strip():
            print("  " + p.stderr.strip()[:500], file=sys.stderr)
    return p.returncode, p.stdout


def seq():
    return str(random.randint(20100, 29899))


def cmd(c, payload):
    rc, out = run_agent(c, "send", [json.dumps(payload)])
    ok = rc == 0 and '"result":"success"' in out
    print("ok" if ok else f"failed (agent exit {rc}; rerun with BAMBU_DEBUG=1)")
    return 0 if ok else 1


# ---------- commands ----------
def configure(a):
    c = json.load(open(CONF)) if os.path.exists(CONF) else {}
    dirs = [a.studio_dir] if a.studio_dir else [d for d in map(os.path.expanduser, STUDIO_DIRS)
                                                 if os.path.exists(os.path.join(d, PLUGIN))]
    if not dirs:
        sys.exit("no Bambu Studio with the network plugin found. Install Bambu Studio, log in, "
                 "let it install the network plugin, then rerun.")
    serial = a.serial
    if not serial:
        known = {s for d in dirs for s in studio_conf(d).get("access_code", {})}
        if len(known) == 1:
            serial = known.pop()
    ip = a.ip
    if not ip or not serial:
        print("listening for printers on the LAN (15 s)...")
        found = discover()
        for sn, info in found.items():
            print(f"  {sn}  {info['ip']}  {info['model']}  {info['name']}")
        if serial in found:
            ip = ip or found[serial]["ip"]
        elif not serial and len(found) == 1:
            serial, ip = next(iter(found)), ip or next(iter(found.values()))["ip"]
    if not ip or not serial:
        sys.exit("could not determine the printer: rerun with --ip and --serial")
    c.update(ip=ip, serial=serial, region=a.region)

    # which Studio data dir holds a working login? (the plugin config is encrypted, so just try)
    for d in dirs:
        print(f"trying the Bambu Studio login in {d} ...")
        rc, out = run_agent(c, "check", [], studio_dir=d, quiet=True)
        if rc == 0:
            c["studio_dir"] = d
            break
        why = "not logged in" if "cloud not connected" in out else \
              "printer not on this account" if "printer never connected" in out else f"exit {rc}"
        print(f"  no: {why}")
    else:
        sys.exit("no Studio profile could reach the printer through the cloud. Log in to Bambu Studio "
                 "with the account the printer is bound to, then rerun.")
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    json.dump(c, open(CONF, "w"), indent=2)
    os.chmod(CONF, 0o600)
    print(f"ok: {serial} at {ip}, using {c['studio_dir']}\nsaved {CONF}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("configure")
    p.add_argument("--ip"); p.add_argument("--serial"); p.add_argument("--studio-dir")
    p.add_argument("--region", default="US", choices=["US", "CN"], help="US = every non-China account")
    sub.add_parser("check"); sub.add_parser("status")
    p = sub.add_parser("print")
    p.add_argument("file")
    p.add_argument("--bed-is-clear", action="store_true", help="confirm the build plate is empty")
    p.add_argument("--no-upload", action="store_true", help="file is already on the SD card")
    p.add_argument("--raw", action="store_true", help="send project_file directly (fallback)")
    p.add_argument("--dst", help="SD path given to the printer (default sdcard/<file>)")
    for n in ("stop", "pause", "resume"):
        sub.add_parser(n)
    p = sub.add_parser("send"); p.add_argument("json")
    a = ap.parse_args()

    if a.cmd == "configure":
        return configure(a)
    c = load_conf()
    if a.cmd == "check":
        rc, _ = run_agent(c, "check", [])
        print("ok: logged in, printer connected, device cert installed" if rc == 0 else f"failed (exit {rc})")
        return rc
    if a.cmd == "status":
        s = printer_state(c)
        if not s:
            sys.exit("no answer from the printer over LAN")
        print(f"{s.get('gcode_state')}  {s.get('subtask_name') or '-'}  {s.get('mc_percent', 0)}%  "
              f"layer {s.get('layer_num')}/{s.get('total_layer_num')}  {s.get('mc_remaining_time', 0)} min left  "
              f"nozzle {s.get('nozzle_temper')}  bed {s.get('bed_temper')}")
        return 0
    if a.cmd in ("stop", "pause", "resume"):
        return cmd(c, {"print": {"command": a.cmd, "sequence_id": seq(), "param": ""}})
    if a.cmd == "send":
        return cmd(c, json.loads(a.json))

    # print
    if not a.file.endswith(".gcode.3mf"):
        sys.exit("expected a sliced .gcode.3mf (Studio/Orca: Export plate sliced file)")
    s = printer_state(c)
    state = s.get("gcode_state")
    print(f"printer: {state}")
    if state not in ("IDLE", "FINISH", "FAILED"):
        sys.exit("refusing: printer is busy")
    if not a.bed_is_clear:
        sys.exit("refusing: check the plate is empty, then pass --bed-is-clear")
    name = os.path.basename(a.file)
    if not a.no_upload:
        upload(c, a.file)
        print(f"uploaded {name}")
    env = {**({"RAW": "1"} if a.raw else {}), **({"DST_FILE": a.dst} if a.dst else {})}
    rc, _ = run_agent(c, "sdprint", [name], env)
    time.sleep(8)
    s = printer_state(c)
    started = s.get("gcode_state") in ("PREPARE", "RUNNING", "SLICING")
    print(f"printer: {s.get('gcode_state')} {s.get('subtask_name') or ''}  ->  "
          f"{'started' if started else 'did NOT start (rerun with BAMBU_DEBUG=1)'}")
    return 0 if started else 1


if __name__ == "__main__":
    sys.exit(main())
