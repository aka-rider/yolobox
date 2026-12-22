#!/usr/bin/env bash
# Tells systemd ready once Xvfb writes its display number, and stops it unless it got :0.
# YOLOBOX_XVFB_DISPLAY and YOLOBOX_XVFB_XKBDIR are set by the build.
: "${YOLOBOX_XVFB_DISPLAY:?}" "${YOLOBOX_XVFB_XKBDIR:?}"

announce_when_ready() {
    local number
    read -r number
    if [ ":$number" = "$YOLOBOX_XVFB_DISPLAY" ]; then
        systemd-notify --ready
    else
        echo "yolobox-xvfb: Xvfb took display :$number, not $YOLOBOX_XVFB_DISPLAY" >&2
        kill "$$"
    fi
}

# No -auth: the unix socket is the only way in. exec keeps $$ Xvfb's.
exec Xvfb -screen 0 1920x1080x24 -nolisten tcp -xkbdir "$YOLOBOX_XVFB_XKBDIR" \
    -displayfd 3 3> >(announce_when_ready)
