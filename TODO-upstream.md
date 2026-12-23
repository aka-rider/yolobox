# To report upstream

Problems in other projects that nobody has reported yet, each with the text to post.

## pi-agent-browser-native: a stale `SingletonLock` blocks the browser

Post at [fitchmultz/pi-agent-browser-native](https://github.com/fitchmultz/pi-agent-browser-native/issues).

Until it is fixed: make sure that no browser uses the profile, then run `rm ~/.pi/agent-browser/profile/Singleton*` as the agent.

### Title

Linux: `agent_browser` cannot start after an unclean shutdown leaves a stale `SingletonLock`

### Text

**Version:** reproduced on 0.9.92. The launch code in 0.9.93 is identical. NixOS, Chromium 158.0.8127.107.

**Problem:** if the machine stops while the shared browser runs, Chromium leaves `SingletonLock` in `~/.pi/agent-browser/profile`. After the reboot, `agent_browser` fails:

```
Browser executable (/run/current-system/sw/bin/chromium) did not leave a live, verified profile owner (PID …).
```

**Reproduce:**

1. Close the shared browser.
2. In the profile directory, run `ln -s "$(hostname)-<dead PID>" SingletonLock`.
3. Open any page with `agent_browser`.

I hit this with a lock left by a real unclean stop. After I removed `SingletonLock`, `SingletonSocket` and `SingletonCookie`, the same call worked.

**Cause (from reading the code):** `captureLaunchedProcess` first inspects the profile about 100 ms after the launch. If Chromium has not replaced the old lock yet, `readSingletonOwner` returns `other`. That becomes `mismatch`, which is not retried. The new browser then gets SIGTERM, and the old lock stays for the next attempt.

Chromium itself recovers from such a lock. `process_singleton_posix.cc` removes a lock whose PID is not a running Chrome process, then starts normally.

**Suggested fixes:**

1. In `readSingletonOwner`, treat a lock from this host as missing if its PID is dead.
2. In `captureLaunchedProcess`, retry `mismatch` until the deadline while the new process is alive. This should also cover shell wrappers: NixOS starts Chromium through a `bash -e` script, and `inspectUnixArgv` returns `mismatch` until that script calls `exec`. I have not seen that case fail in practice.
