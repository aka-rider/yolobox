# yolobox

A development sandbox for coding agents. It is one NixOS virtual machine, run by Lima on a Mac or by libvirt on a Linux PC. The agent works inside it as an account with no `sudo`. The VM mounts nothing from the host, and files move only through git and `yo cp`.

It protects against:

- an agent that runs `rm -rf ~` or pipes a script from the internet into `sudo`
- a supply chain attack in a package the agent installs
- macOS `systempolicyd` scanning every build write, which makes builds slow

It does not lock the agent in. The VM reaches the internet, but not your computer or your local network.

## Prerequisites

- [1Password](https://1password.com/) with its [SSH agent turned on](https://www.1password.dev/ssh)
- the system's own Python, 3.9 or newer
- git, ssh and fzf
- [Herdr](https://herdr.dev/), which is optional but highly recommended
- on a Mac: [Lima](https://lima-vm.io/)
- on Linux: Fedora on x86_64 with KVM, plus libvirt, passt and `xorriso`

On Linux, a helper script installs libvirt, passt and `xorriso` and sets up the host. Run it once per host, from a checkout of this repo:

```bash
sudo bash linux/host-setup.sh
```

In 1Password, create an `SSH Key` item of type Ed25519 named `yolobox-disk`. It is the key to the VM's encrypted disk. On Linux, also create an Ed25519 `SSH Key` item named `yolobox-operator`, which `yo` logs in to the VM with. Put both items in a vault that the 1Password SSH agent serves.

**Caution.** The disk has no recovery key. If you lose the `yolobox-disk` item, you lose the disk. Approve a `yolobox-disk` prompt only while you run `yo up`, `yo bootstrap` or `yo disk-grow` yourself. The VM can also ask the forwarded 1Password agent for that signature, and one approved signature is the disk passphrase.

## Install

### Homebrew

```bash
brew install aka-rider/tap/yolobox                    # Mac
```

### Nix

On an Apple silicon Mac or on Linux:

```bash
nix profile install github:aka-rider/yolobox/v<version>
```

## Create or recreate the VM

```bash
yo bootstrap [--cpus <N>] [--memory <GiB>] [--disk <GiB>]
```

Without flags, the VM gets 16 GiB of memory, a 100 GiB disk, and one CPU fewer than the host has, at most 4. The minimum is 4 GiB of memory and a 40 GiB disk.

The first bootstrap encrypts the disk in place. On a large disk that can take many minutes.

When `yo bootstrap` runs in a terminal, it offers to add this line to the top of `~/.ssh/config`. Accept it. Herdr, VS Code and Zed find the VM through it, and `yo code` and `yo zed` refuse to run without it:

```
Include ~/.local/state/yolobox/instances/*/user.ssh.config ~/.lima/*/user.ssh.config
```

## Daily use

The VM has two accounts.

### As the agent

`agent` is a restricted account without `sudo`.

The author prefers to work with the VM through [Herdr](https://herdr.dev/). When `herdr` is on your `PATH`, `yo bootstrap` adds the box to herdr's machine list.

Without herdr, `yo enter` opens a shell as the agent.

The VM accepts ssh logins only from your computer. If the agent could log in from anywhere else, an agent in one box could log in to any other yolobox and escape its VM.

### As the operator

The operator has your host account's name and `sudo`. You rarely need this account. It is for maintenance and troubleshooting. Run `yo ssh` to log in as the operator.

### At a glance

| Command | What it does |
|---|---|
| `yo enter [proj]` | a shell as the agent, in the mirror of your current directory or in a project |
| `yo ssh [cmd...]` | a shell or one command as the operator, for maintenance |
| `yo code [proj]`, `yo zed [proj]` | VS Code Remote-SSH or Zed, as the agent |
| `yo cp SRC... DST` | copy like `scp`. A leading `:` marks a path in the VM |
| `yo up [--memory GiB] [--cpus N] [--disk GiB]` | start and unlock the VM. A stopped box first takes the memory and CPU count asked for, and grows to the disk asked for (it boots twice). Each start prints the box's RAM, CPUs and disk used/max |
| `yo down` | stop the VM |
| `yo status` | describe the VM. Exits 1 when any check warns |
| `yo gc [--deep] [--yes]` | report disk usage. `--yes` reclaims caches, Go's included. `--deep --yes` also removes build output (`node_modules`, `.venv`, cargo's `target`, `go clean`) and unused podman images |
| `yo disk-grow <GiB>` | grow the disk |
| `yo port <guest-port>` | Linux hosts only: open a VM port on the host's `127.0.0.1` |
| `yo aws-check` | check every allow-listed AWS profile from inside the VM |
| `yo destroy [--yes]` | list the VM and everything on it, or delete them with `--yes` |
| `yo -m <NAME> <command>` | drive a second machine instead of the default `yolobox` |

Run `yo help <command>` or `yo <command> --help` for details.

## Git

Add the VM as a git remote over ssh. The host is `lima-yolobox`, or `lima-NAME` for `yo -m NAME`, on a Mac and on Linux:

```bash
git remote add box agent@lima-yolobox:code/project    # the agent's ~/code/project
```

Every checkout in the VM accepts a push into its current branch while its worktree is clean. Review what the agent committed before you run any of it on the host.

## Devbox

The author prefers to manage development tools with [devbox](https://www.jetify.com/devbox), which gives each project a reproducible environment. The VM has devbox installed.

```bash
cd ~/code/[proj]
devbox init
devbox add <go|python|nodejs>
devbox shell
```

Devbox also lets you keep several versions of one tool without conflicts, such as Python 3.14 and Python 3.9.

## Secrets

1Password's SSH agent and the AWS credentials reach the VM over reverse unix sockets.

For AWS, log in on the host and pick the profile per process in the VM. `yo` allows every SSO profile in the host's `~/.aws/config` that names a `region`:

```bash
aws sso login --profile <profile>                             # on the host
AWS_PROFILE=<profile> aws sts get-caller-identity             # in the VM
```

Avoid long-lived credentials. For example, give the `gh` CLI a scoped token. Try not to store unencrypted credentials on the VM's disk.

## Make it yours

Put extra packages or settings in `/etc/yolobox/local.nix` inside the VM. The file is a NixOS module. Then rebuild as the operator (`yo ssh`) with `yolobox-guest rebuild switch`.

Set `yolobox.swapSizeMiB` to change the swapfile. It is 16384 by default, and 0 means no swapfile.

When in doubt, ask your agent.
