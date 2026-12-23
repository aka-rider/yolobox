# yolobox

A development sandbox for coding agents. It is one NixOS virtual machine, run by Lima on a Mac or by libvirt on a Linux PC. The agent works inside it as an account with no `sudo`.
It protects you from an agent that runs `rm -rf ~`, from a malicious package it installs, and from slow builds caused by macOS scanning every write.

## What it promises

- The VM mounts nothing from the host. Files move only through git and `yo cp`.
- The VM reaches the internet, but not your computer or your local network, apart from DNS. A Linux host enforces this a second time, outside the VM.
- The VM accepts ssh logins only from its host. An agent in one box cannot log in to another box and escape its VM.
- The disk is encrypted. No key, passphrase or token is stored on disk by `yo`.
- `yo cp` never copies `.git`, `.envrc`, `.vscode` and other paths that run code back to your computer.

Your 1Password SSH agent is forwarded into every agent session. **Warning.** Never approve a 1Password prompt for `yolobox-disk` unless your own `yo up`, `yo bootstrap` or `yo disk-grow` is waiting for it. One approved signature is the disk passphrase.

## Prerequisites

- [1Password](https://1password.com/) with its [SSH agent turned on](https://www.1password.dev/ssh)
- Python 3.9 or newer, git, ssh and fzf
- [Herdr](https://herdr.dev/), optional but highly recommended
- on a Mac, [Lima](https://lima-vm.io/)
- on Linux, Fedora on x86_64 with KVM. Run `sudo bash linux/host-setup.sh` from a checkout once per host. It installs libvirt, passt and `xorriso` and sets up the host.

In 1Password, create an Ed25519 `SSH Key` item named `yolobox-disk`, the key to the VM's disk. On Linux, and on a device that attaches to a remote box, also create `yolobox-operator`, which `yo` logs in with. Put them in a vault that the SSH agent serves.

**Caution.** The disk has no recovery key. If you lose `yolobox-disk`, you lose the virtual machine.

## Install

With Homebrew, on a Mac:

```bash
brew install aka-rider/tap/yolobox
```

With Nix, on an Apple silicon Mac or on Linux:

```bash
nix profile install github:aka-rider/yolobox/v<version>
```

### Upgrading to this version

Run the OLD `yo down` before the first `yo up` of the new version. The new version does not recognise an AWS broker that the old one started, so `yo destroy` would not stop it. Then move the box over, without destroying it:

```bash
yo up && yo bootstrap
```

## First run

```bash
yo bootstrap [--cpus <N>] [--memory <GiB>] [--disk <GiB>]
```

Without flags, a new VM gets 16 GiB of memory, a 100 GiB disk, and one CPU fewer than the host has, at most 4. The minimum is 4 GiB of memory and a 40 GiB disk.

The first bootstrap encrypts the disk in place, which can take many minutes on a large disk. Do not stop the VM or the host meanwhile. 1Password asks you to approve the key.

A `yo` run from a checkout has no release to build, so give it one with `--version` (a release such as `1.7.2`, a branch, or `github:OWNER/REPO/REF`).

`yo bootstrap` offers to add this line to the top of `~/.ssh/config`. Accept it. Herdr, VS Code and Zed find the VM through it, and `yo code` and `yo zed` refuse to run without it:

```
Include ~/.local/state/yolobox/instances/*/user.ssh.config ~/.lima/*/user.ssh.config
```

## Daily use

The VM has two accounts. `agent` has no `sudo` and runs your coding agents. The operator has your host account's name and `sudo`, and is for maintenance and troubleshooting.

When `herdr` is on your `PATH`, `yo bootstrap` adds the box to herdr's machine list. Without herdr, `yo enter` opens a shell as the agent.

| Command | What it does |
|---|---|
| `yo up [--memory GiB] [--cpus N] [--disk GiB]` | start and unlock the VM. A stopped box first takes the size asked for. A new disk size boots it twice |
| `yo down` | stop the VM |
| `yo bootstrap [--version REF]` | create or rebuild the VM from a release or branch |
| `yo status` | describe the VM. Exits 1 when a check warns |
| `yo enter [proj]` | a shell as the agent, in the twin of your current directory or in a project |
| `yo ssh [cmd...]` | a shell or one command as the operator |
| `yo code [proj]`, `yo zed [proj]` | VS Code Remote-SSH or Zed, as the agent |
| `yo cp SRC... DST` | copy like `scp`. A leading `:` marks a path in the VM |
| `yo gc [--deep] [--yes]` | report disk usage. `--yes` reclaims caches. `--deep --yes` also removes git-ignored build output that has its manifest beside it, and unused podman images |
| `yo disk-grow <GiB>` | grow the disk. Disks never shrink |
| `yo port <guest-port>` | Linux only: open a VM port on the host's `127.0.0.1`. A Mac mirrors ports by itself |
| `yo aws-check` | check every allowed AWS profile from inside the VM |
| `yo destroy [--yes]` | list what it would delete, or delete the VM and everything on it with `--yes` |
| `yo -m <NAME> <command>` | drive a second machine instead of the default `yolobox` |
| `yo -m ssh://[user@]host[:port] up` | attach this device to a box that runs on another host |

`yo help <command>` or `yo <command> --help` gives details, and `yo --version` the version.

## A box on another host

```bash
yo -m ssh://[user@]host[:port] up
```

Every command takes the full address: `yo -m ssh://[user@]host[:port] <command>`. The host is a DNS name or an IP address. Write an IPv6 address in brackets, as in `ssh://me@[2001:db8::1]:2222`. Port 22 is the same box as no port.

This device names the box `ssh_<host>[_<port>]`, for example `ssh_box.example.test` or `ssh_2001-db8--1_2222`. Herdr shows the box under that name. A bare `ssh` reaches it as `lima-ssh_<host>[_<port>]`. A long address can be too long for the unix sockets yo makes, and then yo refuses it: use a shorter host name.

The box keeps running on its own host. A box as built admits logins only from its own host, so its `/etc/yolobox/local.nix` must first open a way in, for example a mesh VPN. It must also accept your `yolobox-operator` key, as a box on a Linux host does.

The first attach prints the fingerprint of each host key it pins. Compare it with `ssh-keygen -lf /etc/ssh/ssh_host_<type>_key.pub` on the box. If an attach fails, run the same `yo up` again. To forget the box, run `yo -m ssh://[user@]host[:port] destroy --yes`. That removes only this device's registration.

`down`, `bootstrap`, `disk-grow`, `port` and `status` run on the box's own host: `ssh -A HOST yo -m INSTANCE <command>`. A host without 1Password uses the agent you forward with `ssh -A`.

## Secrets and AWS

1Password's SSH agent and AWS credentials reach the VM over reverse unix sockets. For AWS, log in on the host and pick the profile per process in the VM. `yo` allows every SSO profile in the host's `~/.aws/config` that names a `region`, and the host needs the `aws` CLI:

```bash
aws sso login --profile <profile>                             # on the host
AWS_PROFILE=<profile> aws sts get-caller-identity             # in the VM
```

Avoid long-lived credentials. For example, give the `gh` CLI a scoped token.

## Make it yours

Put extra packages or settings in `/etc/yolobox/local.nix` inside the VM. The file is a NixOS module. Then rebuild as the operator (`yo ssh`) with `yolobox-guest rebuild switch`. Set `yolobox.swapSizeMiB` to size the swapfile (16384 by default, 0 means none).

The VM has [devbox](https://www.jetify.com/devbox) for per-project tools: `devbox init`, `devbox add python`, `devbox shell`.

## Troubleshooting

Start with `yo status`, which names what is wrong and the command that fixes it.

- **A forward or the AWS broker is down** (after the host slept, for example): run `yo up`. Any `yo ssh`, `enter`, `cp`, `code` or `zed` also restores them.
- **The box waits for its passphrase** after a reboot: run `yo up`.
- **The disk is full:** `yo gc`, then `yo gc --yes`. To get more room, `yo disk-grow <GiB>`.
- **Size flags are refused:** run `yo down` first, since they apply only to a stopped box.
- **`limactl stop` hangs** on a Mac: `yo down` prints the way out. Do not force a box off while it may be encrypting its disk.
- **ssh says the host key changed:** find out why first. If the change is expected, delete `known_hosts` in the box's directory (`~/.lima/<name>` or `~/.local/state/yolobox/instances/<name>`), then run `yo up`.
- **The box is beyond repair:** `yo destroy --yes && yo bootstrap`. This deletes everything on it.
