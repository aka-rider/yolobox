# Working on yolobox

This file is for whoever changes the repo: where things live, how to check a change, when a change is done, and the facts the code cannot tell you. `CONSTITUTION.md` holds the rules. Read it next. `README.md` is the operator's guide.

## The model in one screen

- **Two halves of one tool.** `yo` runs on the host and does everything the host does to the VM. `yolobox-guest` runs in the box and holds the guest-side logic `yo` calls over ssh. A new guest subcommand exists on a box only after the box is rebuilt.
- **Two accounts.** The operator has the host account's name, uid 501 and `wheel`. The agent is the constant account `agent`, uid 1000, with no `sudo`. Every coding session runs as the agent.
- **Two hosts, one guest.** `yo` picks a driver once, from the host OS: Lima (vz) on macOS, libvirt (`qemu:///system`, passt, sVirt) on Linux. The guest copies Lima's address plan on both (gateway 192.168.5.2, guest 192.168.5.15, NIC `enp0s1`) and is never told which OS runs it. A Mac runs its own CPU's guest. A Linux host runs x86_64 only.
- **Egress.** One constant nft table in the guest rejects traffic to the host and to private networks, except DNS to the gateway and DHCP. `dhcpcd` requires the table's unit, so a box whose table fails to load at boot has no address and is unreachable. Recreate it. A switch reloads the table in place and never restarts it.

  `yolobox-network-ready` fails unless two things hold. First, the NIC holds an IPv4 address now (`ip -4 -o addr show`). A lease alone does not count, because dhcpcd's lease file outlives a boot and can be last boot's. Second, `dhcpcd --dumplease` shows that the lease brought a `domain_name_servers` line with a value. The unit prints the lease on stderr. `yo status` warns while that unit is not active. A Linux host adds its own table, keyed on the uid `yolobox-vm`, that the guest cannot undo.
- **Git is the bridge.** No host mounts. Checkouts in the VM accept pushes with `receive.denyCurrentBranch = updateInstead`.
- **Encrypted root.** `/dev/vda2` is LUKS2. `yo up` derives the passphrase from the 1Password key `yolobox-disk` and feeds it to an sshd only when that sshd's banner carries the initrd's word `yolobox-initrd`. `yo up` reads the banner under the box lock, after it proves that the listener is the VM's. `unlock.initrd_endpoint()` does both, and it is the one gate of every `root` login. `yo` asks any other sshd, the seed image's unmarked one included, for the operator's login alone, so a plaintext box never prompts.

  A box that exists and is off may be encrypted. So before `yo up` starts such a box, it lists 1Password's agent keys. A listing needs no signature, so it raises no prompt. `yo up` refuses, while the box is still off, unless `yolobox-disk` is in the list. On the seed image, the first boot of a yolobox generation encrypts the plain root in place.
- **Published flake ref.** `yo bootstrap` resolves a release, a branch or a `github:OWNER/REPO/REF` to `github:aka-rider/yolobox/<rev>?narHash=<hash>`, and builds that ref. The box stamps that ref into `/etc/yolobox/flake-ref`, and `yolobox-guest rebuild` builds it again and refuses a stamp that does not start with `github:`. The ref names the full rev, so every new rev is a new system generation, a docs-only commit included. The VM holds no checkout of this repo.
- **Secrets over reverse unix sockets.** Once the box is bootstrapped, `yo`'s own operator ssh master forwards 1Password's agent and the AWS broker into `/run/yolobox-op/` (operator-owned). `systemd-socket-proxyd` proxies each to an agent-owned socket in `/run/yolobox/`. Nothing sensitive is copied in.

  No target wants the proxy sockets. A socket that accepts before its forward exists would let a connection from a boot-time agent process fail in the proxy, and that breaks the client for good. Instead, each socket has a path unit (`yolobox-op-agent.path`, `yolobox-aws-broker.path`). `paths.target` wants it, and it has `PathExists` on the forwarded socket. The path unit starts its socket the moment the forward appears, and again whenever the socket stops while the forward exists. `yo` only declares the forwards and never starts a unit. The socket thus stays up while a forward goes and comes back. The proxy connects per client, so a client fails while the forward is gone and works once it is back.

  `sshx.operator_master` is the one place that opens the master and declares the forwards. Everything that uses the master goes through it: every operator session over the master (`sshx.ssh_run` with `mux=True`), the services of `yo up`, `yo bootstrap`, `yo aws-check` and the session commands, `yo port` and `yo _ensure-forwards`. So no master of yo's lacks the forwards. `sshx.operator_master` reads the version stamp in the login that opens the master (or rides the one that answers) and returns that verdict, so its callers do not read the stamp a second time. Then it declares both forwards through the master every time, whoever opened it. A master cannot be asked what it carries, and a master that already carries a forward answers success without telling the guest. So no marker or lock is needed. When the master refuses one forward, `yo` still asks for the other, and the one error names each refused forward. A box with no version stamp gets the master alone, because the directory the forwards bind in comes from the build. `yo` declares both forwards on every bootstrapped box, the AWS one too when the guest has no AWS.

  After the master, `vm_services` declares the AWS broker before it probes anything, so a down forward never keeps another service from coming up. It then probes the 1Password forward, and the AWS forward only when the guest has AWS. It raises one error that names every forward that is down, with its probe's words and what brings it back (`forwards.down_proxy_remedy`, below). A 1Password that lists no key is no failure: `vm_services` and `yo status` say `1Password lists no key — unlock 1Password`. A proxy socket that stays inactive has no forward, and `yo status` says so.

  One place, `forwards.down_proxy_remedy`, decides what brings a down forward back, for `yo status` and `vm_services` alike. It reads the path unit's `LoadState`, which `yo` asks the box for:
  - `loaded` names `yo up`.
  - `not-found` means an older `yo` built the box, without the path units. No `yo up` starts those, so the remedy names the recreate instead.
  - Any other answer means `yo` cannot tell, and the remedy shows systemctl's exit code and words as they came.
- **The ssh config declares the forwards for every ssh to the box.** `sshconfig.write_ssh_config` writes two files into the instance directory from one set of blocks.

  `user.ssh.config` is the file that the Include line in `~/.ssh/config` reaches, and that herdr, editors and a bare `ssh` read. It starts with a `Match originalhost <vm_host>,<herdr alias> exec "<yo> _ensure-forwards <box>; exit 1"`. The `exit 1` keeps the Match from ever applying, and the hook runs for its side effect. So a herdr pane, an editor or a bare `ssh` finds the 1Password forward again after the operator's master died while the box kept running (host sleep, a network drop, `ssh -O exit`, ServerAlive giving up). The hook does not bring back a rebooted box. An encrypted box always stops in its initrd after a reboot or a `limactl start`, until `yo up` unlocks it, and `yo up` declares the forwards itself through `sshx.operator_master`. `originalhost` is the name as typed, which a user's own `Host *` with a `Hostname` above the Include cannot rewrite. The Match has no `final`. A `Match final` anywhere in the config makes ssh read the whole config a second time for every host, under the `Hostname` the first pass set. A user's `Host gh` with `Hostname example.com` would then pick up a later `Host example.com` block. Without `final`, an ssh with `CanonicalizeHostname yes` reads its config twice and runs the hook in both passes. The second pass finds the master and the forwards in place.

  `yo.ssh.config` holds the same blocks without the hook. Every ssh `yo` runs reads it (`-F`), `yo ssh` and `yo enter` included, after `main()` has just declared everything. So no `yo` starts another `yo`. Neither file is Lima's `ssh.config`, which Lima rewrites at every start, so a `limactl start` outside `yo` keeps the hook.

  The hook names `sshconfig.hook_launcher()`, which picks the first of these:
  - the `yo` on `PATH`, when that path is absolute and its real path is the running `yo`'s launcher. A relative `PATH` entry would be looked up from wherever the ssh runs. Brew's `bin/yo` and a nix profile's `bin/yo` are links that follow an upgrade.
  - `config.YO_LAUNCHER`, which the brew formula rewrites to its `opt` path and the nix package to its wrapper.
  - the launcher beside the package.

  Brew's `opt` path outlives an upgrade. Nix's wrapper does not, because it is a store path, and a garbage collection deletes it once no profile or root holds that build. So on nix the hook names a lasting path only while a profile's `bin/yo` that leads to this `yo` is on `PATH`. A `yo` run as `nix run`, or from a store path written by hand, gets the bare store path. When the hook's `yo` is gone, the shell prints an error and the Match fails. The ssh itself then goes on without the forwards, until the next `yo` command that writes the files names a live path.

  The hook runs `yo` by a plain path (letters, digits and `@%+=:,./_-`), and `yo` refuses any other launcher path or box name with an error. OpenSSH before 9.9 reads no backslash escapes in `Match exec`, and later versions do, so no escaping is right for both.

  `yo up`, `yo bootstrap`, `yo disk-grow`, the session commands and every check of the Include line (`ensure_ssh_config_include`) write the files when they differ. So the next of them writes anew a hook that names a `yo` an upgrade removed. Every other command that drives a box writes the files when either is missing and the box exists, up or not, because `yo destroy` reads them too (`sshconfig.ensure_ssh_config_files`). A broken instance, whose facts `yo` cannot read, gets none. Those commands are `status`, `gc`, `aws-check`, `down` and `destroy` in `main()` (the parser's `ssh_first` flag), and `yo port` in the libvirt driver's `forward_port`. A Mac's `yo port` thus refuses with 64 before it asks `limactl` anything. A box made by a `yo` from before these files thus has them before its first ssh. The call spawns nothing while both files exist or the machine has no instance directory. It asks the driver whether the box exists only when a directory exists without the files.

  Every `ssh -O` (`sshx.control_argv`: check, forward, exit) reads no config file (`-F /dev/null`) and names the master's socket alone. So ssh's own answer says whether a master runs, whatever files the instance has. `yo destroy` removes a broken instance that has no files, and `yo` finds a live master without them.

  `yo _ensure-forwards` is hidden from the help. It is `ssh_first`, so a `yo.ssh.config` deleted by hand is written again before its first ssh. It skips `main()`'s check of the driver's tool (the parser's `needs_tool`). It runs before every ssh to the box, from a client whose `PATH` may lack `limactl`, and libvirt's host check runs `virsh` and `systemctl`, while the hook needs ssh alone.

  It takes the box lock without waiting. When another `yo` holds the lock, it returns 0 at once and says nothing, because that `yo` (up, bootstrap, destroy) acts on the box itself. Panes that reconnect together thus open one master, and none opens a master while the box is destroyed. Otherwise it opens the master when none answers, with a 5 s `ConnectTimeout`, and declares the forwards on it. All of this happens within 30 s (`forwards.ENSURE_FORWARDS_SECONDS`, long enough to approve a 1Password prompt), because a master whose box is paused answers nothing for two minutes. Every ssh call gets the time left. `proc.run` kills a guest session at its timeout even while the master holds its pipes.

  A failure is one stderr line, `yo: forwards not set up: <reason>`, with exit 1. The reason is one of these:
  - the forward that was refused.
  - `<box> did not answer within 30 s`.
  - a login ssh could not make. The line gives yo's own words and, in `(ssh said: ...)`, only the last line ssh printed, never its whole banner.
  - `<box> is in its initrd, waiting for the passphrase; unlock it with: yo -m <box> up` (`yo up` for the default box), when the port's banner carries the initrd's word. `unlock.endpoint_kind` reads the banner, as `yo status` reads it, on the port that `ssh -G -F yo.ssh.config` names (`sshconfig.written_port`). So this failure needs no driver tool either.

  On libvirt the operator's login is a 1Password signature, so the hook can raise one approval of `yolobox-operator` when it opens the master again. The hook does not start the AWS broker, which pushes the guest's profiles over the agent's login. The AWS forward then leads to no broker until the next session command or `yo up`.

  `yo code` and `yo zed` run an editor that reads `user.ssh.config`. So its hook declares once more what `main()` just declared: one more login over the master and two `ssh -O forward`. The hook runs for every ssh that reads `user.ssh.config` for one of the box's names, `ssh -G` and `ssh -O` included. Each `ssh -G` an editor runs to resolve the host thus costs the same. A typed `ssh -O exit lima-yolobox` first reopens the master it then ends. `-F` on `yo.ssh.config` ends the master without the hook, and the README says so. No marker file skips the login, because the stamp read in that login is what says whether the box takes the forwards at all.

  The check of the Include line (`sshconfig.ssh_config_reach`) runs no hook. It runs `ssh -v -G` through `~/.ssh/config` with `SHELL` set to `false`. ssh runs a Match exec in that shell, which runs nothing and fails the Match as the hook's `exit 1` does. The check reads reach from ssh's own words. The `debug1: Executing command: '<hook>'` line proves that ssh reads `user.ssh.config` for the box's name. The `-G` output proves that the pin applies. A file with the box's blocks and no hook does not count, such as the instance's `ssh.config` on Linux, which the older Include line reaches. ssh's `debug1: Reading configuration data <instance dir>/ssh.config` line says the older line (`sshconfig.LEGACY_INCLUDE_LINE`, ending in `*/ssh.config`) is still there. On a Mac that line pulls Lima's own block in below yo's. Then `yo code`, `yo zed` and `yo bootstrap` name the older line to delete and the new line to add. They ask nothing and edit nothing, because replacing the line is the operator's change.

## Where things live

| Path | Responsibility |
|---|---|
| `yo` | the launcher: imports `yolobox_cli` and calls `cli.entry` |
| `yolobox_cli/` | the host CLI, Python 3.9 and the stdlib only. Each module's docstring says what it owns |
| `yolobox_cli/lima.py` | the Mac driver, shipped only to macOS |
| `yolobox_cli/libvirt.py`, `libvirt_host.py` | the Linux driver and its host preflight, shipped only to Linux |
| `yolobox_cli/common.py` | what `aws-broker` shares with `yo`. It imports nothing else from the package |
| `aws-broker` | the host's AWS credential broker, started and stopped by `yo` |
| `facts.json` | every literal more than one language reads |
| `flake.nix` | wires the modules and reads the three `YOLOBOX_*` variables |
| `nix/lib/args.nix` | the `yolobox` module argument every module shares, and the facts rendered into `/etc/yolobox/facts.sh` |
| `nix/base.nix` | accounts, filesystems, boot, sshd, git, the socket proxies, the stamps |
| `nix/luks.nix`, `nix/luks/` | the initrd: unlock, in-place encryption, lima's key from cidata |
| `nix/egress.nix`, `nix/egress/yolobox-egress.nft` | the guest's egress table and its unit |
| `nix/hardening.nix` | blocked modules, the wrapper allowlist and agent groups with their one assertion, sysctls, `/proc` |
| `nix/harnesses.nix`, `nix/harnesses/` | the claude launcher, its keeper, and the claude and pi installs |
| `nix/herd-server.nix`, `nix/guest/herdr-agent-lease.sh`, `nix/pkgs/herdr-bin.nix` | the VM's herdr server, the holder of its SSH agent registration, and the pinned herdr release |
| `nix/display.nix`, `nix/display/` | Xvfb, openbox, Chromium and the screen recorder |
| `nix/podman.nix`, `nix/swap.nix`, `nix/lsp.nix` | rootless podman, the swapfile option, editor language servers through devbox |
| `nix/guest.nix`, `nix/guest/yolobox-guest.sh` | the guest helper. Its header lists the subcommands |
| `nix/pkgs/yolobox.nix`, `homebrew/yolobox.rb` | `yo` packaged for nix and for brew |
| `lima/yolobox.yaml` | the Lima instance config, read once at creation |
| `libvirt/domain.xml` | the libvirt domain template. `yo` redefines a stopped domain from it on every start |
| `linux/` | the Linux host's one-time setup script, its nft table, its unit (which also applies the passt directory's tmpfiles rule each boot), the passt ACL hook and the SELinux module that lets `virtqemud` run it |
| `.github/workflows/` | `ci.yml` and `release.yml` both call `verify.yml` |
| `tests/` | the unit suite and the acceptance scripts |

`facts.json` reaches the shell scripts as `/etc/yolobox/facts.sh`, one `YOLOBOX_<KEY>` line per fact: a string or integer as itself, a list of strings as its words, a map of strings as `key:value` words in sorted key order. The evaluation refuses any other shape. A nix-built script also gets some facts through environment variables the build sets (`YOLOBOX_UNLOCK_*` for the initrd scripts, `YOLOBOX_XVFB_*` for the display), not only through `facts.sh`.

## Running the checks

```sh
python3 -m unittest discover -s tests        # CI runs 3.9 and the newest 3.x
uvx ruff@0.17.6 check . && uvx ruff@0.17.6 format --check .
shellcheck <the list in verify.yml's "Shellcheck every tracked shell script" step>
YOLOBOX_USERNAME=$(id -un) YOLOBOX_FLAKE_REF=github:aka-rider/yolobox/ci nix eval --impure --eval-system x86_64-linux --raw .#nixosConfigurations.yolobox.config.system.build.toplevel.drvPath   # and aarch64-linux
```

- There is no `nix flake check`. The flake has no `checks` output, so it would only evaluate the box's toplevel for one guest system and `yo`'s package as a derivation, both less than CI's eval job does: it evaluates the toplevel for both guest systems, checks its settings on each, and builds `yo` and the shellchecked scripts.

- `ruff.toml` pins `required-version`, `verify.yml` installs the same version, and ruff refuses to run on any other. The guest's nixpkgs ruff is older and formats differently. Without uv, use a throwaway venv: `python3 -m venv /tmp/ruff && /tmp/ruff/bin/pip install ruff==0.17.6`. To bump it, change `ruff.toml`, `verify.yml` and this file together.
- The pinned shellcheck is shellcheck-py 0.11.0.1, as in `verify.yml`, and it installs on any host with pip: `python3 -m venv /tmp/sc && /tmp/sc/bin/pip install shellcheck-py==0.11.0.1`, then run `/tmp/sc/bin/shellcheck`.
- Python 3.9 is the floor because the Mac's Xcode Python is 3.9.
- CI runs the suite with `YOLOBOX_FORBID_SKIP=1`, where a test that skips although its tool is on `PATH` fails. Leave it unset on a Mac: its BSD `find` and `stat` are on `PATH` but are not the GNU tools those tests need.
- Neither host is expected to have nix, so run nix inside a box. The copy must be operator-owned: `yo cp` lands files as the agent (uid 1000) and `yo ssh` is the operator (uid 501), so git reports `dubious ownership` and nix's libgit2 refuses the tree. Pipe an archive instead: `git -C <checkout> archive HEAD | yo ssh 'mkdir -p /tmp/yb && tar -x -C /tmp/yb'`. On a Mac set `COPYFILE_DISABLE=1` for any tar you make by hand, or macOS adds `._*` entries that ruff reports as E902.
- The guest operator has no `python3` on `PATH`. Use `nix shell nixpkgs#python3 -c ...`.
- nix needs `YOLOBOX_USERNAME`, `YOLOBOX_FLAKE_REF` (a full `github:OWNER/REPO/REF`) and `--impure` on every command. `flake.nix` throws without them. `YOLOBOX_HOSTNAME` is optional, unset means `yolobox`, and a set value must be one lowercase DNS label. Inside a box, `yolobox-guest rebuild switch` sets all three from the stamps and the hostname.
- The guest's CPU is the evaluating nix's own: evaluate the other guest system with `--eval-system`, as `nix eval --impure --eval-system x86_64-linux ...` on an Apple silicon box and `--eval-system aarch64-linux` on an x86_64 one. Never `--system`: it is a restricted setting the nix daemon may ignore for an untrusted user, and nix then evaluates the native system without a word. `nix derivation show <the .drv>` prints the `"system"` that was evaluated, which is the proof.
- `nix/base.nix` imports `/etc/yolobox/local.nix` when it exists, so an evaluation inside a box evaluates that file too. To check CI's box there, add `YOLOBOX_SKIP_LOCAL_NIX=1` (the fact `nix_env_skip_local_nix`) to the command, which leaves the import out.

## The test map

| Module | Covers | Skips without |
|---|---|---|
| `test_yo.py` | `yo`'s functions, argv builders, ssh config, `yo cp`, the broker client, the Lima driver | git, ssh, `os.pidfd_open` or `kqueue`. The download tests that run the real guest side skip without GNU tar and find |
| `test_yo_commands.py` | `main()` preflight, bootstrap, gc, flake-ref handling, status, up and unlock, down, disk-grow | |
| `test_yo_paths.py` | the project walk, the picker, version drift | |
| `test_yo_instance.py` | `-m/--machine` and several machines on Lima | ssh (one test) |
| `test_yo_libvirt.py` | the libvirt driver against `FakeHost`, a fake virsh | gawk, or nix to fetch it |
| `test_yo_luks.py` | the passphrase derivation, the ssh-agent protocol, the initrd verdicts | |
| `test_yo_guest_text.py` | guest output reaching the terminal escaped and capped | |
| `test_yo_cli_nobox.py` | no argparse `type=` callable reads the box | |
| `test_yo_aws.py` | `yo`'s side of the broker: the allow-list, the lock, the guest config | |
| `test_aws_broker.py` | the broker's handler over a real socket | `pidfd_open` or `kqueue` |
| `test_guest_script.py` | `yolobox-guest` subcommands under bash | GNU find, flock |
| `test_luks_scripts.py` | the three initrd scripts under bash | gawk. The unlock helper's tests need bash 5.1 |
| `test_screen_record.py` | the recorder under bash with a fake ffmpeg | Linux `/proc`, `pidfd_open`, flock |
| `test_xvfb.py` | the Xvfb wrapper under bash with a fake Xvfb and `systemd-notify` | |
| `test_herdr_agent_lease.py` | the herdr agent lease holder under bash and socat against a fake herdr API socket | socat |
| `test_harness_scripts.py` | the claude version predicate, launcher keeper and installer, and the network-ready flag script, under bash | GNU find and sort |
| `test_box_checks.py` | `box-hardening-check.sh`: one green run per check family, then the refusals | GNU find, GNU stat |
| `test_host_setup.py` | `linux/host-setup.sh` rerun | GNU stat and install |
| `test_libvirt_hook.py` | the passt ACL hook | |
| `test_consistency.py` | static files that cannot read `facts.json` agree with it, plus repo-wide rules: the shellcheck list, the pinned ruff, the fail-closed units, the banner marks spelled only through their facts, no file written outside `proc.atomic_file` (counted per function), no `.search`/`.match` but the allow-listed value extractions, no `mktemp` nested or after `local`, no pipe into `grep -q`, every `sort` under `LC_ALL=C` (inline, or after a top-level `export`), every refusal in `box-hardening-check.sh` after a `positive_control` of the same probe, no skip for a tool but through the harness, no ssh command line outside `sshx` (and the two named exceptions), the unpinned root login built only from a proved initrd, and the harness's own guards: no test reaching the real home, from a thread too, and no test that prints | git and a checkout, for the tests that list tracked files |

`tests/shell_harness.py` is imported by every test module (`test_yo.py` imports it too). At import it points `$HOME` at a scratch directory under `/tmp`, unsets `AWS_CONFIG_FILE` (a box's environment names the agent's real AWS config), and installs an audit hook that fails a test with `RealHomeTouched` when the test's own Python, in any of its threads, opens, lists, creates or connects to a path under the operator's real home. The suite reads only the checkout and the running Python's own files there. A subprocess is outside the hook. Bash under `ShellCase` gets the scratch `$HOME` in its environment. ssh takes `~` from the account database whatever `$HOME` says, so it meets a guard first on `PATH` that exits 97 unless it is given `-F`. Thus no ssh a test runs reads the real `~/.ssh`. A test may not print either. The harness takes each test's stdout and stderr, the descriptors its child processes inherit included, and fails a test that wrote anything, so a clean run shows only unittest's own output. A test that expects output captures it and checks it.

The harness is also the shared setUp of the bash modules. It runs the script with `errexit nounset pipefail`, as `writeShellApplication` runs it, with fakes first on `PATH` (`ShellCase.fake`). `facts_sh()` renders `facts.json` as the box does. `is_gnu(tool)` and `bash_version()` judge a tool, for skips. Every skip for a missing tool goes through `needs_tool` (a decorator) or `require_tool` (inside a test). With `YOLOBOX_FORBID_SKIP=1`, which CI's unit job sets, a skip whose tools are all on `PATH` fails instead. A skip for a Python feature (`os.pidfd_open`, `kqueue`) or for running as root is not a tool's and stays a plain skip.

`test_yo.py` holds `load_yo`, which loads the package as one namespace, `yo.NAME`, running as the host account `HOST_ACCOUNT` (`op`) whoever runs the suite: `yo` refuses an operator named `agent`, and the suite also runs inside a box as `agent`. Patch the module whose global the code reads, `mock.patch.object(yo.proc, "run")`. The namespace refuses writes and refuses a name two modules define differently. A test calls a step that takes a `HeldBox` under `yo.box_lock(wait=True)` (or `locked()`). A test that needs another `yo` to hold the lock uses `box_lock_held_elsewhere()`, and `box_lock_is_held()` probes it through a descriptor of its own, as another process would.

## Acceptance scripts on a throwaway box

`tests/box-hardening-check.sh` runs inside a box as the operator and proves the hardening holds and nothing the agent needs broke. `tests/box-hardening-e2e.sh NAME` drives it from the host across a reboot. `tests/box-libvirt-check.sh NAME` runs on a Linux host from the checkout and checks sVirt, the domain's devices, the guest's resolver and the host table. It deletes the guest's egress table for a while. None runs under `unittest`.

Never use the operator's working box. Make one:

```sh
yo -m e2e<N> up --memory 4 --cpus 2 --disk 40
yo -m e2e<N> bootstrap --version github:OWNER/REPO/<branch>
tests/box-hardening-e2e.sh e2e<N>
tests/box-libvirt-check.sh e2e<N>        # Linux host only
yo -m e2e<N> destroy --yes
```

- 4 GiB is the memory floor. The first bootstrap runs on the seed image, which has no swap yet: at 2 GiB the guest's OOM killer ended nix 166 s in, and at 4 GiB the build took 184 s with a 1.78 GB peak. 40 GiB is the disk floor.
- `yo up` on a fresh box asks 1Password nothing (the seed image's root is plaintext), succeeds, says in one line the box is not bootstrapped yet and serves no forwards. `yo bootstrap` then builds it. "Bootstrapped" is the box's own declaration: `/etc/yolobox/version` (the fact `version_stamp`) exists.
- On a Mac `yo -m NAME up` creates a named instance itself, on the lowest free ssh port above 49151 that no other instance claims, picked and taken under the host's port lock.
- A bootstrap builds only from a published ref, so push the branch first, and name it without a `/`.
- The throwaway box's memory counts against the host's room, beside the operator's box. `yo` enforces it on a Linux host: it refuses a start unless the box's memory plus 4 GiB fits in `MemAvailable`. The guard judges only the moment of the start, so it cannot see a throwaway box's bootstrap and reboot growing beside a running large box. Stop the working box first if both do not fit.
- The operator approves the 1Password prompt at each unlock. Say which command needs it and wait.

## Definition of done

A change is done when:

- the unit suite is green on Python 3.9 and the newest 3.x, and ruff check and format pass at the pinned version.
- shellcheck passes on `verify.yml`'s list. A new script is on that list and, if the box builds it, in the "Build the shellchecked script packages" step.
- the box's toplevel evaluates in a box for both guest systems when nix changed, and CI's eval job passes.
- a change under `nix/`, `linux/` or `libvirt/` passed the acceptance scripts on a throwaway box.
- `README.md`, `AGENTS.md` and `CONSTITUTION.md` say what is now true.
- every problem found on the way is fixed, not parked. `TODO.md` gains only an item that waits on an upstream change, with its link.

### Before a release

The release is a GitHub release with tag `vX.Y.Z` published from the tip of `main`. The workflow writes `.version` and moves the tag. The next one is `v2.1.0`, and it recreates the box. A box an older `yo` built has no path units that start its proxy sockets, and this `yo` no longer runs `systemctl start` on them. So on a box that is not rebuilt the 1Password socket never starts, and `yo up` cannot start it. `yo status` and `yo up` name the recreate once they see the path unit missing. The ssh config hook that runs `yo _ensure-forwards` also moved from Lima's own `ssh.config` into `user.ssh.config` beside it (and its libvirt equivalent), so every operator's `~/.ssh/config` `Include` line changes. The release note tells operators three things. Replace that line. Recreate the box. Expect the 1Password forward back with the first ssh after the operator's master died while the box kept running, and after a reboot with `yo up`, which unlocks the box and declares the forwards. Run these live first. Until each one passes, it is unproven:

- The box's evaluation and build for the x86_64 and aarch64 guests, and shellcheck over `verify.yml`'s list.
- `box-hardening-e2e.sh` and `box-libvirt-check.sh` on throwaway boxes, on a Mac and on a Linux host.
- On a Mac: `brew install --build-from-source` the formula and `brew test yolobox`, then `yo bootstrap` of a fresh box, its reboot into the encrypted generation, and `yo down && yo up`. The hook line in `~/.lima/yolobox/user.ssh.config` names `$(brew --prefix)/bin/yo`, and after a `brew upgrade yolobox` a bare `ssh lima-yolobox true` runs the new `yo` without a shell error. With `yo` not on `PATH`, `yo up` writes the formula's `opt` path there instead.
- On a Mac box, `echo $SSH_CONNECTION` in a `yo ssh` session starts with `192.168.5.2`. If it does not, `AllowUsers` locks both accounts out of every Mac box.
- `limactl start --timeout 4h` is accepted by the shipped Lima.
- On Lima, `yo ssh` issues both reverse forwards over `yo`'s own control master (`yo-op.sock`, never Lima's `ssh.sock`): `ssh-add -l` and `aws-creds` work as the agent on a box created from the current `lima/yolobox.yaml`.
- After boot, Xvfb and openbox are up with Xvfb as `Type=notify` and started with `-displayfd`, and Xvfb picked `:0`.
- The initrd's bash supports `wait -n -p` (bash 5.1 or newer), and a first boot encrypts and unlocks.
- `yo cp :dir ~/x` on a Mac, whose `tar` is bsdtar: the download unpacks, and only regular files and directories land.
- A `yo cp` round trip of a tree with non-ASCII names (`café.txt`, `日本語/ファイル.txt`) up and down lands every name byte for byte, on a Mac and on a Linux host. bsdtar 3.5.3 under `LC_ALL=C` keeps a GNU-format member's raw bytes and NFD-normalises a PAX one in every locale, so also check that the guest's `tar --show-defaults` says `--format=gnu`.
- As the agent, `/run/wrappers/bin/newuidmap` with no arguments prints its usage and exits 1: `check_sudo_refuses_agent`'s positive control waits for that exit.
- One wrong passphrase: `crypttab` has `tries=1`, so the initrd may drop into emergency mode and the next `yo up` exits 5. Record what recovery takes.
- Four `yo -m e2e<N> down && yo -m e2e<N> up` cycles in a row each exit 0, and `yo status` then reports the 1Password forward up.
- On a Linux host, `yo up --memory N --cpus C --disk G` creating a box, and `yo disk-grow G`, against real virsh.
- On a Linux host, `yo up --memory N --cpus C` on a stopped box: `virsh dumpxml --inactive` then shows the new `<memory>` and `<vcpu>` under the same uuid and ssh port, the box starts at that size, and the disk and its data are as they were. The same flags on a running box are refused and name `yo down && yo up`. With a box too large for the host's free memory, `yo up` is refused naming `MemAvailable` as the real `/proc/meminfo` prints it.
- On both hosts, `yo -m e2e<N> up --memory M --disk G` on a stopped, bootstrapped box boots twice, asks 1Password once, and ends with the new memory and disk (`yo ssh free -g`, `yo ssh df -h /`). On a box not bootstrapped yet, `yo up` refuses after the first start and leaves the definition and disk as they were.
- On a Mac, `limactl edit --tty=false NAME --memory N --cpus C` on a stopped instance is accepted by the shipped Lima and `limactl list` shows the new values. An edit it rejects leaves `lima.REJECTED.yaml` in the instance directory. `sysctl -n hw.memsize` prints the RAM in bytes.
- In a box: `nixos-rebuild` of `github:O/R/<rev>?narHash=<hash>` is accepted with the hash's `+`, `/` and `=` unencoded and refused with one character changed. `yolobox-guest rebuild switch` after editing `local.nix` builds the stamped ref.
- In a herdr pane: `command -v claude` is `~/.local/bin/claude`, and after `claude update` the `yolobox-claude-launcher.path` unit is not `Trigger limit hit`.
- After a reboot and its `yo up`, `yo ssh true` starts `herdr-agent-lease` (the user service), and `readlink ~/.config/herdr/herdr.sock.agent` points at `/run/yolobox/op-agent.sock` with no host herdr attached, and still does after the host herdr attaches and quits.
- On a Linux host: whether a signature with `yolobox-operator` asked from an agent session prompts 1Password or rides the master's earlier approval.
- On a Mac, `yo cp` from the guest unpacks with bsdtar using `--no-same-owner --no-same-permissions --no-acls --no-xattrs --no-fflags --no-mac-metadata`. Confirm that bsdtar accepts every flag and a download lands.
- In the initrd, a wrong passphrase makes systemd-cryptsetup log `Passphrase incorrect?`, and `journalctl -n 1 --show-cursor` prints a cursor. The unlock helper's exit 1 versus exit 7 depends on both.
- A switch that changes the egress rules reloads yolobox-egress in place and does not restart dhcpcd.
- `dhcpcd --dumplease enp0s1` as root on a booted box prints `domain_name_servers=` followed by the lease's servers (the script's test fakes that shape, and the script was written from dhcpcd's documentation, not a live box), and `yolobox-network-ready` is active.
- With the box running, end the operator's master (`ssh -O exit` on `yo-op.sock`) and run no `yo` command: `systemctl is-active yolobox-op-agent.socket yolobox-aws-broker.socket` stays `active` (the proxy connects per client) and `ssh-add -l` as the agent fails. The first ssh to `lima-yolobox` or the herdr alias from the host (a herdr pane, or a bare `ssh`) runs `yo _ensure-forwards`, after which `ssh-add -l` works as the agent again with no `yo` command, and on libvirt that ssh asked 1Password at most once. The same with `ssh -F` on the instance's `yo.ssh.config`, which has no hook, leaves it failing. After a reboot (or `limactl start`) the box stops in its initrd: the first ssh prints one line, `yo: forwards not set up: <box> is in its initrd, waiting for the passphrase; unlock it with: yo -m <box> up`, with no ssh banner, and `yo up` restores both forwards.
- In a box with a `local.nix`, `YOLOBOX_SKIP_LOCAL_NIX=1` on the `nix eval` leaves the file out of the evaluation.
- Kill the operator's master (`ssh -O exit` on `yo-op.sock`): `yo status` reports the 1Password forward down and, when AWS is enabled (the `aws` CLI is installed and `~/.aws/config` has SSO profiles), the AWS forward too, and names `yo up`, and the next `yo ssh true` restores them (and, on Linux, the broker): `ssh-add -l` and `aws-creds` work as the agent again.
- A box whose initrd asks: `yo up` prompts once. A fresh box that was stopped before its bootstrap: `yo up` prompts never.
- The initrd's sshd sends `yolobox-initrd` in its banner (`ssh-keyscan -p <port> 127.0.0.1` while the box waits for its passphrase), and on libvirt `yo ssh true` against a box already up makes no 1Password prompt beyond the masters' first logins.
- A second `ssh -O forward -R` of a forward the master already carries exits 0, and with `StreamLocalBindUnlink yes` a forward binds over a socket a dead master left in `/run/yolobox-op`: `yo ssh` twice, then kill the master and `yo ssh` again, and `ssh-add -l` works as the agent each time.
- On a Mac, `yo -m e2e<N> up --memory 4 --cpus 2 --disk 40` creates the instance with `limactl create --set .ssh.localPort=N`, and Lima's hostagent listens on N.
- On a Mac, while a box waits in its initrd for the passphrase, `lsof -nP -iTCP:<port> -sTCP:LISTEN -Fp` names the hostagent's pid alone, as it does for a box in stage 2.

## Facts the code does not tell you

Keys and the disk:

- The passphrase is an Ed25519 signature over a fixed message. RFC 8032 makes Ed25519 deterministic, and 1Password does not document that it follows it: confirm by deriving twice in one process after any 1Password upgrade.
- The initrd's unlock helper ends a finished unlock with the line `yolobox-unlock: unlocked` (the fact `unlock_unlocked_line`). `yo` takes exit 0 without that last line for an error, not an unlock. Its failures are the `unlock_exit_*` codes, and its ERR trap turns any other failure into `unlock_exit_unexpected`.
- On libvirt `<instance dir>/disk-volume` records the disk volume's build: `building` before the volume is created, `built` after its resize. `yo` rebuilds only a volume recorded `building`, and refuses to touch one it has no record of.
- `cryptsetup --key-file -` takes the key byte for byte, a trailing newline included, so the scripts feed the passphrase without one.
- `cryptsetup reencrypt --device-size` keeps a sparse image small but leaves plaintext past the encrypted region. qemu's default `discard=ignore` makes a discard alone keep it. So the in-place encryption zeroes the tail through write-zeroes first, and discards it only where the disk has no write-zeroes offload.
- On Lima the initrd's sshd and stage 2's sshd answer on the same host port, so `yo` tells them apart by their banner words before every login: `yolobox-initrd` (the fact `initrd_ssh_banner_mark`, `VersionAddendum` in `nix/luks.nix`) and `yolobox-stage2` (`stage2_ssh_banner_mark`, in `nix/base.nix`). An ssh banner with neither word is the seed image's stage 2. A line that is no ssh identification is something else on the port, and `yo` raises an error that quotes it. `yo` reads the banner again right before it derives and sends the passphrase.

SSH:

- A unix socket path must be shorter than 104 bytes on macOS and 108 on Linux, and OpenSSH binds a master at `<ControlPath>.<16 random characters>` first, so the ControlPath gets 17 bytes less.
- ssh expands `%`-tokens and `${NAME}` in every path `yo` hands it: `IdentityFile`, `IdentityAgent`, `ForwardAgent`, `ControlPath`, `UserKnownHostsFile`, both sides of a `-R` forward and the hook's `Match exec`. It does so in the config files and on the command line alike, `-i` included. `-F` and `-E` take their path as it is. So a `$HOME` with a `%` would name another file. `sshconfig.ssh_expanded` writes `%` as `%%`, and it refuses `${`, which ssh cannot escape. Every such value goes through it: `sshconfig.quoted` in the config files, `sshconfig.ssh_opt` for `-o`, and `sshconfig.forward_path` for a forward's sides. A forward's side is also in brackets, because a `:` would end it, and a `]` is refused. `ssh -G` prints `IdentityFile` before it expands the tokens and the other paths after.
- Lima rewrites its instance's `ssh.config` on every start, which is why `yo`'s two files (`user.ssh.config`, `yo.ssh.config`) have names of their own and Lima's file is left to Lima.
- Lima's hostagent keeps its own persistent master at the instance's `ssh.sock`, so `yo`'s operator master lives at `yo-op.sock`. `yo` asks that master for both reverse forwards every time it opens or rides it, since any session (git, an editor, a bare ssh) may have opened it without them.
- ssh asks for agent forwarding only while it holds an identity agent. The Lima roles' config says `IdentityAgent none`, so `yo ssh` passes `IdentityAgent` and `ForwardAgent` with the same 1Password socket. `IdentitiesOnly yes` keeps its login on Lima's key, so 1Password signs nothing for it.
- Lima 2 pins the guest's host key in the instance's `ssh.known_hosts` and logs `host key mismatch` when the initrd's per-boot key answers instead. The warning is Lima's. Nothing stores the initrd's key, so it cannot be made to match. `yo` checks its own pin and the banner. `yo` starts Lima with `--log-level=warn`, so only Lima's warnings and errors reach the terminal.
- `yo`'s own pin is the instance's `known_hosts`, with its lines under the `HostKeyAlias` that both ssh blocks name (`vm_host`), not under `[127.0.0.1]:port`. The ssh port can change (`limactl edit --set .ssh.localPort`). ssh would then miss a pin keyed on the port, and `accept-new` would learn the new port's answer. The fetch that writes the pin first proves the listener the VM's (`sshx.proved_ssh_facts()`, the same proof as the initrd's gate). It dials the port it proved with an explicit `Port`, not the one `yo.ssh.config` names. It fails on any line but a blank one or an `ssh-rsa` or `ssh-ed25519` host key, the two NixOS generates. First contact checks no host key, so without that proof a process already on the port would be offered the operator's key and could have its own key pinned.
- sshd opens an `AuthorizedKeysFile` with the target user's privileges, so the agent cannot read the root-owned key file lima-init writes. It gets the key from a root-run `AuthorizedKeysCommand`.
- herdr gives panes `SSH_AUTH_SOCK=<its API socket>.agent`, a symlink whose fallback is fixed at server start and which otherwise follows agents registered over the API only while their connection lives. The box's `herdr-agent-lease` holds that registration. The agent's login shell (`environment.extraInit`) keeps that inherited `SSH_AUTH_SOCK` and sets the box's socket (`facts.agent_auth_sock`) only when it has none, as CONSTITUTION requires. The other `agentEnv` variables it sets unconditionally.
- A forward's probe (`forwards.judge_forward`) goes through `sshx.lost_or` first, so a login ssh could not make (its own 255 and words) is the box out of reach, which `yo status` reports as `guest forward not checked`, never a probe's answer. `forwards.op_agent_answer` reads `ssh-add -l` as one of four answers:
  - exit 0 serves keys.
  - exit 1 with "The agent has no identities" is a live agent that lists nothing (a locked 1Password).
  - "communication with agent failed", "Error connecting to agent" or "Could not open a connection" is a dead forward.
  - anything else is unknown, and `yo` shows it in its own words as a down forward.
- ssh exits 255 both when it cannot connect and, without a word, when the remote command dies of a signal. Only a 255 with ssh's own message means the box is out of reach.
- `ssh -E FILE` writes ssh's own messages to FILE and leaves the remote command's stderr on stderr. sshd refusing every key makes ssh print `USER@HOST: Permission denied (publickey).` there. The agent's rc files can print the same line on the session's stderr and exit 255. So `yo` judges the agent's login (`sshx.broken_agent_login`, which runs `echo yolobox-agent-login`) by that file alone.
- On a Mac, Lima's hostagent itself listens on the box's ssh port. `lsof -nP -iTCP:PORT -sTCP:LISTEN -Fp` prints a `p<pid>` line per process holding a listener and an `f<fd>` line per descriptor, and exits 1 with no output when nothing listens (and for other failures too). `yo` proves the only listener is the hostagent (`limactl list`'s `hostAgentPID`, which Lima reads from `ha.pid`) under the box lock at three points: at the initrd gate and before the host-key fetch, both through `sshx.proved_ssh_facts()`, and again right before every `root` login (`unlock.root_argv()`). On Linux `ss` proves it passt's at the same three points, and there no listener at the gate is fine, since the check before root's login sees who took the port since.
- `ssh -O check` prints `Master running (pid=N)` for a live master, and `Control socket connect(PATH): ...` when nothing answers the socket. `yo` reads a master only from those words.

Network:

- In the output hook, `oifname` is the interface of the route chosen before NAT. A DNAT that reroutes does not update it. Hence the egress table judges destinations.
- passt keeps the guest's source port, so a fixed tailscaled port in a box collides with the host's own tailscaled. Hence a box's tailscale module sets `port = 0`.
- passt binds every guest UDP flow on the host with the guest's own source port, and a host program that holds that port makes passt log `Couldn't open flow specific socket` and drop the datagram, so a guest DNS query to the gateway is lost. Hence `nix/hardening.nix` sets the guest's `net.ipv4.ip_local_port_range` to `10240 32767`, below the host's default ephemeral range (32768-60999), and any other UDP port a box listens on or sends from must stay outside that host range too.
- passt reads the host's resolver at start and puts it into the guest's DHCP lease. `passt_t` may read only `net_conf_t`. A root editor that replaces a resolver file by rename (resolved's stub, which `/etc/resolv.conf` links to) leaves the editor's label on it. SELinux then denies passt, the lease has no DNS server, and the guest boots without DNS, silently. Hence a start (never ssh, status, down or destroy) and `host-setup.sh` refuse a resolver whose label's type field is not `net_conf_t`, read with `getxattr` and `stat -c %C`. With SELinux disabled, the kernel returns no `security.selinux` attribute (ENODATA or EOPNOTSUPP) and `stat` prints `?`. No label can deny passt then, so that passes. A local policy module that lets passt read the wrong label is the wrong fix: chronyd is denied the same read.
- `virtqemud_t` has no `execute` and `execute_no_trans` on `virt_hook_t`, the label of the hook, which is correct. The hook runs only because the policy ships `virtqemud_t` as a permissive domain, and it stops the day Fedora makes it enforcing. `host-setup.sh` therefore installs `linux/yolobox-virt-hook.cil`, which allows exactly those two permissions (`open`, `read` and `getattr` on the hook are already allowed, and no AVC other than these two was logged). It installs the module when `semodule -l` does not list it or `semodule -E` extracts a different text, and a failing `semodule` stops the run. Never relabel the hook to get around the denial. Nothing removes the module but `semodule -r yolobox-virt-hook`.
- The passt directory's tmpfiles rule lives in `/etc/yolobox/yolobox-passt.conf` and `yolobox-host.service` applies it before virtqemud on every boot. Never put it in `/etc/tmpfiles.d`: dracut copies that directory into the initrd, which has no `qemu` account, and every boot then logs `Failed to resolve user 'qemu'`. The libvirt hook cannot create the directory itself, since it returns when the directory does not exist yet.
- `ss -e` prints `ino:` for every socket and `uid:` only for an owner that is not root (iproute2's `sock_details`), so a listener line with its `ino:` and no `uid:` is root's.
- In the Linux host table, `meta skuid` does not match a packet without a full socket (neighbour discovery, MLD, IGMP, kernel NFS, WireGuard), which is why the rule is a positive match on `yolobox-vm`.
- `dig` exits 0 on an ICMP unreachable, so a DNS probe must read the answer, not the exit code.
- gvproxy, Lima's gateway, answers some DNS questions itself (`. NS`), while a name it must forward to the host can time out. Hence the gateway probe resolves a real name.
- The guest resolves through the gateway, so `yolobox-guest status` probes egress at an address (`https://1.1.1.1`): a probe by name would read a dead gateway DNS as dead egress.
- `yolobox-guest status` prints `internet=` as `ok` (curl got an HTTP status), `dead` (curl's exit 7, could not connect, or 28, timed out) or `unknown: ` and curl's words, and `gateway_dns=` as `ok` (an address came back), `dead` (no address, or dig's own no-reply line) or `unknown: ` and dig's words. A no-reply line starts `;;` and says `timed out`, `no servers could be reached`, `connection refused` or `unreachable`, in any case: bind 9.18 and later print `;; communications error to 192.168.5.2#53: connection refused` and `host unreachable`, the egress table's ICMP answer.

The host CLI and the broker:

- `yo ssh`, `enter`, `cp`, `code` and `zed` first declare a bootstrapped box's services as `yo up` does (the operator's master, both forwards, the AWS broker), so any of them restores a master, forward or broker that died. On a box not bootstrapped yet they declare nothing and say nothing. They still run when the services cannot be set up, and print why. `yo ssh` is the way into a box whose forwards are broken. `yo status` names `yo up` beside a forward that is down. The same commands print a forward that is down right after `yo` declared it as a refusal, and carry on.
- Only a guest session's output is quoted behind `  | `. A host tool's stderr (virsh, limactl, tar) is printed inline.
- `yo` caps a guest session's captured output at 1 MiB per channel. Past that, `yo` kills the session and names it. `yo` judges its timeout before every read, so a session that prints without a pause still ends at it. The agent owns what a session prints.
- A `yo cp` download skips `node_modules` and `.venv` anywhere, and `target` and `.next` only beside a `Cargo.toml` or `package.json` (the facts `gc_build_dirs`, `gc_removed_outright` and `build_output_manifests`), and names each skip.
- A Lima instance that departs from `lima/yolobox.yaml` gets one remedy: a single `limactl edit` chain when every gap can be edited while stopped, otherwise a recreate that warns the disk is lost. Every recreate remedy `yo` prints is `yo destroy --yes && yo bootstrap`, built in one place that always prefixes it with the warning that recreating the box deletes everything on it, so no caller can print it without.
- The broker serves each socket one connection at a time and queues the rest in a 64-deep listen backlog. It caps a request line and its headers at 8 KiB, and they must arrive within 10 s of the accept, however slowly the client sends them. It writes the reply under a 10 s timeout, and kills a credential mint after 30 s.
- `yo` asks the broker's control socket for `/health`: a JSON object is a broker, no socket or a refused connect is none, and any other answer is an error that shows it, since that broker still holds the socket.
- The broker's SIGTERM handler only sets an event. A thread cleans up and exits, because a handler that logs can deadlock on the log's lock.
- Each box has its own broker in `<instance dir>/aws-broker/`: `guest.sock` (forwarded into that box), `ctl.sock` (yo's `/health`), `yo.lock` and `broker.log`. The instance directory is `~/.lima/<name>` on a Mac and `~/.local/state/yolobox/instances/<name>` on Linux. `yo` refuses `-m` while it parses the command line when `$HOME` plus the machine name leaves any of the box's sockets too long, the default machine included (`state.sockets_refusal`). `yo destroy --yes` stops the box's broker before the driver's pieces go. On Linux the broker watches the operator's master, and a broker that ends with it would unlink its sockets while `yo` deletes the directory. `yo` holds `yo.lock` across the whole of `ensure_aws_broker`, so two `yo` commands cannot race through read-allowlist, health, kill, start and push. The broker's own `<socket>.lock` is a different lock. If `yo` holds it, every broker `yo` starts fails.
- `<box>.box.lock` in the state directory is the box's own lock. Each command takes it its own way:
  - `yo up`, `yo bootstrap` and `yo disk-grow` take it once, before their first read of the box. They wait for it, saying in one line that another `yo` holds it and which commands may. They hold it to their end, the rebuild, the resize, the herdr machine and the services included.
  - `yo down` and `yo destroy --yes` hold it for their whole run and refuse while another `yo` holds it.
  - `yo status` takes it without waiting, only to look inside an initrd as `root`, and says so when another `yo` holds it.
  - `yo _ensure-forwards` takes it without waiting, for the whole of its run, and returns at once, saying nothing, when another `yo` holds it. It holds the lock up to 30 s per attempt. So an editor that keeps retrying against a paused box holds it most of the time, and `yo down` or `yo destroy --yes` then refuses with the lock busy. Run it again.

  `yo destroy --yes` deletes the box's lock file as its last step, still holding the lock, and only after every piece went (a failed destroy leaves it). That is safe because of `common.held_flock`. Once it holds a lock, it checks that the path still names the file it locked, and starts over on the new file when it does not. So a `yo up` that waited on the deleted file never holds it beside a fresh lock. Other locks go through the same check. `ssh-config.lock` guards the include line in the shared `~/.ssh/config`, and `yo` reads that file again under the lock.
- A box's memory and CPU count live only in libvirt's definition (`virsh dumpxml --inactive`, read by `domain_facts()`) and in Lima's `lima.yaml` (read through `limactl list`). Its disk is the volume's capacity or Lima's `Disk`. `<instance dir>/domain.xml` is a rendered copy `yo` never reads back. `yo up --memory N --cpus C` on a stopped box is one `virsh define` of the full rendered template (the uuid and ssh port read from the definition) on Linux, and one `limactl edit --tty=false NAME --memory N --cpus C` on a Mac. `yo` checks the memory and CPUs first, `vm.preflight` runs before the 1Password listing, and a refusal changes nothing. Only libvirt's change is atomic, because the define either happens or does not. A failed define leaves the old definition. A host that dies after the define and before the start leaves the box off at the new size, which a plain `yo up` starts. Lima validates the edit and then writes `lima.yaml` in place, not by temp-and-rename. So a host that dies inside that write may truncate it. The instance then reads as Broken, and the remedy is to recreate it. `limactl edit` runs in the instance directory (`proc.run(cwd=...)`) because lima leaves a rejected edit there as `lima.REJECTED.yaml`. A Mac refuses a `--memory` above `sysctl -n hw.memsize`.
- `vm.preflight` refuses a size flag on a box that is not off, whatever the flag. One function builds the remedy (`vm.started_box_refusal`). It names the command refused (`yo up` or `yo bootstrap`), and takes the way out from the driver's own refusal of `yo down` for the state (`driver.stop_refusal`):
  - `yo down && yo up FLAGS` when `yo down` can stop the box.
  - otherwise that refusal's words, followed by `yo up FLAGS` for when the box is stopped. libvirt's `StopRefused` covers `paused`, `pmsuspended`, `crashed` and any other word, and names the resume or wake command or says yo does not know how to leave the state. Lima's covers `Broken` and the transitional words.

  The remedy never names a command that would loop back to the refusal.

  A larger `--disk` on a box that exists, or the disk it has, goes through `vm.grow_disk`, the one path of `yo disk-grow`, `yo up --disk` and `yo bootstrap --disk`. `yo` knows whether the root is encrypted only once the box is up (`lsblk` over ssh), and nothing on the host says so while it is off. So the path starts the box first, at the size asked. By then `vm.preflight` has refused everything refusable (the memory and CPUs, the Mac's cap, the free-memory guard at the memory the box starts with). The driver's `start` applies the memory and CPUs in the one definition (libvirt) or one `limactl edit` (Lima) it makes just before it starts. `yo` then refuses a box without an encrypted root, which has only been started, at the memory asked and with its disk as it was.

  Otherwise `yo` derives the passphrase once and stops the box. The disk grows while the box is off (`driver.grow_disk`). `vm_restart` starts the box again. It has no size to carry, and `yo` does not judge it against the free memory again, since the box held that memory a moment ago. Then the mapping and filesystem grow. The services wait for that last start. The box boots twice and 1Password asks once, since both starts share one `PassphraseSource`.

  `vm.existing_disk_growth` refuses a smaller `--disk` as a shrink, before anything. The disk the box has is a growth that stops nothing and runs the root's growth again. That is a no-op at full size, and it finishes a run that failed after the volume grew. It is also why `yo` refuses `yo up --disk <current>` on a box not bootstrapped yet. A bootstrap grows the disk after its encrypting reboot, since only an encrypted root grows, and before the services.
- On a Linux host `yo` judges a start of a box that was off against `MemAvailable` in `/proc/meminfo`. The box's memory (the asked, else its definition's, else the default 16 GiB) plus 4 GiB must fit. Swap does not count. A missing or garbled line is an error with no fallback field. `yo` reads the other active domains only to explain a refusal. The static check (`MemTotal` less the 4 GiB and every active domain's maximum memory) stays for an explicit `--memory` at creation and at a resize, because it also counts a domain that has not grown into its memory yet. `vm_restart`, which bootstrap's reboot and disk-grow's restart call, skips the guard and carries no size: the box ran at that size a moment before in the same command. A Mac has no guard, since macOS has no figure that means "available".
- Every tool `yo` runs through `proc` runs under `LC_ALL=C`, and `sshx.guest_argv`, which `ssh_run` and `yo cp`'s download build on, starts every guest command with `env LC_ALL=C`, since `yo`'s ssh config passes no `SendEnv` and the guest would otherwise use its own locale. No ssh command line is built outside `sshx` but the initrd's unpinned login and `ssh -G`. `yolobox-guest` and every script that matches a tool's words export `LC_ALL=C` at their top. Only the interactive `exec` of `yo ssh` and `fzf` keep the operator's locale.

Hosts and shells:

- `sudo -u agent CMD` runs in the caller's cwd, and the operator's home is 0700, so give it `env -C /`.
- On a Mac `/tmp`, `/var` and `/etc` are symlinks into `/private`, and `yo cp` refuses an upload spelled through them. Spell the path as `pwd -P` prints it.
- bash's `cd ""` succeeds and stays where it is.
- On a Mac `$TMPDIR` is a long `/var/folders/...` path (a ControlPath under it passes 104 bytes), `PATH_MAX` is 1024 and `/bin/bash` is 3.2, so the tests that need bash 5.1 skip through `bash_version()`. Xcode's Python caches `.pyc` files in `~/Library/Caches/com.apple.python` keyed by mtime and size at 1 s resolution: run the suite with `PYTHONDONTWRITEBYTECODE=1` while flipping a test, and clear that cache and `__pycache__` after, or an edit made within the same second runs the old code.
- nix's `builtins.match` is POSIX ERE over the whole string (`\s` is a literal `s`), and nix sorts strings bytewise, so compare its lists with `LC_ALL=C sort`.

systemd and nix:

- systemd re-applies `RuntimeDirectory` ownership before every command it spawns, `+` ones included, so it undoes a `chgrp` in `ExecStartPre`. The `chgrp` must be in `ExecStartPost`.
- `PathModified` fires on every write. A ~330 MB claude download trips the path unit's `TriggerLimitBurst`. `PathChanged` fires a handful of times.
- `virtualisation.podman.autoPrune` renders a root timer that has nothing to prune on a rootless-only box, hence the agent's user timer. `du` undercounts rootless podman storage. Use `podman system df`.
- A NixOS activation snippet must not `exit`: that skips the later snippets. Fail with `false`, which the runner's ERR trap records.
- The ESP holds one kernel set. When a switch behaves strangely, check `df /boot` and compare `readlink /run/current-system` with `readlink /nix/var/nix/profiles/system`. If they differ, do not garbage-collect.
