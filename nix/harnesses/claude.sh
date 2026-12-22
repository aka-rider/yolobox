#!/usr/bin/env bash
# The box's ~/.local/bin/claude: Claude Code leaves a custom one alone, and a wrapper on the
# system PATH would lose to it. It exists to export HERDR_AGENT.
# CLAUDE_VERSIONS_DIR, CLAUDE_VERSIONS_PATH and YOLOBOX_AGENT_USER are set by the build.

# The binaries are the agent's own downloads: any other account would run agent-written code.
if [ "$(id -un)" != "$YOLOBOX_AGENT_USER" ]; then
    echo "claude: this runs binaries the agent installed; run it as $YOLOBOX_AGENT_USER" >&2
    exit 1
fi

# A binary written in the last minute may still be downloading; take it only if it is all there is.
newest="$(claude_versions ! -mmin -1 | tail -n 1)"
[ -n "$newest" ] || newest="$(claude_versions -true | tail -n 1)"
if [ -z "$newest" ]; then
    echo "claude: no installed version under $CLAUDE_VERSIONS_DIR; the agent's user unit" >&2
    echo "  yolobox-harness-install installs it: journalctl --user -u yolobox-harness-install" >&2
    exit 127
fi

# herdr classifies by process name, and this binary is named after its version.
export HERDR_AGENT=claude
binary="$CLAUDE_VERSIONS_DIR/$newest"
# The build's variables are the launcher's, not claude's.
unset CLAUDE_VERSIONS_DIR CLAUDE_VERSIONS_PATH YOLOBOX_AGENT_USER
exec "$binary" "$@"
