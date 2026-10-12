#!/usr/bin/env python3

import argparse
import os
import socket
import subprocess
import sys
import time

config_dir = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "wake-host"
)
timeout = 30


def read_config(path):
    """Parse KEY=VALUE lines, ignoring blank lines and # comments."""
    config = {}
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip()
    return config


def send_magic_packet(mac):
    try:
        mac_bytes = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    except ValueError:
        mac_bytes = b""
    if len(mac_bytes) != 6:
        raise ValueError(f"invalid MAC address '{mac}'")
    packet = b"\xff" * 6 + mac_bytes * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, ("255.255.255.255", 9))


def host_up(host, port):
    if port:
        try:
            with socket.create_connection((host, port), timeout=2):
                return True
        except OSError:
            return False
    return (
        subprocess.run(
            ["ping", "-c", "1", "-W", "2", host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def main():
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=f"""\
Wake a machine with a magic packet and wait (up to {timeout}s) until it's
reachable. Does nothing if it's already up.

Each machine has a file in {config_dir} named <host>.conf, where <host> is
anything resolvable (mDNS name, DNS name or IP), defining:
  MAC=...   address to send the magic packet to (required)
  PORT=...  TCP port that answers once it's up (optional; pinged otherwise)""",
    )
    parser.add_argument(
        "host",
        nargs="?",
        help=f"machine to wake (default: the host named in {config_dir}/default)",
    )
    args = parser.parse_args()

    host = args.host
    if not host:
        try:
            with open(os.path.join(config_dir, "default")) as f:
                host = f.readline().strip()
        except FileNotFoundError:
            pass
    if not host:
        parser.print_help(sys.stderr)
        sys.exit(1)

    conf = os.path.join(config_dir, f"{host}.conf")
    try:
        config = read_config(conf)
    except FileNotFoundError:
        sys.exit(f"No config for '{host}' at {conf}")

    mac = config.get("MAC")
    if not mac:
        sys.exit(f"No MAC set in {conf}")
    port = int(config["PORT"]) if config.get("PORT") else None

    # Already awake: nothing to do
    if host_up(host, port):
        return

    try:
        send_magic_packet(mac)
    except ValueError as e:
        sys.exit(f"{conf}: {e}")

    end = time.monotonic() + timeout
    while not host_up(host, port) and time.monotonic() < end:
        time.sleep(2)


if __name__ == "__main__":
    main()
