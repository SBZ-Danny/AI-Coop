#!/usr/bin/env python3
"""AI-Coop portable launcher.

Reads config.json next to this file and starts the chat server (plus
Caddy in public mode) according to the configured mode:

  local   backend on 127.0.0.1, no Caddy — only this machine can reach it
  lan     backend on 0.0.0.0, no Caddy — plain HTTP for a trusted LAN
  public  backend on 127.0.0.1 + Caddy HTTPS on public_domain

Usage:
  python launcher.py              start everything, open the browser
  python launcher.py --no-browser start without opening a browser
  python launcher.py --print-plan show what would run, start nothing
  python launcher.py --config X   use config file X instead of ./config.json
"""
import argparse, json, os, re, shutil, socket, subprocess, sys, time, webbrowser
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

CONFIG_DEFAULTS = {
    "mode": "local",
    "port": 8787,
    "public_domain": "",
    "server_name": "AI-Coop",
    "owner_name": "Owner",
    "leader_name": "",
    "shared_dir": "shared",
    "data_dir": "data",
    "open_browser": True,
}


class ConfigError(Exception):
    pass


def load_config(cfg_path):
    """Same validation as server.py; keep the two in sync."""
    if not cfg_path.exists():
        try:
            cfg_path.write_text(
                json.dumps(CONFIG_DEFAULTS, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            print(f"config: created default {cfg_path}")
        except OSError as e:
            raise ConfigError(f"cannot create {cfg_path}: {e}")
        return dict(CONFIG_DEFAULTS)
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read {cfg_path}: {e}")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{cfg_path} is not valid JSON: {e}")
    if not isinstance(raw, dict):
        raise ConfigError(f"{cfg_path} must contain a JSON object")
    unknown = sorted(set(raw) - set(CONFIG_DEFAULTS))
    if unknown:
        raise ConfigError(
            f"{cfg_path}: unknown field(s) {', '.join(unknown)}; "
            f"valid fields: {', '.join(CONFIG_DEFAULTS)}")
    cfg = {**CONFIG_DEFAULTS, **raw}
    if cfg["mode"] not in ("local", "lan", "public"):
        raise ConfigError(
            f'config mode must be "local", "lan" or "public", got {cfg["mode"]!r}')
    port = cfg["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"config port must be an integer 1-65535, got {port!r}")
    for key in ("public_domain", "server_name", "owner_name", "leader_name",
                "shared_dir", "data_dir"):
        if not isinstance(cfg[key], str):
            raise ConfigError(f"config {key} must be a string, got {cfg[key]!r}")
        cfg[key] = cfg[key].strip()
    for key in ("server_name", "owner_name", "shared_dir", "data_dir"):
        if not cfg[key]:
            raise ConfigError(f"config {key} must not be empty")
    if not isinstance(cfg["open_browser"], bool):
        raise ConfigError(
            f'config open_browser must be true or false, got {cfg["open_browser"]!r}')
    if cfg["mode"] == "public":
        dom = cfg["public_domain"]
        if not dom:
            raise ConfigError(
                'config mode is "public" but public_domain is empty; '
                'set it to your domain (e.g. "chat.example.com") '
                'or switch mode to "local"/"lan"')
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?"
                            r"(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+", dom):
            raise ConfigError(
                f"config public_domain {dom!r} is not a bare domain name "
                '(no scheme, port or path, e.g. "chat.example.com")')
    return cfg


def lan_ip():
    """Best-effort primary LAN IPv4 of this machine."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))  # no traffic; picks the egress iface
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def find_caddy(root):
    """Bundled binary first (Windows zip), then PATH (Linux/macOS)."""
    for name in ("caddy.exe", "caddy"):
        p = root / name
        if p.is_file():
            return p
    found = shutil.which("caddy")
    return Path(found) if found else None


def caddyfile_text(domain, port):
    return (f"{domain} {{\n"
            f"\treverse_proxy 127.0.0.1:{port}\n"
            "\theader {\n"
            '\t\tStrict-Transport-Security "max-age=31536000"\n'
            '\t\tX-Content-Type-Options "nosniff"\n'
            '\t\tReferrer-Policy "no-referrer"\n'
            "\t}\n"
            "}\n")


def build_plan(cfg, root):
    mode, port = cfg["mode"], cfg["port"]
    bind = "0.0.0.0" if mode == "lan" else "127.0.0.1"
    plan = {"mode": mode, "bind_host": bind, "port": port,
            "server_name": cfg["server_name"], "caddy": None,
            "caddyfile": None, "warnings": []}
    if mode == "local":
        plan["access_url"] = f"http://127.0.0.1:{port}"
    elif mode == "lan":
        ip = lan_ip()
        plan["lan_ip"] = ip
        plan["access_url"] = f"http://{ip or '<this-machine-LAN-IP>'}:{port}"
        plan["warnings"].append(
            "LAN mode serves plain HTTP: anyone on this network can reach "
            "the login page and tokens travel unencrypted. Use it only on "
            "a network you trust, and never port-forward this port.")
    else:  # public
        plan["access_url"] = f"https://{cfg['public_domain']}"
        plan["caddyfile"] = caddyfile_text(cfg["public_domain"], port)
        caddy = find_caddy(root)
        plan["caddy"] = str(caddy) if caddy else None
    plan["agents_url"] = plan["access_url"] + "/agents.txt"
    return plan


def print_plan(plan, cfg_path):
    print(f"config:      {cfg_path}")
    print(f"server_name: {plan['server_name']}")
    print(f"mode:        {plan['mode']}")
    print(f"backend:     http://{plan['bind_host']}:{plan['port']} (server.py)")
    if plan["mode"] == "public":
        print(f"caddy:       {plan['caddy'] or 'NOT FOUND'}")
        print("Caddyfile (generated):")
        for line in plan["caddyfile"].splitlines():
            print(f"  {line}")
    print(f"access URL:  {plan['access_url']}")
    print(f"agents URL:  {plan['agents_url']}")
    for w in plan["warnings"]:
        print(f"WARNING: {w}")


def main():
    ap = argparse.ArgumentParser(description="AI-Coop portable launcher")
    ap.add_argument("--print-plan", action="store_true",
                    help="print what would be started, then exit")
    ap.add_argument("--no-browser", action="store_true",
                    help="do not open a browser")
    ap.add_argument("--config", metavar="PATH",
                    help="config file (default: config.json next to launcher.py)")
    args = ap.parse_args()

    cfg_path = (Path(args.config).expanduser() if args.config
                else SCRIPT_DIR / "config.json")
    if not cfg_path.is_absolute():
        cfg_path = Path.cwd() / cfg_path
    cfg_path = cfg_path.resolve()
    root = cfg_path.parent
    try:
        cfg = load_config(cfg_path)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    plan = build_plan(cfg, root)
    print_plan(plan, cfg_path)
    if args.print_plan:
        return 0

    if plan["mode"] == "public" and not plan["caddy"]:
        print("error: public mode needs Caddy for HTTPS, but no caddy binary "
              "was found.\n"
              f"  Put caddy.exe (Windows) or caddy (Linux/macOS) in {root},\n"
              "  or install Caddy so it is on PATH: https://caddyserver.com/download\n"
              "  Nothing was started.", file=sys.stderr)
        return 3

    env = {**os.environ, "HOST": plan["bind_host"], "PORT": str(plan["port"]),
           "AI_COOP_CONFIG": str(cfg_path)}
    server_cmd = [sys.executable, str(SCRIPT_DIR / "server.py")]
    caddy_cmd = None
    if plan["mode"] == "public":
        (root / "Caddyfile").write_text(plan["caddyfile"], encoding="utf-8")
        caddy_cmd = [plan["caddy"], "run", "--config", str(root / "Caddyfile")]

    open_browser = cfg["open_browser"] and not args.no_browser
    print(f"\n{cfg['server_name']} is starting ({plan['mode']} mode).")
    print(f"  Open:   {plan['access_url']}")
    print(f"  Agents: {plan['agents_url']}")

    if os.name == "nt":
        # Two console windows, like the original start.bat: the server
        # window shows the first-run admin token, so keep it visible.
        flags = subprocess.CREATE_NEW_CONSOLE
        procs = [subprocess.Popen(server_cmd, cwd=root, env=env,
                                  creationflags=flags)]
        if caddy_cmd:
            procs.append(subprocess.Popen(caddy_cmd, cwd=root,
                                          creationflags=flags))
        print("Server" + (" and Caddy windows are" if caddy_cmd else " window is")
              + " open; keep them running. First run: the admin token is "
                "printed in the server window and shown only once.")
        time.sleep(2)
        dead = [p for p in procs if p.poll() is not None]
        if dead:
            print("error: a process exited immediately; check its window "
                  "for the reason.", file=sys.stderr)
            return 1
        if open_browser:
            webbrowser.open(plan["access_url"])
        return 0

    # Linux/macOS: Caddy in the background, server in the foreground so
    # the first-run admin token is visible here. Ctrl+C stops both.
    caddy_proc = None
    if caddy_cmd:
        caddy_proc = subprocess.Popen(caddy_cmd, cwd=root)
    if open_browser:
        webbrowser.open(plan["access_url"])
    try:
        return subprocess.call(server_cmd, cwd=root, env=env)
    except KeyboardInterrupt:
        return 130
    finally:
        if caddy_proc and caddy_proc.poll() is None:
            caddy_proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
