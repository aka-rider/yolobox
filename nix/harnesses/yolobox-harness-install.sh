#!/usr/bin/env bash
# Installs claude and pi from their vendors, as the agent. CLAUDE_VERSIONS_DIR is set by the
# build; yolobox-claude-launcher-keep is on the unit's PATH.

# herdr's words are matched below.
export LC_ALL=C

cd "$HOME"
mkdir -p .local/bin
pi="$HOME/.pi/agent/bin/pi"

# One vendor's outage must not stop the others: each phase has its own errexit subshell, and
# any failure fails the unit at the end, so it is retried. Phases are idempotent.
failed=0
phase() {
    local status
    set +e
    (
        set -e
        "$@"
    )
    status=$?
    set -e
    if [ "$status" -ne 0 ]; then
        echo "yolobox-harness-install: phase '$*' failed (exit $status)" >&2
        failed=1
    fi
}

vendor_install() {
    curl -fsSL --proto '=https' --tlsv1.2 "$1" | bash -s "${@:2}"
}

claude() {
    local installed
    installed="$(claude_versions -true)"
    [ -n "$installed" ] || vendor_install https://claude.ai/install.sh latest
    # Unconditional: upstream leaves a custom launcher alone on updates, not on install.
    yolobox-claude-launcher-keep
}

# No tty, so pi's installer takes its defaults and never edits an rc file.
pi() {
    [ -x "$pi" ] || vendor_install https://pi.dev/install.sh
    ln -sfn "$pi" .local/bin/pi
}

# Writes into pi's extensions, so after pi.
herdr_pi() {
    local status
    # grep -q on a pipe would SIGPIPE the producer.
    status="$(herdr integration status || true)"
    grep -q '^pi: current' <<<"$status" || herdr integration install pi
}

phase claude
phase pi
phase herdr_pi
for tool in claude pi node; do
    phase env "$tool" --version
done
[ "$failed" = 0 ]
