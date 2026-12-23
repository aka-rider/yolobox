# Working on yolobox

The model, the files, the checks, and facts the code cannot show. Read `CONSTITUTION.md` next.

## The model

- `yo` runs on the host. `yolobox-guest` runs in the box and answers the ssh calls of `yo`. A new guest subcommand exists on a box only after a rebuild.
- The operator has the host account's name, uid 501 and `wheel`. Every coding session runs as `agent`, uid 1000, with no `sudo`.
- `yo` picks a driver from the host OS: Lima (vz) on macOS, libvirt (`qemu:///system`, passt, sVirt) on Linux. The guest has Lima's address plan on both and is never told which OS runs it. A Linux host runs x86_64 only.
- A box on another host (`yo -m ssh://...`) has no hypervisor on this device. `cli.chosen_box` decides once which kind it is. `yo up` only attaches to it: it checks the banner, writes the ssh config (`<instance>/user.ssh.config`, which marks the box attached), and registers the pin, herdr machine and forwards. The box's name here is `ssh_<host>[_<port>]` (`state.box.name`), and `state.box.machine` is the `-m` word.
- The instance directory is `~/.lima/<name>` for a Mac's own box, and `~/.local/state/yolobox/instances/<name>` for a libvirt or a remote box.
- The box's host and every attached device bind the same guest sockets, and the last bind serves. Only `yo up`, `bootstrap` and `disk-grow` cancel a forward before they declare it, so the device that ran one last serves.

### State

`lifecycle.observe()` names the box's state, and `lifecycle.converge()` observes, takes one step and observes again until the box is `UP`.

| State | Meaning | `up` | `down` |
|---|---|---|---|
| `ABSENT` | no instance | creates it | refuses |
| `OFF` | defined, stopped | applies the size, starts | nothing to do |
| `BOOTING` | running, no sshd lets the operator in | waits if it started or unlocked the box, else fails | polite stop |
| `SEALED` | the initrd refuses `root` or cannot be probed | waits if it started the box, else fails | refuses |
| `BUSY` | the initrd lets `root` in and asks nothing | runs the unlock helper | refuses, the disk may be encrypting |
| `LOCKED` | the initrd asks for the passphrase | sends it | powers off |
| `UP` | the operator's login works | done | polite stop |
| `STUCK` | paused, broken, or a stranger on the port | stops with the way out | refuses |

`up` runs the helper in `BUSY` too, because after a wrong key nothing asks any more. The helper resets the failed unit, or waits for a running encryption. `limactl start` blocks until the disk is unlocked, so `converge` runs beside it and reaps it.

### What the box holds

- The egress table, a constant nft table in the guest, rejects the host and private networks, except DNS to the gateway and DHCP. `dhcpcd` requires it, so a box whose table fails to load has no address. A Linux host adds a second table that the guest cannot undo.
- `/dev/vda2` is LUKS2. The passphrase derives from a signature of the 1Password key `yolobox-disk`, and `yo` sends it to the initrd's sshd, or to `cryptsetup resize` in `disk-grow`. On the seed image, the first boot of a yolobox generation encrypts the plain root in place. Until `yo` has seen the root encrypted, which it records in `<instance>/encrypted`, it signs twice and compares.
- Git is the bridge. There are no host mounts, and a push into a checked-out branch updates its worktree. The VM holds no checkout of this repo: `yo bootstrap` pins a ref to `github:OWNER/REPO/<rev>?narHash=<hash>`, which the box stamps and `yolobox-guest rebuild` builds again.
- Secrets arrive over reverse unix sockets. `yo`'s operator ssh master forwards 1Password's agent and the AWS broker into `/run/yolobox-op/`, and `systemd-socket-proxyd` serves them to the agent in `/run/yolobox/`. No target wants the proxy sockets: a path unit starts each one once its forward exists, because a socket that accepts earlier breaks boot-time clients for good.
- `yo` writes two ssh config files per box. `user.ssh.config`, which `~/.ssh/config` includes, carries a `Match exec` hook that runs `yo _ensure-forwards`, so a herdr pane, an editor or a bare `ssh` restores the forwards. `yo.ssh.config` has no hook, and `yo`'s own sessions read it.
- The AWS broker holds a `flock` on `aws-broker/broker.lock` for its life and writes its pid, watched pid and allow-list into it. A held lock without a readable pid means it is still starting.

## Where things live

| Path | Holds |
|---|---|
| `yo` | the launcher |
| `yolobox_cli/` | the host CLI, Python 3.9, standard library only. Each module's docstring says what it owns |
| `aws-broker` | the host's AWS credential broker |
| `facts.json` | literals shared across languages |
| `flake.nix` | wires modules, reads `YOLOBOX_*` |
| `nix/base.nix` | accounts, filesystems, boot, sshd, git, proxies, stamps |
| `nix/lib/args.nix` | shared module argument, the `yolobox.scripts` option, `facts.sh` |
| `nix/luks.nix`, `nix/luks/` | initrd sshd, unlock and encryption |
| `nix/egress.nix`, `nix/egress/` | the guest's egress table |
| `nix/hardening.nix` | modules, wrappers, sysctls, `/proc` |
| `nix/harnesses.nix`, `nix/harnesses/` | claude and pi |
| `nix/herd-server.nix` | herdr server and agent lease |
| `nix/guest.nix`, `nix/guest/` | `yolobox-guest` and the lease script |
| `nix/pkgs/` | herdr and `yo` packages |
| `nix/display.nix`, `nix/display/` | Xvfb, Chromium, screen recorder |
| `nix/podman.nix`, `nix/swap.nix`, `nix/lsp.nix` | podman, swapfile, editor language servers |
| `homebrew/yolobox.rb` | the brew formula |
| `lima/yolobox.yaml` | the Lima instance |
| `libvirt/domain.xml` | the domain template |
| `linux/` | Linux host setup, egress table, hook, SELinux module |
| `.github/` | CI and release (`verify.yml` holds the checks) |
| `tests/run.py` | runs the suite |
| `tests/world.py`, `tests/fake_tool.py` | the fake host of contract tests |
| `tests/shell_harness.py` | bash with fakes, the real-home guard |
| `tests/box-settings.nix`, `tests/expected-config.json` | evaluated box settings CI checks |
| `tests/box-hardening-check.sh`, `tests/box-hardening-e2e.sh` | hardening check in a box, and its driver |
| `tests/box-libvirt-check.sh` | Linux host acceptance check |

## Running the checks

```sh
python3 tests/run.py
uvx ruff@0.17.6 check . && uvx ruff@0.17.6 format --check .
shellcheck <the list in verify.yml's "Shellcheck every tracked shell script" step>
YOLOBOX_USERNAME=$(id -un) YOLOBOX_FLAKE_REF=github:aka-rider/yolobox/ci nix eval --impure --eval-system x86_64-linux --raw .#nixosConfigurations.yolobox.config.system.build.toplevel.drvPath   # and aarch64-linux
```

- `tests/run.py` runs each test class in its own process. `YOLOBOX_TEST_WORKERS` sets how many run at once (default: the CPU count). With `YOLOBOX_FORBID_SKIP=1`, as in CI, a skip fails. Leave it unset on a Mac, whose BSD `find` is not the GNU tool some tests need.
- CI runs `python tests/run.py` on Python 3.9 and the newest 3.x. 3.9 is the floor because it is the Mac's Xcode Python.
- A contract test builds a `World` (`tests/world.py`), which puts fake host tools on `PATH`, keeps the box's facts in a file and serves a fake 1Password agent. It calls `cli.entry(argv)` and checks the exit code, the output and what the fakes saw. It patches only the standard library: `sys.platform`, the clock, the banner socket and a few host facts. Both platforms therefore run on any host.
- `ruff.toml` pins `required-version`, so ruff refuses any other. Without uv, use a throwaway venv with `pip install ruff==0.17.6`. To bump it, change `ruff.toml`, `verify.yml` and this file together. The pinned shellcheck is `shellcheck-py==0.11.0.1`.
- CI also checks the box's evaluated settings: `nix eval --json .#nixosConfigurations.yolobox --apply "$(cat tests/box-settings.nix)"` against `tests/expected-config.json`, with the variables, `--impure` and the `jq` step of `verify.yml`. There is no `nix flake check`.

Hosts may lack nix, so run nix and Linux tests in a box.

- Copy the tree as the operator, or git reports `dubious ownership`: `git -C <checkout> archive HEAD | yo ssh 'mkdir -p /tmp/yb && tar -x -C /tmp/yb'`. On a Mac set `COPYFILE_DISABLE=1` for a tar you make by hand, or `._*` files appear.
- The operator has no `python3` on `PATH`: `nix shell nixpkgs#python3 nixpkgs#gawk nixpkgs#socat -c python3 tests/run.py`.
- `flake.nix` needs `YOLOBOX_USERNAME`, `YOLOBOX_FLAKE_REF` and `--impure`. `YOLOBOX_HOSTNAME` is optional. Set `YOLOBOX_SKIP_LOCAL_NIX=1`, or the box's own `local.nix` joins the evaluation.
- Evaluate the other guest system with `--eval-system`, never `--system`, which the daemon may ignore without a word.
- `nix eval` ignores untracked files, so `git add` first.

## Done

- The suite, ruff and shellcheck pass. A new shell script is on `verify.yml`'s list and, if the box builds it, in its build step.
- A nix change evaluates for both guest systems. A change under `nix/`, `linux/` or `libvirt/` passed the acceptance scripts on a throwaway box.
- The three docs say what is now true, and every problem found is fixed. `TODO.md` gains only items that wait on upstream.

## Acceptance scripts

Never use the operator's working box. Push the branch first, since a bootstrap builds only a published ref, and name it without a `/`.

```sh
yo -m e2e1 up --memory 4 --cpus 2 --disk 40
yo -m e2e1 bootstrap --version github:OWNER/REPO/<branch>
tests/box-hardening-e2e.sh e2e1
tests/box-libvirt-check.sh e2e1        # Linux host only
yo -m e2e1 destroy --yes
```

The throwaway box's memory counts against the host's, and a Linux host refuses a start that does not fit. The operator approves each 1Password prompt, so say which command needs it and wait.

## Only a live box can prove

A release is a GitHub release with tag `vX.Y.Z` published from the tip of `main`. The workflow writes `.version`, moves the tag, and installs and tests the brew formula on a Mac. Until each item below passes on real machines, it is unproven.

Build and boot:

- The box's build (CI only evaluates it) for both guest systems, and both acceptance scripts, on a Mac and on a Linux host.
- A box built by the previous release moves over with `yo up && yo bootstrap`, without `destroy`.
- The initrd's bash supports `wait -n -p`, and its root shell answers `yo`'s ask probe. A first boot encrypts and unlocks.
- The number of 1Password prompts at a first encryption. Afterwards an unlock prompts once, and a box stopped before its bootstrap prompts never. Derive twice after a 1Password upgrade: 1Password does not document that it signs deterministically.
- A wrong passphrase: the initrd logs `Passphrase incorrect?`, `journalctl --show-cursor` prints a cursor (helper exit 1 versus 6 depends on both), and the next `yo up` recovers. Record what it takes.
- Four `down` and `up` cycles in a row succeed, and `status` then shows the forwards up.
- After boot Xvfb is `Type=notify` on `:0` with openbox. `yolobox-screen-record start` then `stop` leaves a playable mp4.
- `yolobox-harness-install` fails while the network is down, then succeeds on a retry without delaying a login.
- A switch that changes the egress rules reloads them and does not restart dhcpcd.
- After editing `local.nix`, `yolobox-guest rebuild switch` builds the stamped `?narHash=` ref, and nix refuses a ref with one hash character changed.

SSH and forwards:

- `echo $SSH_CONNECTION` in `yo ssh` on a Mac box starts with `192.168.5.2`. Otherwise `AllowUsers` locks out every Mac box.
- The initrd's banner carries `yolobox-initrd` (`ssh-keyscan -p <port> 127.0.0.1`), and on a Mac `lsof` names the hostagent alone as the port's listener, in the initrd and in stage 2.
- A second `ssh -O forward -R` exits 0 and binds nothing, and `-O cancel` of an unknown forward says `port not forwarded`. A fresh bind wins over a dead master's socket and over another device's.
- Kill the operator's master. The proxy sockets stay `active`, `yo status` names `yo up`, and the next ssh to `lima-yolobox` restores `ssh-add -l` and `aws-creds` as the agent, asking 1Password at most once. `ssh -F yo.ssh.config` restores nothing.
- After a reboot, the first ssh prints one `yo: forwards not set up:` line with no banner.
- After `yo up`, `herdr-agent-lease` runs and `~/.config/herdr/herdr.sock.agent` points at `/run/yolobox/op-agent.sock`, before and after a host herdr attaches and quits.
- In a herdr pane `command -v claude` is `~/.local/bin/claude`, and after `claude update` the launcher's path unit has not hit its trigger limit.

Commands:

- Mac: `limactl create --set .ssh.localPort=N` makes a named box whose hostagent listens on N, `limactl start --timeout 4h` is accepted, and `limactl edit --tty=false --memory --cpus` resizes a stopped one.
- Linux: `yo up` with size flags on a new box and on a stopped one, `disk-grow`, and a refusal naming `MemAvailable`, against real virsh. The resized box keeps its uuid, port and data.
- Both: `yo up --memory M --disk G` on a stopped, bootstrapped box boots twice and ends with both.
- A `yo cp` round trip of `café.txt` and `日本語/ファイル.txt` keeps every name byte for byte, on a Mac and on a Linux host, against the guest's real `tar`.
- On Linux: whether signing with `yolobox-operator` from an agent session prompts 1Password or rides the master's approval.
- brew: the hook line in `user.ssh.config` names `$(brew --prefix)/bin/yo`, and still works after `brew upgrade yolobox`. Without `yo` on `PATH` it names the formula's `opt` path.
- `check_sudo_refuses_agent`'s control: `newuidmap` with no arguments exits 1 as the agent.

## Facts the code does not tell you

- Lima 2 logs `host key mismatch` while the initrd answers, because its pin is stage 2's and the initrd's key is new on every boot. The warning is Lima's and cannot be avoided.
- Lima's gateway (gvisor-tap-vsock, in the hostagent) lets a guest have 128 unfinished outbound TCP connections. An unanswered one holds its slot until the host's dial times out after 30 s, and above the limit the gateway drops a new SYN without a word. So about 4.3 unanswered attempts per second, a port scan for example, keep the table full, and every other new TCP connection of the box then hangs. Lima has no setting for either number.
- For each guest `ping`, Lima's gateway reads one ICMP message from the host and gives up when it is not that ping's reply. An ICMP error that another flow caused can take its place. So a `ping` that fails in a box while a scan runs does not prove that the box is offline. Probe with TCP to an address.
- herdr gives panes `SSH_AUTH_SOCK=<its API socket>.agent`, a symlink that follows an agent registered over the API only while that connection lives. That is why the box runs `herdr-agent-lease`.
- passt keeps the guest's UDP source port on the host, so a box's tailscale module sets `port = 0`, and a box's fixed UDP ports must stay clear of the host's programs.
- Never relabel the libvirt hook to get around an SELinux denial. Nothing removes the policy module but `semodule -r yolobox-virt-hook`.
- A local SELinux module that lets passt read a mislabelled `resolv.conf` is the wrong fix: chronyd is denied the same read. Use `restorecon`.
- qemu's default `discard=ignore` keeps discarded blocks in the image, so the in-place encryption zeroes the old plaintext tail where the disk can.
- When a switch behaves strangely, check `df /boot` and compare `readlink /run/current-system` with `readlink /nix/var/nix/profiles/system`. If they differ, do not collect garbage.
- `sudo -u agent CMD` keeps the caller's directory, and the operator's home is 0700, so add `env -C /`.
- On a Mac `/tmp` is a symlink into `/private`, and `yo cp` refuses an upload spelled through it. `$TMPDIR` is too long for a ControlPath, and `/bin/bash` is 3.2.
- Xcode's Python keys `.pyc` files by a 1 s mtime. While flipping a test, set `PYTHONDONTWRITEBYTECODE=1`, or an edit made within the same second runs the old code.
- nix's `builtins.match` is POSIX ERE over the whole string, and nix sorts bytewise.
- `ssh -O exit lima-<box>` first reopens the master through the hook. Add `-F <instance>/yo.ssh.config` to end it.
- An editor that retries against a paused box holds the box lock in the hook, so `down` and `destroy` refuse. Run them again.
- On libvirt the hook's reopen asks 1Password to sign. The hook never starts the AWS broker.
- The memory check judges only the start. A throwaway box can grow beside the working one until the host runs out.
