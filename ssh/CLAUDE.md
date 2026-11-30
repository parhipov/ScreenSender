# SSH access: notes for Claude

The `ssh/` folder gives Claude Code on another computer a shell on a ScreenSender PC. It stands apart
from ScreenSender itself: the screen is for the user, SSH is for Claude, and each is a way in when the
other one is down. The rules in the root [CLAUDE.md](../CLAUDE.md) hold on that PC over SSH as well:
never kill ScreenSender, update it only through its task, ask before reboots and network changes.

## The pieces

| Script | Runs on | What it does |
|---|---|---|
| `install-server.ps1` | the PC, elevated | OpenSSH server started with Windows, key logins only, PowerShell as the shell, firewall rule; adds (`-PublicKey`) and removes (`-RemoveKey`) client keys |
| `setup-client.ps1` | the client, no admin | an SSH key, aliases in `~/.ssh/config`, notes for Claude in `~/.claude/CLAUDE.md`; `-Remove` forgets the PC |
| `give-access.ps1` | the PC, elevated (`give-claude-access.bat` in the root elevates and starts it) | Tailscale installed, signed in and unattended (`-NoTailscale` skips it), then Tailscale Funnel: ScreenSender at a public `https://<pc>.<tailnet>.ts.net/` (`-NoFunnel` skips it); `install-server.ps1`, plus a key for Claude, kept in `%ProgramData%\ssh\claude-access_ed25519` and reused on the next run while still authorized (`-NewKey` replaces it); writes `claude-access-<PC>.json` with the private key, account, addresses and host keys |
| `import-access.ps1` | the client, no admin | reads that file: the key, the host keys in `known_hosts`, then `setup-client.ps1` with its routes |
| `give-access.py` | a Linux PC (Raspberry Pi), as the login user with sudo (`give-claude-access.sh` in the root starts it) | the same for Linux: Tailscale (`--no-tailscale`), the OpenSSH server on and started at boot, a key in that user's `authorized_keys`, kept in `~/.ssh/claude-access_ed25519` (`--new-key`); the same file, with `"shell": "bash"` |
| `remote.ps1` | the client | runs code on the PC through the first route that works: PowerShell, or bash when the file said so (`# shell: bash` in the alias block of `~/.ssh/config`); no quote escaping, UTF-8 output, the remote exit code |

## Routes

Several independent routes, so one blocked network or one broken router does not cut the PC off:

| Alias | Route | Needs |
|---|---|---|
| `<name>-ts` | Tailscale | Tailscale on the PC and the client, signed in to the same account |
| `<name>` | public address, through the router | a forwarded port and a static IP or dynamic DNS |
| `<name>-lan` | the same network | nothing |

Tailscale is a WireGuard VPN, and some networks block VPN traffic; it then falls back to relays over
HTTPS, but its servers can be blocked too. The public route works without any third party. Set up
both when the PC is to be left alone.

## Set up the PC

Do this while the user is at the PC, in an elevated PowerShell in the install folder.

1. **Tailscale** (recommended). `give-claude-access.bat` does it as its last step, after SSH and the
   file are done (closing the window there gives up Tailscale only): it installs the signed MSI from
   pkgs.tailscale.com, runs `tailscale up --unattended --qr` (so it keeps running while nobody is
   signed in to Windows), waits for the sign-in and adds the address to the file. The login link can be opened on any device, and
   whoever logs in there owns the PC in Tailscale: the person at the PC may send the link to the user,
   who logs in with their own account. By hand: `winget install Tailscale.Tailscale`, sign in,
   `tailscale set --unattended`. In the admin console (https://login.tailscale.com/admin/machines) the
   user turns on "Disable key expiry" for this PC, or it drops out of the network after about six
   months. Install Tailscale before running `deploy\install.ps1`, so ScreenSender's certificate
   includes the Tailscale address (the server prints it at start).
2. **Tailscale Funnel**, by default right after it: `tailscale funnel --bg --yes <target>`, where the
   target is the installed ScreenSender (the `ScreenSender` task's folder, else the clone) by its
   `config.json`: `http://127.0.0.1:<port>`, or `https+insecure://127.0.0.1:<port>` with `"https": true`.
   Visitors get `https://<dns_name>/` with a real certificate, no Tailscale needed on their side; the
   link goes into the file as `tailscale.funnel` and into the server's startup lines. The first time
   in a tailnet the command prints a link to allow Funnel and waits: only the account's owner can open
   it. Over SSH the wait dies with the session, so give the user the link, then run the command again.
   It makes the page public like a forwarded port; `tailscale funnel reset` turns it off. After a
   change of `port` or `https`, run the .bat (or the command) again.
3. **SSH server:** `powershell -ExecutionPolicy Bypass -File ssh\install-server.ps1 [-Port 22]`. It
   prints the user name to log in with, a LAN example and the host key. Act on its warnings.
4. **Router** (for the public route): first find the public address and check that it takes
   incoming connections at all, as in "The public address" in the root [CLAUDE.md](../CLAUDE.md);
   behind a provider's CGNAT no forwarding helps. Then forward an external port to the PC's SSH
   port. A port other than 22 outside keeps most scanners away; logins need a key anyway.

### A Linux PC (Raspberry Pi)

1. **Tailscale, SSH server and key:** `bash give-claude-access.sh` in the repository, as the user
   ScreenSender runs as (the desktop user, `pi` on older images). It installs Tailscale with
   `https://tailscale.com/install.sh` and runs `sudo tailscale up --qr` (the sign-in works as for
   Windows; turn off key expiry as above); tailscaled is a system service, with or without a
   desktop sign-in. Funnel follows as for Windows (`sudo tailscale funnel ...`, `--no-funnel` skips
   it), with the target from the `screensender` user service's folder. It leaves password logins as they are; before a
   port is forwarded from the internet, suggest
   `echo 'PasswordAuthentication no' | sudo tee /etc/ssh/sshd_config.d/10-keys-only.conf && sudo systemctl reload ssh`,
   once a key login has been seen to work: it is the user's call.
2. **Router:** as for Windows.

## From an access file

When the user gives you a `claude-access-<PC>.json` (from `give-claude-access.bat` or `.sh` on the PC):

1. `powershell -ExecutionPolicy Bypass -File ssh\import-access.ps1 <file> [-Name <alias>] [-PublicPort <port>]`.
   `-Name` defaults to the PC's name in lower case. Add `-PublicPort` only when the router forwards
   a port to the PC; the file says whether the public address is the PC's own (`public_ip_on_this_pc`)
   or a VPN's exit (`full_tunnel_vpn`).
2. It ends by trying each alias. If none works, read the file's `lan` and `tailscale` entries: the
   client may be outside the PC's network, and Tailscale or port forwarding is then needed.
3. Never print the private key, and tell the user to delete the file on both computers. If it may have
   leaked, `give-claude-access.bat -NewKey` (`.sh --new-key`) on the PC replaces the key; a plain run
   again keeps it and only writes the file anew (new addresses, Tailscale signed in since).

## Set up a client

1. In a clone of this repository on the client:
   `powershell -ExecutionPolicy Bypass -File ssh\setup-client.ps1 -User <account on the PC> [-Name home] [-LanHost <ip>] [-TailscaleHost <name or 100.x ip>] [-PublicHost <ip or DNS name>] [-PublicPort <port>]`
   with only the routes that exist.
2. It prints an `install-server.ps1 -PublicKey "..."` line. Run that on the PC in an elevated shell.
   From afar the way there is ScreenSender: copy the line on the client, open the PC's admin shell in
   the ScreenSender page, and Ctrl+V in the page pastes it into the PC.
3. Run `setup-client.ps1` again with the same arguments: it lists which aliases work.

On macOS or Linux do the same by hand: `ssh-keygen -t ed25519 -f ~/.ssh/screensender_home`, `Host`
blocks in `~/.ssh/config` like the ones the script writes, and plain `ssh home '<PowerShell code>'`.

## Working there

- `& ssh\remote.ps1 -Name home '<code>'`, or pipe a longer script into it. Plain `ssh home '<code>'`
  works too; start the code with `[Console]::OutputEncoding = [Text.Encoding]::UTF8;` to keep
  non-English text readable. Copy files with `scp`.
- Commands run as administrator, without a desktop: GUI programs started over SSH do not appear on
  the screen. To show one there, start it in the signed-in user's session through a one-off task:

  ```powershell
  $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name  # not $env:USERDOMAIN: over SSH it is WORKGROUP
  $task = "Claude open $(Get-Random)"
  Register-ScheduledTask $task -Action (New-ScheduledTaskAction -Execute 'notepad.exe') `
      -Principal (New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive) | Out-Null
  Start-ScheduledTask $task; Start-Sleep 3; Unregister-ScheduledTask $task -Confirm:$false
  ```
- Keep each call short; start long jobs with `Start-Process` or a scheduled task and poll them.
- `install-server.ps1` restarts the SSH server. Over SSH, run it only while ScreenSender works.
- **On a Linux PC** the code runs in bash as the login user, with sudo. Programs started over SSH
  have no display either; to show one on the desktop, give it the session's:
  `WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/run/user/$(id -u) nohup foot >/dev/null 2>&1 &`
  on Wayland (Raspberry Pi OS), `DISPLAY=:0` on X11. ScreenSender there is a systemd user service:
  `systemctl --user status screensender`; the root [CLAUDE.md](../CLAUDE.md) has the rest.

## Keys

- A key is named by the comment at its end: `claude@<client computer>`.
- The client's key has no passphrase, so Claude can use it unattended; whoever can read the client
  user's files can use it. If a client is lost, remove its key on the PC (through ScreenSender if SSH
  is the lost part): `ssh\install-server.ps1 -RemoveKey claude@<client computer>`. On a Linux PC,
  delete the line ending in that name from `~/.ssh/authorized_keys`.

## Troubleshooting

- **Where OpenSSH comes from:** `install-server.ps1` installs `ssh\openssh\OpenSSH-Win64-*.msi`
  (Microsoft's Win32-OpenSSH, checked for Microsoft's signature) into `C:\Program Files\OpenSSH`, with
  no internet. Only without a matching MSI (an ARM PC) does it use the Windows feature, which can time
  out on Windows Update (0x80072EE2), and then GitHub. An OpenSSH already installed (System32 or
  Program Files) is used as it is. To update the bundled one, replace the MSI with a newer release.

- **Permission denied (publickey):** the key is not on the PC yet (run the `-PublicKey` line), `-User`
  is wrong, or the client's private key is readable by others. `setup-client.ps1` fixes the key's
  permissions when run again.
- **Tailscale where the ISP interferes** (seen in Russia, 2026-11): tailscale.com itself may be
  blocked while pkgs.tailscale.com, login and controlplane work; `give-access.py` then installs from
  pkgs.tailscale.com's apt repository directly. The sign-in may go through ("Login successful",
  `machineAuthorized=true` in `journalctl -u tailscaled`) and yet the node stays "Logged out" with
  "map response long-poll timed out": the ISP freezes the control connection over port 80. The fix is
  `TS_FORCE_NOISE_443=true` in `/etc/default/tailscaled` (Windows: `%ProgramData%\Tailscale\tailscaled-env.txt`)
  and a restart of tailscaled; both scripts set it before signing in. A restart before the first
  network map arrives forgets the sign-in: sign in again.
- **Connection timed out or refused:** that route is down. Check the firewall rule "ScreenSender SSH"
  and `Get-Service sshd` on the PC, the router's forwarding, or `tailscale status`.
- **kex_exchange_identification: Connection closed by remote host:** something on the way accepts the
  connection and drops it (a firewall or proxy in that network), or nothing listens there.
- **Every plain ssh command starts with an error about a profile:** the PC user's PowerShell profile
  cannot run under the execution policy. `remote.ps1` hides it; `Set-ExecutionPolicy -Scope
  CurrentUser RemoteSigned` on the PC fixes it, which is the user's call.
