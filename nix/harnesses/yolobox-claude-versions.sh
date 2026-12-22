# shellcheck shell=bash
# Prepended by the build to the launcher, keeper and installer.

# Installed claude versions, oldest first: executables named as a version, so a download under
# a temporary name is never picked or pruned. "$@" is a find test, -true for all.
claude_versions() (
    [ -d "$CLAUDE_VERSIONS_DIR" ] || return 0
    # The launcher runs with a project shell's PATH, whose find and sort may not be GNU's.
    PATH="$CLAUDE_VERSIONS_PATH:$PATH"
    find "$CLAUDE_VERSIONS_DIR" -maxdepth 1 -type f -perm -u+x \
        -regextype posix-extended -regex '.*/[0-9]+(\.[0-9]+)*(-[A-Za-z0-9.]+)?' "$@" \
        -printf '%f\n' |
        LC_ALL=C sort -V
)
