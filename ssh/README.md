# SSH access

**English** | [Русский](README.ru.md)

ScreenSender shows you the screen. This folder adds a second way into the same Windows PC: an SSH
server, so that Claude Code (or you) on another computer can run commands there, copy files, and fix
ScreenSender itself if it ever stops. It is separate from ScreenSender and can be used without it.

## What is here

- `install-server.ps1`: run on the PC as administrator. Installs the Windows OpenSSH server, starts it
  with Windows, allows key logins only, makes PowerShell the shell, opens the port in the firewall,
  and adds or removes client keys.
- `setup-client.ps1`: run on the computer you connect from. Makes a key, adds short names for the PC
  to `~/.ssh/config`, and tells Claude Code there how to work with the PC.
- `give-access.ps1` (started by `give-claude-access.bat` in the root) and `import-access.ps1`: the
  same set-up the other way round, in one step on the PC and one file carried over.
- `remote.ps1`: runs PowerShell code on the PC through the first route that works, without quote
  escaping and with readable output.

## Routes

You can reach the PC three ways, and set up as many as you like:

| Name | Route | Needs |
|---|---|---|
| `home-ts` | [Tailscale](https://tailscale.com), a private network between your devices | Tailscale on both computers |
| `home` | your public IP or a dynamic DNS name | a port forwarded on the router |
| `home-lan` | the same local network | nothing |

Tailscale needs no open ports and survives a changing IP, but some networks block VPN traffic; the
public route then still works. Each route is independent of the others.

## The quickest way: one file

On the PC, put this repository anywhere and double-click `give-claude-access.bat` in its root.
Windows asks for admin rights once. It sets up the SSH server, makes a key for Claude, and writes
`claude-access-<PC name>.json` next to the .bat: the key, the Windows account, the PC's addresses
(local network, Tailscale, public) and its host keys.

The last step is [Tailscale](https://tailscale.com): the .bat installs it and waits while it is
signed in, then adds its address to the file. Whoever does not want Tailscale just closes the window
at that point: SSH and the file are ready without it. To sign Tailscale in, it shows a link and a QR code. They can be opened on any device: whoever logs
in there decides whose Tailscale network the PC joins. So the person at the PC needs no account and
no password of yours: they send you the link, you open it and log in with your account, and the
.bat goes on by itself. Afterwards, in https://login.tailscale.com/admin/machines, choose "Disable
key expiry" for the PC, or it drops out of Tailscale in about six months. To skip Tailscale, start
the .bat from a command prompt as `give-claude-access.bat -NoTailscale`.

Then it turns on [Tailscale Funnel](https://tailscale.com/kb/1223/funnel): ScreenSender at a public
link such as `https://home-pc.<your tailnet>.ts.net/`, with a real certificate, that opens in any
browser, with no Tailscale on the phone and no port forwarded on the router. The first time in a
Tailscale network it shows a link to allow Funnel there: the owner of the account opens it and
presses Enable, and the .bat goes on. The link goes into the file and into ScreenSender's startup
output. It is open to the whole internet, like a forwarded port: only ScreenSender's password guards
it. `-NoFunnel` skips this step; `tailscale funnel reset` on the PC turns it off. After changing
ScreenSender's `port` or `https`, run the .bat again so Funnel follows.

Take that file to your computer privately (a USB stick, your own cloud folder), and give it to Claude
Code there, or import it yourself:

```
powershell -ExecutionPolicy Bypass -File ssh\import-access.ps1 claude-access-HOME-PC.json
```

The PC is then `home-pc` (`home-pc-lan`, `home-pc-ts`) for ssh and Claude. Delete the file on both
computers afterwards: whoever has it has administrator access to the PC.

Running the .bat again is safe, for example after the network changed: it writes the file anew
with the same key (a copy stays on the PC, readable by administrators only). If the file may have
leaked, run `give-claude-access.bat -NewKey`: the old key stops working.

Without Tailscale, the way in from outside the PC's network is a port forwarded on the router: then
add `-PublicPort <outside port>` to the import.

### A Raspberry Pi or another Linux PC

On the Pi, in a terminal, as the user Claude should log in as (not root):

```
sudo apt install -y git
git clone https://github.com/parhipov/ScreenSender.git ~/ScreenSender
bash ~/ScreenSender/give-claude-access.sh
```

It asks for sudo, installs and starts the OpenSSH server (Raspberry Pi OS ships with it off), adds a
key for Claude to that user's `~/.ssh/authorized_keys` and writes the same kind of file; Tailscale
and Funnel come last, as above (Ctrl+C there skips them). Import it on your
computer as above; `remote.ps1` then runs bash code there instead of PowerShell. `--no-tailscale`,
`--no-funnel` and `--new-key` work as `-NoTailscale`, `-NoFunnel` and `-NewKey` above. It does not switch password logins off:
do that yourself before you forward a port to the Pi from the internet.

## Set up step by step

On the PC, in PowerShell run as administrator, in the repository folder:

```
powershell -ExecutionPolicy Bypass -File ssh\install-server.ps1
```

On your computer, in the repository folder (no admin needed); give the routes you have:

```
powershell -ExecutionPolicy Bypass -File ssh\setup-client.ps1 -User <your Windows account on the PC> -LanHost 192.168.1.20 -TailscaleHost home-pc -PublicHost my.ddns.net -PublicPort 22022
```

It prints a line with `-PublicKey "ssh-ed25519 ..."`: run that line on the PC as administrator. If you
are not at the PC, paste it through ScreenSender (copy it, then Ctrl+V in the ScreenSender page).
Run `setup-client.ps1` again to see which routes work.

## Use

```
ssh home-lan                                   # an interactive PowerShell on the PC
& ssh\remote.ps1 'Get-Service sshd'            # one command, best route
Get-Content job.ps1 -Raw | & ssh\remote.ps1    # a script
scp report.pdf home-lan:Desktop/               # files
```

Commands run as administrator and without a desktop: programs started over SSH do not show up on the
screen.

## Security

- Only key logins; passwords are switched off.
- Whoever has the key on your computer has administrator access to the PC. If that computer is lost,
  remove its key on the PC: `ssh\install-server.ps1 -RemoveKey claude@<that computer>`.
- To forget the PC on your computer: `ssh\setup-client.ps1 -Name home -Remove`.
- Claude Code asks before every command it runs; keep it that way for commands on the PC.

For Claude: [CLAUDE.md](CLAUDE.md) has the details, including Tailscale setup and troubleshooting.
