#!/usr/bin/env bash
# Gives Claude Code on another computer SSH access to this Linux PC (a Raspberry Pi), and writes
# what it needs into claude-access-<this PC>.json next to this file. Run it as the user Claude is
# to log in as (not root; it asks for sudo):
#     bash give-claude-access.sh [--no-tailscale] [--no-funnel] [--new-key]
# It also installs Tailscale and asks to sign it in, then puts ScreenSender on a public Tailscale
# Funnel link (https://<PC>.<tailnet>.ts.net/). Run it again any time: the key stays the same
# unless started with --new-key. Details: ssh/give-access.py and ssh/README.md.
# -u: its messages and those of the programs it runs (Tailscale's login link) stay in order.
cd "$(dirname "$0")" && exec python3 -u ssh/give-access.py "$@"
