#!/usr/bin/env python3
"""Gives Claude Code on another computer SSH access to this Linux PC (Raspberry Pi OS and other
Debian-like systems) in one step, and writes everything that computer needs into one file.
Started by give-claude-access.sh in the repository root, as the user Claude is to log in as:
    bash give-claude-access.sh [--port 22] [--out <file>] [--no-tailscale] [--no-funnel] [--new-key]
The Linux counterpart of give-access.ps1. It makes sure the OpenSSH server runs and starts at boot,
adds a key for Claude to this user's ~/.ssh/authorized_keys, and writes claude-access-<this PC>.json
in the same format, with "shell": "bash". On the other computer, ssh\\import-access.ps1 reads that
file. The last steps install Tailscale and sign it in (a link and a QR code to log in with), then
turn on Tailscale Funnel: ScreenSender at a public https link (https://<this PC>.<tailnet>.ts.net/)
that opens in any browser, without Tailscale there and without port forwarding. Both go into the
file. Ctrl+C there gives up only those steps; --no-tailscale skips both, --no-funnel only Funnel.
Run it again after changing ScreenSender's port or https, so Funnel follows.
The file gives this user's access, sudo included: carry it over privately and delete it afterwards.
Safe to run again. The key stays the same while it is still authorized (a copy is kept in
~/.ssh/claude-access_ed25519); --new-key makes a new one, and the old one stops working: do that
when the file may have leaked.
"""

import argparse
import getpass
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def run(*cmd, check=True, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(cmd)} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def ip_json(*args):
    try:
        return json.loads(run("ip", "-j", *args) or "[]")
    except (SystemExit, ValueError, OSError):
        return []


# ---------------------------------------------------------------- the SSH server

def setup_server(port):
    if not shutil.which("sshd") and not Path("/usr/sbin/sshd").exists():
        print("Installing the OpenSSH server...")
        run("sudo", "apt-get", "install", "-y", "-qq", "openssh-server")
    if port != 22:
        # Port 22 stays as well: a typo in the new port must not cut anyone off.
        conf = f"# Written by ScreenSender's ssh/give-access.py\nPort 22\nPort {port}\n"
        subprocess.run(["sudo", "tee", "/etc/ssh/sshd_config.d/screensender.conf"], input=conf, text=True,
                       capture_output=True, check=True)
        run("sudo", "sshd", "-t")
    unit = "ssh" if run("systemctl", "list-unit-files", "ssh.service", check=False).count("ssh.service") else "sshd"
    run("sudo", "systemctl", "enable", unit)
    run("sudo", "systemctl", "restart" if port != 22 else "start", unit)
    if shutil.which("ufw") and "Status: active" in run("sudo", "ufw", "status", check=False):
        run("sudo", "ufw", "allow", f"{port}/tcp")
        print(f"Firewall (ufw): TCP {port} allowed")
    effective = run("sudo", "sshd", "-T", check=False)
    return re.search(r"^passwordauthentication yes$", effective, re.M) is not None


SSH_DIR = Path.home() / ".ssh"
KEY_STORE = SSH_DIR / "claude-access_ed25519"


def make_key(name):
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "key"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key))
        return key.read_text().strip() + "\n", Path(f"{key}.pub").read_text().strip()


def authorized(public_key):
    """Whether this key (by its base64 part) is in this user's authorized_keys."""
    auth = SSH_DIR / "authorized_keys"
    parts = (public_key or "").split()
    if len(parts) < 2 or not auth.exists():
        return False
    return any(len(line.split()) > 1 and line.split()[1] == parts[1] for line in auth.read_text().splitlines())


def earlier_key(out):
    """The key given before, while it is still authorized: the kept copy, or a file from an earlier run."""
    try:
        public_key = Path(f"{KEY_STORE}.pub").read_text().strip()
        if authorized(public_key):
            return KEY_STORE.read_text(), public_key
    except OSError:
        pass
    try:
        earlier = json.loads(out.read_text(encoding="utf-8"))
        if earlier.get("private_key") and authorized(earlier.get("public_key")):
            return earlier["private_key"], earlier["public_key"].strip()
    except (OSError, ValueError, AttributeError):
        pass
    return None


def keep_key(private_key, public_key):
    """A copy for the next run, readable by this user only: who can read it can log in as this user anyway."""
    for path, text in ((KEY_STORE, private_key), (Path(f"{KEY_STORE}.pub"), public_key + "\n")):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(path, 0o600)


def authorize(public_key, name):
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    SSH_DIR.chmod(0o700)
    auth = SSH_DIR / "authorized_keys"
    key_b64 = public_key.split()[1]
    lines = auth.read_text().splitlines() if auth.exists() else []
    kept = [line for line in lines
            if not line.rstrip().endswith(" " + name) and not (len(line.split()) > 1 and line.split()[1] == key_b64)]
    auth.write_text("\n".join(kept + [public_key]) + "\n")
    auth.chmod(0o600)


def host_keys():
    keys = []
    for kind in ("ed25519", "ecdsa", "rsa"):
        try:
            parts = Path(f"/etc/ssh/ssh_host_{kind}_key.pub").read_text().split()
            keys.append(f"{parts[0]} {parts[1]}")
        except (OSError, IndexError):
            pass
    return keys


# ---------------------------------------------------------------- addresses

def interfaces_and_lan():
    routes = ip_json("route", "show", "default") + ip_json("-6", "route", "show", "default")
    interfaces = []
    for link in ip_json("addr"):
        name = link.get("ifname")
        if name == "lo":
            continue
        addrs = link.get("addr_info") or []
        interfaces.append({
            "name": name,
            "mac": link.get("address"),
            "status": "Up" if link.get("operstate") in ("UP", "UNKNOWN") and "UP" in (link.get("flags") or []) else "Down",
            "ipv4": [f"{a['local']}/{a['prefixlen']}" for a in addrs if a.get("family") == "inet"],
            "ipv6": [f"{a['local']}/{a['prefixlen']}" for a in addrs if a.get("family") == "inet6"],
            "gateways": sorted({r["gateway"] for r in routes if r.get("dev") == name and r.get("gateway")}),
            "default_route": any(r.get("dev") == name for r in routes),
        })
    lan = []
    v4routes = sorted((r for r in ip_json("route", "show", "default") if r.get("gateway")),
                      key=lambda r: r.get("metric", 0))
    for r in v4routes:
        for link in ip_json("-4", "addr", "show", "dev", r["dev"]):
            for a in link.get("addr_info") or []:
                if a.get("family") == "inet" and not a["local"].startswith("169.254."):
                    lan.append({"address": a["local"], "prefix": a["prefixlen"], "interface": r["dev"],
                                "gateway": r["gateway"]})
    # A VPN that takes all traffic adds 0.0.0.0/1 and 128.0.0.0/1; the public address seen is then its exit.
    full_vpn = bool(ip_json("route", "show", "0.0.0.0/1"))
    return interfaces, lan, full_vpn


def tailscale_state():
    try:
        return json.loads(run("tailscale", "status", "--json", check=False, timeout=10) or "{}").get("BackendState")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def install_tailscale():
    print("Installing Tailscale (https://tailscale.com/install.sh)...")
    # Its own installer: adds Tailscale's apt repository, installs, starts tailscaled at boot.
    if subprocess.run("curl -fsSL https://tailscale.com/install.sh | sh", shell=True).returncode == 0 \
            and shutil.which("tailscale"):
        return
    # Some countries block tailscale.com itself but not its package repository: do what install.sh does.
    release = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', Path("/etc/os-release").read_text(), re.M))
    distro, codename = release.get("ID"), release.get("VERSION_CODENAME")
    if distro not in ("debian", "raspbian", "ubuntu") or not codename:
        raise RuntimeError("its installer failed")
    base = f"https://pkgs.tailscale.com/stable/{distro}/{codename}"
    print(f"That failed; trying Tailscale's package repository directly ({base})...")
    script = (f"set -e; curl -fsSL {base}.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg; "
              f"curl -fsSL {base}.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list; "
              "chmod 644 /usr/share/keyrings/tailscale-archive-keyring.gpg /etc/apt/sources.list.d/tailscale.list; "
              "apt-get update -qq; apt-get install -y -qq tailscale")
    if subprocess.run(["sudo", "sh", "-c", script]).returncode or not shutil.which("tailscale"):
        raise RuntimeError("it did not install")


TAILSCALED_ENV = Path("/etc/default/tailscaled")
NOISE_443 = "TS_FORCE_NOISE_443=true"


def force_noise_443():
    """Some ISPs freeze tailscaled's control connection over port 80: the sign-in goes through, but the
    network map never arrives and it stays "Logged out". Inside TLS on 443 it passes. Set before
    signing in only, as it restarts tailscaled."""
    try:
        if NOISE_443 in TAILSCALED_ENV.read_text():
            return
    except OSError:
        return  # not the Debian package's layout: leave it alone
    note = f"\n# Written by ScreenSender's ssh/give-access.py: the control connection over 443 only.\n{NOISE_443}\n"
    try:
        subprocess.run(["sudo", "tee", "-a", str(TAILSCALED_ENV)], input=note, text=True, capture_output=True, check=True)
        subprocess.run(["sudo", "systemctl", "restart", "tailscaled"], capture_output=True, check=True)
    except subprocess.CalledProcessError:
        print(f"Could not add {NOISE_443} to {TAILSCALED_ENV}; going on without it.")


def connect_tailscale():
    """Installs Tailscale and signs it in; raises RuntimeError when that does not work out."""
    if not shutil.which("tailscale"):
        install_tailscale()
    if tailscale_state() != "Running":
        force_noise_443()
    state = None
    for _ in range(60):  # tailscaled needs a moment after an install or a restart
        state = tailscale_state()
        if state and state != "NoState":
            break
        time.sleep(0.5)
    if state == "Stopped":
        # Signed in but turned off: no flags, so it starts with the settings it has.
        subprocess.run(["sudo", "tailscale", "up"])
    elif state != "Running":
        print("\nSign this computer in to Tailscale. Open the link below (or scan the QR code) in any browser,")
        print("on any device, and log in there with the Tailscale account this computer is to join; or send the")
        print("link to the owner of that account and let them open it. This waits until it is done.")
        try:
            if subprocess.run(["sudo", "tailscale", "up", "--qr"]).returncode:
                raise RuntimeError("tailscale up failed")
        except KeyboardInterrupt:
            raise RuntimeError("signing in was cancelled") from None
    for _ in range(30):
        state = tailscale_state()
        if state == "Running":
            return
        time.sleep(0.5)
    raise RuntimeError(f"it is {state}, not Running")


def tailscale():
    if not shutil.which("tailscale"):
        return None
    try:
        status = json.loads(run("tailscale", "status", "--json", timeout=10))
    except (SystemExit, ValueError, OSError, subprocess.TimeoutExpired):
        return None
    me = status.get("Self") or {}
    ips = me.get("TailscaleIPs") or []
    running = status.get("BackendState") == "Running"
    return {"state": status.get("BackendState"),
            "address": next((ip for ip in ips if ":" not in ip), None) if running else None,
            "addresses": ips, "dns_name": (me.get("DNSName") or "").rstrip("."),
            "funnel": funnel_url() if running else None}


# ---------------------------------------------------------------- Funnel: ScreenSender at a public link

def screensender_root():
    """The installed copy (the folder of its user service), which may not be this clone."""
    try:
        unit = (Path.home() / ".config/systemd/user/screensender.service").read_text()
        root = Path(re.search(r"^WorkingDirectory=(.+)$", unit, re.M).group(1).strip())
        if (root / "server.py").exists():
            return root
    except (OSError, AttributeError):
        pass
    return REPO


def funnel_target(root):
    port, https = 8005, False  # server.py's defaults
    for name in ("config.json", "config.example.json"):
        try:
            config = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        port, https = int(config.get("port") or port), bool(config.get("https"))
        break
    # ScreenSender's own certificate is self-signed: Funnel takes it as it is (+insecure) and shows
    # visitors a real one of its own.
    return f"https+insecure://127.0.0.1:{port}" if https else f"http://127.0.0.1:{port}"


def funnel_url():
    try:
        serve = json.loads(run("sudo", "-n", "tailscale", "funnel", "status", "--json", check=False, timeout=10) or "{}")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None
    for host_port, on in (serve.get("AllowFunnel") or {}).items():
        host, _, port = host_port.rpartition(":")
        if on and host:
            return f"https://{host}/" if port == "443" else f"https://{host}:{port}/"
    return None


def enable_funnel(target):
    """The first time in a Tailscale network it prints a link to allow Funnel there and waits for it."""
    try:
        if subprocess.run(["sudo", "tailscale", "funnel", "--bg", "--yes", target]).returncode:
            raise RuntimeError("tailscale funnel failed")
    except KeyboardInterrupt:
        raise RuntimeError("skipped") from None


def trace_ip(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            for line in r.read().decode().splitlines():
                if line.startswith("ip="):
                    return line[3:]
    except Exception:  # noqa: BLE001 - no internet, or no IPv6
        return None
    return None


def router_wan_ip(local_address):
    """UPnP GetExternalIPAddress: the router's own WAN address (private or 100.64/10: the provider's CGNAT)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((local_address, 0))
            s.settimeout(2.5)
            s.sendto(b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\n'
                     b"ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n", ("239.255.255.250", 1900))
            locations = set()
            while True:
                try:
                    reply = s.recv(4096).decode(errors="replace")
                except OSError:
                    break
                m = re.search(r"(?im)^LOCATION:\s*(\S+)", reply)
                if m:
                    locations.add(m.group(1))
        for location in locations:
            with urllib.request.urlopen(location, timeout=5) as r:
                xml = r.read().decode(errors="replace")
            for service in re.findall(r"<service>(.*?)</service>", xml, re.S):
                kind = re.search(r"<serviceType>([^<]*WAN(?:IP|PPP)Connection[^<]*)</serviceType>", service)
                control = re.search(r"<controlURL>([^<]+)</controlURL>", service)
                if not (kind and control):
                    continue
                body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                        f'<u:GetExternalIPAddress xmlns:u="{kind.group(1)}"/></s:Body></s:Envelope>')
                req = urllib.request.Request(urllib.parse.urljoin(location, control.group(1)), body.encode(), {
                    "Content-Type": 'text/xml; charset="utf-8"',
                    "SOAPAction": f'"{kind.group(1)}#GetExternalIPAddress"'})
                with urllib.request.urlopen(req, timeout=5) as r:
                    m = re.search(r"<NewExternalIPAddress>([^<]+)<", r.read().decode(errors="replace"))
                    if m:
                        return m.group(1)
    except Exception:  # noqa: BLE001 - no UPnP on this router
        return None
    return None


def private_ip(ip):
    return bool(re.match(r"^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)", ip or ""))


def os_name():
    name = "Linux"
    try:
        name = re.search(r'^PRETTY_NAME="?([^"\n]*)', Path("/etc/os-release").read_text(), re.M).group(1)
    except (OSError, AttributeError):
        pass
    try:
        name += ", " + Path("/proc/device-tree/model").read_text().rstrip("\0")
    except OSError:
        pass
    return f"{name}, kernel {os.uname().release}"


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--out")
    p.add_argument("--no-tailscale", action="store_true", help="do not install or sign in Tailscale")
    p.add_argument("--no-funnel", action="store_true", help="do not put ScreenSender on a public Tailscale Funnel link")
    p.add_argument("--new-key", action="store_true", help="a new key; the one given before stops working")
    a = p.parse_args()
    if os.geteuid() == 0:
        raise SystemExit("Run this as the user Claude is to log in as, not as root (it uses sudo itself).")
    computer = socket.gethostname().split(".")[0]
    user = getpass.getuser()
    out = Path(a.out) if a.out else REPO / f"claude-access-{computer}.json"
    key_name = f"claude-access@{computer}".lower()

    print("Checking sudo (it may ask for this user's password)...")
    subprocess.run(["sudo", "-v"], check=True)
    passwords = setup_server(a.port)
    key = None if a.new_key else earlier_key(out)
    if key:
        private_key, public_key = key
        print(f"Claude's key: the one already given ({public_key.split()[-1]}).")
    else:
        private_key, public_key = make_key(key_name)
        print(f"Claude's key: a new one ({key_name}); a key given earlier under that name stops working.")
    authorize(public_key, key_name)
    keep_key(private_key, public_key)

    interfaces, lan, full_vpn = interfaces_and_lan()
    ts = tailscale()
    public_v4 = trace_ip("https://1.1.1.1/cdn-cgi/trace")
    public_v6 = trace_ip("https://[2606:4700:4700::1111]/cdn-cgi/trace")
    router_wan = router_wan_ip(lan[0]["address"]) if lan else None
    public_ip = None if full_vpn else public_v4
    if not public_ip and router_wan and not private_ip(router_wan):
        public_ip = router_wan
    own = {i.split("/")[0] for f in interfaces for i in f["ipv4"] + f["ipv6"]}
    cgnat = None if not router_wan else bool(private_ip(router_wan) or (public_ip and router_wan != public_ip))
    unit = Path.home() / ".config/systemd/user/screensender.service"
    root = screensender_root()

    access = {
        "format": "screensender-access/1",
        "created": datetime.now(timezone.utc).astimezone().isoformat(),
        "computer": computer,
        "user": user,
        "account": user,
        "os": os_name(),
        "shell": "bash",
        "port": a.port,
        "key_name": key_name,
        "private_key": private_key,
        "public_key": public_key,
        "host_keys": host_keys(),
        "lan": lan,
        "tailscale": ts,
        "public_ip": public_ip,
        "public_ip_on_this_pc": bool(public_ip and public_ip in own),
        "full_tunnel_vpn": full_vpn,
        "public": {"ipv4": public_v4, "ipv4_without_vpn": None, "ipv6": public_v6,
                   "ipv6_on_this_pc": bool(public_v6 and public_v6 in own),
                   "router_wan_ipv4": router_wan, "behind_cgnat": cgnat},
        "interfaces": interfaces,
        "repo": str(root),  # the installed copy: its CLAUDE.md and runtime/ are what Claude needs
        "screensender_installed": unit.exists(),
    }
    def save():
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # it holds the private key
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(access, f, indent=2)
        os.chmod(out, 0o600)

    def show_tailscale():
        t = access["tailscale"]
        if t and t["address"]:
            print(f"Tailscale: {', '.join(t['addresses'])} {t['dns_name']}")
            print('           In https://login.tailscale.com/admin/machines choose "Disable key expiry" for this')
            print("           computer, or it drops out of Tailscale in about six months.")
        elif a.no_tailscale:
            print("Tailscale: skipped (--no-tailscale).")
        else:
            print("Tailscale: not signed in. For access from anywhere without router setup, run this again")
            print("           and sign in when it asks.")

    save()
    tailscale_done = a.no_tailscale or bool(ts and ts["address"])
    print("\n==== Claude access is ready ====")
    print(f"File:     {out}")
    print(f"Account:  {user} on {computer}, SSH port {a.port}")
    for f in interfaces:
        addrs = [x for x in f["ipv4"] + f["ipv6"] if not x.startswith(("169.254.", "fe80:"))]
        if f["status"] == "Up" and addrs:
            print(f"Interface: {f['name']}: {', '.join(addrs)}")
    if tailscale_done:
        show_tailscale()
    if public_v4:
        print(f"Public IPv4: {public_v4}" + (" (the VPN's exit)" if full_vpn else ""))
    if public_v6:
        print(f"Public IPv6: {public_v6}")
    if router_wan:
        print(f"Router WAN: {router_wan}" + (" (provider CGNAT: port forwarding cannot help)" if cgnat else ""))
    if public_ip:
        how = ("on this PC itself: reachable directly" if access["public_ip_on_this_pc"]
               else "shared by the provider: not reachable from outside" if cgnat
               else "the router's: needs a port forwarded to this PC")
        print(f"This PC on the internet: {public_ip} ({how})")
    if passwords:
        print("NOTE: the SSH server also takes passwords. Before forwarding a port to it from the internet,")
        print("      make sure every account here has a strong password, or turn password logins off.")
    print("\nGive this file to Claude on the other computer, privately (not by e-mail or chat).")
    print("It gives this account's access to this PC, sudo included. Delete it here once it has been copied.")

    # The last steps: Tailscale, then Funnel. SSH and the file are done: stopping here (Ctrl+C) gives
    # up only these.
    if not tailscale_done:
        print("\n==== Last step: Tailscale, a way in from anywhere without router setup ====")
        print("Not wanted? Press Ctrl+C (or close the window): SSH and the file above are ready without it.")
        try:
            connect_tailscale()
            access["tailscale"] = tailscale()
            save()
            print(f"\nTailscale is on; its address is in {out} now.")
        except RuntimeError as e:
            print(f"Tailscale: {e}.")
        except KeyboardInterrupt:
            print("\nTailscale: skipped.")
        show_tailscale()

    # Funnel, once Tailscale runs. Done again on every run: cheap once allowed, and it follows a
    # changed port or https.
    if a.no_funnel or a.no_tailscale or not (access["tailscale"] and access["tailscale"]["address"]):
        return
    target = funnel_target(root)
    if not access["tailscale"]["funnel"]:
        print("\n==== Tailscale Funnel: ScreenSender at a public link, for any browser ====")
        print("If a link appears below, the owner of the Tailscale account opens it and allows Funnel; this")
        print("waits for that. Not wanted? Press Ctrl+C: everything above is done.")
    try:
        enable_funnel(target)
        access["tailscale"] = tailscale()
        save()
        if not access["tailscale"]["funnel"]:
            raise RuntimeError("it is not on after all")
        print(f"ScreenSender for any browser: {access['tailscale']['funnel']} (Tailscale Funnel -> {target})")
        print("           Open to the whole internet, like a forwarded port: only the ScreenSender password guards it.")
    except RuntimeError as e:
        print(f"Funnel: {e}.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"{' '.join(e.cmd)} failed")
