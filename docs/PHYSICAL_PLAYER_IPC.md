# Independent physical player and web console

The current default remains `python field_player.py`, which starts a bundled
web server and uses its original multiprocessing command queue. To run the
web console independently, use two terminals (same project directory,
configuration and OS account):

```sh
# Terminal 1: public web console, including administration and guide
python station_42.py --server

# Terminal 2: optional physical playback (requires display and MPV)
python field_player.py --no_server
```

Do not start the bundled player at the same time as the standalone console:
both would try to bind the configured public web port. Only one physical player
should use a given runtime configuration. Stop or restart either independent
process without stopping the other. The physical stop API no longer shuts the
console down in this mode. The standalone console reports the physical player
as disconnected while it is absent, and resumes command delivery automatically
when it returns. A command that cannot be acknowledged returns an error; no
commands are persisted for later replay. Acceptance means queued, not executed.

The bridge uses JSON over a loopback-only ephemeral TCP port, separate from
the publicly configured web port. The player atomically publishes a random
instance credential and port in `<channel_socket>.ipc.json` (owner-only on
POSIX); the runtime directory must not be publicly served or writable by
untrusted users. On Windows use a runtime directory with appropriate user ACLs.
The companion `.lock` file arbitrates endpoint ownership. A crash can leave
these files behind; the next player replaces stale discovery information.
Existing physical remote channel-file IPC and the bundled command queue remain
supported. Browser viewer sessions must not use this physical bridge.

This is an opt-in process separation, not yet a service installation change.
Systemd ownership and standby behavior remain unchanged pending the later
service installation tasks. The standalone console now also runs background
schedule maintenance if `schedule_agent` is configured or `live_tv.enabled`
is true. See [headless schedule maintenance](MAIN_CONFIG_README.md#headless-schedule-maintenance).
