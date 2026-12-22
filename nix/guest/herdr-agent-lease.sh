#!/usr/bin/env bash
# herdr keeps an SSH agent registered while that connection stays open and ends it on the next
# byte written, so this writes once and waits; systemd restarts it. Env is set by the build.

die() {
    printf 'herdr-agent-lease: %s: %s\n' "$HERDR_API_SOCK" "$1" >&2
    exit 1
}

# The coproc keeps the write end open: end of input would half-close the connection.
coproc lease { socat - UNIX-CONNECT:"$HERDR_API_SOCK"; }

printf '{"id":"yolobox:ssh-agent","method":"%s","params":{"socket_path":"%s"}}\n' \
    server.ssh_agent.register "$AGENT_AUTH_SOCK" >&"${lease[1]}"
IFS= read -r reply <&"${lease[0]}" || die "closed before replying"
[[ $reply == *'"result":{"type":"ok"}'* ]] || die "refused $AGENT_AUTH_SOCK: $reply"

# socat ends when herdr closes the connection.
# shellcheck disable=SC2154 # bash sets lease_PID for the coproc named lease
wait "$lease_PID" || true
die "herdr ended the SSH agent lease"
