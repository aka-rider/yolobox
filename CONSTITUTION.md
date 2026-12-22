# Constitution

The rules for changing this repo. A reason tells you when a rule stops applying. Read `AGENTS.md` first.

## Before you start

- ALWAYS find out whether you are on the host or in the guest before you run anything. `uname` may say `Linux` in both. Only the guest has `yolobox-guest`, and only a host has `yo`.

## Versions and design

- ALWAYS treat the latest `yo` and the box it builds as the only version. Solve an incompatibility with `yo destroy --yes && yo bootstrap`, never with compatibility code, which keeps states nobody tests.
- ALWAYS bump the major version for a breaking change, so the release note can tell the operator what to do.
- ALWAYS keep the seed image's first bootstrap working (plaintext root, no `yolobox-guest`, no agent account, no stamp). Every new box passes through it.
- ALWAYS make `yo` define the box, not judge and repair it: declare the state idempotently, or refuse with one message that names one command.
- ALWAYS decide a state from an answer that names it: a banner word, a stamp, a word of a closed set. An exit code that failures share proves nothing, so show an unknown answer in its own words. An absence may lead only to a wait, a refusal, a polite stop or the operator's login, never to `root` or the passphrase.
- ALWAYS run every check that can refuse before the first step that changes the box or the host, or a refusal leaves it half done.
- ALWAYS build each remedy `yo` prints in one place, and test that it works from every state that prints it.
- ALWAYS write a file that another process or run reads atomically (a test enforces it). `broker.lock` is the exception, since it is the lock itself.
- ALWAYS judge a name, path, address or rule by fullmatch, whole words or parsed membership, NEVER by substring, prefix or `re.search`, which accept whatever contains the name.
- ALWAYS prefer the trivial implementation, and delete when in doubt.
- ALWAYS spell a literal that several languages read once, in `facts.json` (tests compare files that cannot read it).
- ALWAYS route repeated logic through one chokepoint. Push branching up, and hand helpers whole batches.
- NEVER write dead code, a wall-clock sleep that orders events, or a sentence-long comment that justifies a workaround.

## State and sequences

- NEVER turn what the box shows into a `State` outside `lifecycle.observe()`, because two classifiers disagree.
- ALWAYS make every sequence safe to run again: each step checks whether its result exists, then does it. Running the command again then replaces undo and resume code.

## Documentation

- ALWAYS keep the documentation to `README.md` (operator), `AGENTS.md` (developer) and this file (rules), and update them in the commit that changes what they say. `CLAUDE.md` only names them.
- NEVER point at another document from code, a comment or a message. The reader may have no checkout.
- NEVER write a `file:line` reference or an `X.md#anchor` link. Both move.
- NEVER write one operator's machine, network, vaults, providers or projects into a tracked file. A box's own setup lives in `/etc/yolobox/local.nix`.
- NEVER cite a commit hash, past tag or version as provenance or an era boundary, since history gets rewritten. Other repos' hashes and pinned action SHAs are exempt.
- ALWAYS keep `TODO.md` to open items that wait on upstream, each with its link. The change that finds a bug here fixes it.

## Tests

- ALWAYS test behaviour through a public interface (`cli.entry`, or a script under bash with fakes). Delete a test that restates the code.
- NEVER patch `yolobox_cli` in a contract test, only the standard library, so that code can change and tests hold.
- ALWAYS test the extremes (empty, zero, negative, huge, malformed), and the happy path once.
- NEVER let a test reach the operator's real home, with its 1Password agent and boxes. Every test module imports `tests/shell_harness.py`, which enforces it.
- NEVER let a unit test depend on the host OS, a hypervisor or a running box. Skip when a tool is missing. CI fails a skip, which would hide a broken probe.
- ALWAYS flip each new test and watch it fail. Run a live check beside a positive control through the same path, one layer at a time, asking what only the target can answer.

## The VM

- ALWAYS keep the VM rebuildable from this repo plus `/etc/yolobox/local.nix` and its imports. Other hand setup is lost with the box.
- ALWAYS keep the mount layout of the shipped nixos-lima image (`/boot` is the ESP), except `/` on LUKS, or every new instance must migrate mounts.
- ALWAYS keep `boot.loader.grub.configurationLimit = 1`, because the 249 MiB ESP cannot hold more.
- ALWAYS keep `restartIfChanged` false on `lima-init` and `lima-guestagent` until `nixos-lima` does, or a switch breaks Lima's port forwards.
- ALWAYS treat `lima/yolobox.yaml` as read once, at creation. Change an existing instance with `limactl edit` while stopped, or recreate it.
- NEVER let Lima mirror guest UDP, a port outside 1024-49151 or a known OAuth callback port (a test enforces it). The host would lose its own ports or receive a login.
- ALWAYS keep `vmType`, `propagateProxyEnv: false`, `ssh.loadDotSSHPubKeys: false`, `ssh.overVsock: false`, no mounts and `user.uid: 501` pinned (a test enforces it). The defaults leak Mac settings into the guest, and vsock ssh lets the agent log in as the operator.

## Disk encryption

- ALWAYS keep `/` on LUKS2, unlocked only by `yo` through the initrd's sshd. Otherwise the image is plaintext in every backup.
- NEVER use the `op` CLI or any 1Password interface but its SSH agent socket, which hands out signatures, never keys, and names the asking application.
- NEVER store a secret on disk, on host or guest: key file, passphrase, signature, token or initrd host key.
- NEVER change `LUKS_SIGN_DATA`, `LUKS_KDF_INFO` or `derive_luks_passphrase`. They make every existing passphrase, and there is no recovery slot.
- NEVER approve a `yolobox-disk` prompt outside your own `yo up`, `yo bootstrap` or `yo disk-grow`, since one signature is the passphrase. `ssh -A host yo up` to a host without 1Password counts as your own, and a forwarded agent stands in only inside an ssh session. NEVER pass that forwarded agent on into a box.
- ALWAYS grow the root with `yo disk-grow`, never `autoResize`. Only `yo` holds the passphrase.
- ALWAYS list an initrd script's tools in `inputs` in `nix/luks.nix`. A missing one leaves the box stuck.
- NEVER create or chmod under `/run/yolobox` from the initrd. The directory survives switch-root and holds the agent's sockets.
- ALWAYS label the disk last in the in-place encryption, and encrypt only a plain ext4 root (tests enforce both), so a half-done disk or someone else's is never touched.
- ALWAYS keep `PerSourcePenalties no` ahead of `Match` in the initrd's sshd config, so Lima's failing readiness probe cannot lock out `yo`.

## Accounts

- NEVER give the agent uid 501, `wheel`, `trusted-users`, sudoers or Lima's cidata account. `lima-init` adds the cidata account to `wheel` on every boot.
- NEVER give `agent` or `root` a usable password. `passwd -l` runs on every activation, because `hashedPassword` applies only when an account is created.
- NEVER grant `CAP_SYS_PTRACE` to anything the agent can run, or it attaches to root's processes. `ptrace_scope = 0` covers same-uid debugging.
- NEVER enable a setuid or capability wrapper or give the agent a group beyond the lists in `hardening.nix`, and ALWAYS keep `execWheelOnly = true`. An assertion checks the names and the groups, and the module forces the rest. Each is a path to root or to the operator's journal.
- NEVER add a direnv hook or `.envrc` loader. The agent writes the file, and the operator would run it with `sudo`.
- ALWAYS run the agent's units as user units, never `User=agent` system units, which log to a journal the agent must not read.

## SSH and identities

- ALWAYS give each ssh role a `ControlPath` that no other tool uses (Lima has `ssh.sock`). ssh never re-checks the user on a shared connection.
- ALWAYS bring 1Password into the guest as a reverse unix forward to an agent-owned socket, never `ForwardAgent` in a shared config.
- ALWAYS limit `yo ssh`'s `ForwardAgent` and `IdentityAgent` to its command line over `ControlPath=none`. A forward on a shared master outlives its pane.
- ALWAYS check the guest's host key against the instance's `known_hosts`, with `NoHostAuthenticationForLocalhost no`. Only the state probe, which forwards nothing, goes without. A changed key is ssh's refusal, never a silent rewrite.
- ALWAYS prove that the port's listener is the VM's (hostagent or passt) directly before each `root` login and before a host-key fetch that writes the pin, which dials the proved port. That fetch offers the operator's key to whoever holds the port.
- ALWAYS offer `root` only to a banner with `yolobox-initrd`, under the box lock, and the passphrase only to that login or to the resize of `disk-grow`. Any other sshd would receive it.
- ALWAYS pin nothing from a fetch with a line that is neither blank nor a host key.
- ALWAYS refuse a remote address whose banner lacks the stage-2 mark before anything changes, and print each pinned fingerprint. No listener can be proved there, so first contact is trust on first use.
- ALWAYS keep the gateway in `PerSourcePenaltyExemptList`, and admit both accounts only from it, with its address dropped off `enp0s1` (CI checks both). All host connections come from it, and the agent can use the operator's key, so loopback must be no way in.
- ALWAYS do the guest's ssh identity setup in the guest. A host reading guest-controlled paths follows symlinks to private keys.
- NEVER set `IdentityAgent` unconditionally in the guest's shared config or let an rc file replace an inherited `SSH_AUTH_SOCK`. Either loses the forwarded agent.
- NEVER copy a private key into the VM.
- ALWAYS pass ssh a path through `sshconfig.quoted`, `ssh_opt` or `forward_path`, because ssh expands `%` and `${NAME}`.

## Network

- ALWAYS keep the egress table in one constant file, loaded before the network and reloaded in place. `dhcpcd` requires its unit, which has no stop hook (tests enforce it), so a box without the table has no network.
- ALWAYS judge destinations there, not output interfaces, which are chosen before DNAT.
- ALWAYS keep `enp0s1` open on port 22 only. Lima waits 600 s on a dropped port 22.
- ALWAYS add a box-local route in `networking.dhcpcd.runHook`, since a dhcpcd restart flushes others.

## The Linux host

- ALWAYS run a box on `qemu:///system` with passt, never `qemu:///session`, a bridge or the `default` network. Only this gives sVirt separation and no layer 2 path to the LAN.
- NEVER add graphics, vsock, filesystem, channel, hostdev, tpm or a second interface to `domain.xml`, and ALWAYS redefine a stopped domain from it. Each is a path to the host.
- ALWAYS resize a domain by one `virsh define` while it is off, never `virsh set*`, which can half finish.
- ALWAYS refuse to start an off box unless its memory plus 4 GiB fits `MemAvailable`, with no fallback field, or the OOM killer decides. A restart within `bootstrap` or `disk-grow` is exempt.
- NEVER act on a domain without `yo`'s `yolobox:instance` tag naming that machine. It may be another tool's.
- ALWAYS keep the `yolobox-host` nft table, `RequiredBy=virtqemud.service` and the account `yolobox-vm`, with no `ExecStop` (tests enforce it). It is the one layer the guest cannot undo.
- NEVER put the passt tmpfiles rule in `/etc/tmpfiles.d` (a test enforces it). dracut copies it into an initrd without the account.
- ALWAYS give a `portForward` address `127.0.0.1` and a host port above the ephemeral range, or passt binds every address on a contested port.
- NEVER pass the host OS into the guest. Gate on the fact a setting needs, since x86_64 guests run under both drivers.
- NEVER write the operator's private key to a file on Linux. It stays in the 1Password item `yolobox-operator`.

## Kernel attack surface

- NEVER unblock a kernel module without a comment beside its entry that says what needs it. One `socket()` call autoloads a protocol.
- NEVER block `vsock`, `virtiofs` or `binfmt_misc`, and keep `overlay`, `fuse`, `tun`, `bridge`, `veth`, `dm_crypt`, `af_alg` and `sch_fq_codel` loadable. Lima, rosetta, podman, mesh VPNs and LUKS need them.
- NEVER turn off unprivileged user namespaces. Chromium, podman and nix builds use them.
- ALWAYS mount `/proc` with `hidepid=invisible,gid=wheel` so the agent cannot read `sudo` command lines, and keep logind in `wheel`, or it loses sessions.

## yo internals

- ALWAYS keep the exact lines `YO_VERSION = "dev"`, `YO_SOURCE_REV = "dev"` and `YO_LAUNCHER = ""` in `config.py` (a test enforces it). The packagers rewrite them.
- NEVER import `lima` or `libvirt` outside `cli.driver_for`, and ship each host only its driver.
- ALWAYS leave to a remote box's host whatever starts, unlocks, resizes, stops or builds it, and name the command to run there. The type enforces it: `BoxAccess` is no hypervisor.
- ALWAYS refuse a size flag on a box that is not off before anything changes, naming the way out. A size applies only to a box that starts.
- ALWAYS set `allow_abbrev=False` on every parser, or a prefix reaches `--yes`.
- ALWAYS print through `ui`, and pass guest text through `ui.shown()` or `ui.quoted_block()`. That text is attacker-controlled, and `out()` alone lets its newline forge a line.
- NEVER disable `services.openssh.allowSFTP`. `yo cp` uploads over sftp, which runs no agent login shell.
- NEVER upload a symlink with `yo cp`. `scp -r` copies the target.
- ALWAYS unpack a download into a staging directory, judge every member, then merge. Only files and directories land, and an absolute name, `..`, link or special file refuses all. The agent controls the stream.
- NEVER land `.git`, `.hg`, `.svn`, `.jj`, `.husky`, `.envrc`, `.vscode` or `.idea` from a download, in any case of letters. The host would run them.
- ALWAYS derive a guest path by mirroring the logical `$PWD` under `$HOME`, never `realpath`, which loses the user's spelling.
- NEVER target a guest path outside the guest `$HOME`, except `yo cp` under `/tmp`.
- ALWAYS read, decide and act under one lock where two `yo` processes can meet, and read again after taking it.
- ALWAYS take the box lock once, at the top of a command that creates, starts, unlocks, stops, rebuilds, grows or destroys, hold it to the command's end, and pass its `HeldBox` down. A second `box_lock()` in the process waits for ever.

## Distribution and release

- NEVER hand-edit `.version`. The release workflow writes it.
- ALWAYS release from the tip of `main`, since the workflow moves the tag.
- NEVER let a VM hold a checkout of this repo. Root would build a tree the agent can edit.
- ALWAYS keep `aka-rider/yolobox` public. Boxes fetch it anonymously.
- ALWAYS pin every Action to a full SHA with its tag in a comment (a test enforces it). Keep `contents: read` except in the release job, and `persist-credentials: false` on checkouts that do not push.
- ALWAYS re-run only a release's failed jobs, and NEVER turn on immutable releases, since the job moves the tag.

## Building

- ALWAYS `git add` new files before nix evaluates, or nix ignores them.
- ALWAYS run `nixos-rebuild` unpiped and read its exit code. A pipe hides a failed bootloader install.
- ALWAYS run shellcheck at default severity, as `writeShellApplication` does at bootstrap.
- NEVER pipe into `grep -q` under `pipefail`, and ALWAYS assign `mktemp` on its own line (tests enforce both). Delete only a variable the script set and found non-empty.
- ALWAYS run tools whose words you match or sort order you compare under `LC_ALL=C`, on host and guest. Only an interactive session keeps the locale.

## Harnesses, herdr and the display

- NEVER let anything but the box own `~/.local/bin/claude`, or give the launcher `runtimeInputs`, which would shadow a session's tools.
- ALWAYS watch the claude version directory with `PathChanged`, and set `StartLimitIntervalSec = 0` on its service. One download is thousands of writes.
- NEVER let a vendor installer edit an rc file. Keep `~/.claude/settings.json` a regular file and pi's settings pi's own.
- NEVER drop a retired `L+` link without an `r` rule, or it stays.
- ALWAYS keep the VM free of a C and Python toolchain, so no native npm module compiles.
- ALWAYS keep herdr in `environment.systemPackages` and export `HERDR_AGENT=claude` before the launcher's `exec`. herdr adopts the system binary and classifies by name.
- NEVER add a tmpfiles rule that deletes a file herdr installs, or one for `/tmp/.X11-unix`, which systemd ships.

## Disk and gc

- ALWAYS delete a project directory only when git ignores it and tracks nothing in it.
- NEVER delete a directory for its name alone. Only its manifest beside it decides.
- ALWAYS limit gc to caches a tool refetches, and NEVER touch model weights, app data or podman volumes.

## AWS credentials

- ALWAYS choose an AWS profile per process with `AWS_PROFILE`. botocore fixes its source at first use.
- ALWAYS run one broker per box, with socket, locks and log in the box's directory, tied to a host process that lives as long as the box, and reached over a reverse unix socket on `yo`'s own master, never TCP. A shared broker gets re-pinned, and a host VPN can blackhole TCP.
- ALWAYS start, stop and read the broker under `yo.lock`. A live broker holds a `flock` on `broker.lock`.
- NEVER add a bearer token, and NEVER log a secret. File permissions are the boundary.
- ALWAYS require a `region`, refuse a response without `SessionToken`, answer every failure with a fixed body, never the CLI's or an exception's words, and bound connections, sizes and time. The guest is untrusted.
