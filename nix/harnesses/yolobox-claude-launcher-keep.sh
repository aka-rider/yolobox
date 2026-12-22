#!/usr/bin/env bash
# Re-asserts the box's claude launcher and prunes old versions, all but the newest two.
# CLAUDE_LAUNCHER, CLAUDE_LAUNCHER_LINK and CLAUDE_VERSIONS_DIR are set by the build.

if [ "$(readlink "$CLAUDE_LAUNCHER_LINK" || true)" != "$CLAUDE_LAUNCHER" ]; then
    mkdir -p "$(dirname "$CLAUDE_LAUNCHER_LINK")"
    ln -sfn "$CLAUDE_LAUNCHER" "$CLAUDE_LAUNCHER_LINK"
    echo "relinked $CLAUDE_LAUNCHER_LINK -> $CLAUDE_LAUNCHER"
fi

# Rank all first, so a fresh download counts toward those kept; only a settled one is pruned.
older="$(claude_versions -true | head -n -2)"
for version in $older; do
    find "$CLAUDE_VERSIONS_DIR/$version" -mmin +10 -printf 'pruned %p\n' -delete
done
