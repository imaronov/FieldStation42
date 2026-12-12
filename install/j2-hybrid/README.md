# FieldStation42 — J2 Hybrid Shutdown

Installation, testing, troubleshooting and rollback for the Raspberry Pi 5 J2 momentary power button.

## Overview

A brief J2 press invokes a full-screen GTK shutdown message through Labwc. After two seconds, the helper requests a graceful `systemctl poweroff`. The custom Plymouth theme is intended to continue displaying the shutdown message after the desktop exits, until the system powers off. Initially, GTK draws its own artwork and Plymouth loads a PNG. Running `update_shutdown_image.sh` converts GTK to use the same installed PNG as Plymouth. The supplied artwork uses a black background, white power symbol, **SHUTTING DOWN**, and gray **Please wait...** text. Pointer movement toward the upper-left corner is best effort, not guaranteed cursor hiding.

The existing boot theme (`pix` on the tested Pi) is preserved by using a shutdown-only Plymouth configuration. The installer does not explicitly change firmware settings or rebuild the initramfs; normal package installation hooks may still run.

## Requirements

- Raspberry Pi 5, Raspberry Pi OS / Debian 12 Bookworm, Labwc Wayland desktop and systemd.
- Tested environment: aarch64, kernel `6.12.93+rpt-rpi-2712`, Plymouth `22.02.122-3+rpt1`.
- Desktop user `pi` (or the actual logged-in desktop user), sudo access, connected monitor and SSH access for testing.
- Existing `/etc/xdg/labwc/rc.xml` with an `XF86PowerOff` binding, and `/etc/plymouth/plymouthd.conf`.
- Package repository access if dependencies are missing. The installer installs Plymouth and its themes, GTK 3/Python GI/Cairo dependencies as needed, and attempts to install `wlrctl`.

## 1. Install or update

Copy `j2_hybrid_shutdown_updated.zip` to `~/FieldStation42/install/` on the Pi. Back up any locally modified installer files before extracting over an existing directory. No uninstall is required for an update of this package.

```bash
cd ~/FieldStation42/install
unzip -o j2_hybrid_shutdown_updated.zip
cd j2-hybrid
bash enable_j2_power_button.sh --install
```

The installer requests sudo when needed, checks the `poweroff.target` dependency tree, installs the theme and systemd override, verifies the service, and configures the Labwc binding. It preserves an existing `rc.xml.bak`. An installation failure may leave some files installed; inspect the error and status before retrying.

Reboot to activate a newly changed Labwc binding (save work first):

```bash
sudo reboot
```

Reconnect after reboot and return to the installer directory:

```bash
cd ~/FieldStation42/install/j2-hybrid
```

### Enable shared artwork

Copy the separately supplied `update_shutdown_image.sh` into `~/FieldStation42/install/j2-hybrid/`. After installing the hybrid package, run it once even if you have not changed the original artwork:

```bash
bash update_shutdown_image.sh
```

This converts the installed GTK helper to use the same PNG as Plymouth. The updated ZIP predates this standalone script; extracting the ZIP alone does not install the shared-image feature.

## 2. Verify installation

```bash
bash enable_j2_power_button.sh --status
sudo plymouth-set-default-theme
sudo systemctl cat plymouth-poweroff.service
```

Confirm the Labwc power key calls `/usr/local/bin/j2_shutdown_display`, the poweroff dependency tree contains `plymouth-poweroff.service`, and the service has the following drop-in settings:

```ini
[Service]
BindReadOnlyPaths=/etc/j2-shutdown/plymouthd.conf:/etc/plymouth/plymouthd.conf
ExecStart=
ExecStart=/usr/sbin/plymouthd --mode=shutdown --attach-to-session --tty=/dev/tty1
```

The default theme should remain the original boot theme (observed as `pix`). An inactive poweroff service during normal desktop operation is expected.

## 3. Test the GTK splash

Run as the logged-in desktop user, **without sudo**, from the desktop terminal or SSH while the desktop is running:

```bash
bash enable_j2_power_button.sh --preview
```

Expected: the full-screen message appears for about two seconds and closes without shutting down. The pointer may move toward the upper-left corner. If SSH cannot identify a unique Wayland socket, use the desktop terminal or set `WAYLAND_DISPLAY` to the correct socket name. A direct desktop preview is also available:

```bash
/usr/local/bin/j2_shutdown_display --preview
```

## 4. Test the Plymouth splash

**Use SSH only. Save all graphical work first.** This preview stops the display manager, closes graphical applications and restarts the desktop if it was previously active. It does not request a shutdown.

```bash
bash enable_j2_power_button.sh --preview-plymouth
```

Enter `y` at the prompt. Watch the connected monitor, not the SSH terminal. The custom splash should appear for approximately ten seconds, then the desktop should return. A successful exit status alone does not establish that the splash was visible.

The revised preview clears an existing Plymouth daemon, waits two seconds, checks that Plymouth is no longer active, switches to VT1, and starts Plymouth with `--tty=/dev/tty1` while retaining the real kernel command line. A private systemd bind mount selects the custom theme without replacing the global boot configuration. Debug output is written to `/tmp/j2-custom-debug.log`.

## 5. Test the actual J2 shutdown

Save all work and ensure the Pi can be powered on again. Briefly press and release J2 once; do not hold the button. This test really powers off the Pi and disconnects SSH.

Expected sequence:

1. GTK shutdown screen appears immediately for about two seconds.
2. Graceful system shutdown begins without a confirmation dialog.
3. Plymouth displays the matching shutdown screen as the desktop releases the display.
4. The system powers off. A brief blank interval or early display loss may occur depending on hardware and shutdown ordering.

Power the Pi back on using the normal supported power-on method. Verify that the original boot splash and desktop still work. Do not disconnect power until shutdown has completed.

If persistent journal history is available, inspect the previous boot's shutdown logs:

```bash
sudo journalctl -b -1 -u plymouth-poweroff.service --no-pager
sudo journalctl -b -1 --no-pager | grep -Ei 'plymouth|poweroff|backlight' | tail -80
```

## 6. Customize both shutdown splash screens

The shared artwork source is `theme/shutdown.png`. Both renderers load the installed copy at `/usr/share/plymouth/themes/j2-shutdown/shutdown.png` after the first successful conversion.

1. Edit or replace `theme/shutdown.png` with a valid PNG. The original artwork is 600 × 230 pixels; other dimensions are supported. For the closest visual match, use an opaque black background and center the artwork within the image.
2. Apply the image:

   ```bash
   cd ~/FieldStation42/install/j2-hybrid
   bash update_shutdown_image.sh
   ```

3. Test GTK as the desktop user and Plymouth from SSH (save graphical work first):

   ```bash
   bash enable_j2_power_button.sh --preview
   bash enable_j2_power_button.sh --preview-plymouth
   ```

The updater requests sudo automatically, validates the PNG using GdkPixbuf, checks the installed helper layout on first conversion, and checks the resulting Python syntax. It installs the image with mode `0644` and the modified helper with mode `0755`, using atomic file replacement. Subsequent runs recognize the `J2_SHARED_PNG_V1` marker and normally replace only the image. GTK centers the artwork on black and scales down proportionally without enlarging it, matching the intended Plymouth behavior. The existing shutdown timing, poweroff logic and pointer handling are retained.

An optional alternate PNG path is supported:

```bash
bash update_shutdown_image.sh /path/to/custom.png
```

This installs the alternate image directly; it does **not** replace the project copy at `theme/shutdown.png`. Keep that source synchronized if you want future default updates or reinstalls to use the same artwork.

Verify the default source was installed and the helper was converted:

```bash
sha256sum theme/shutdown.png /usr/share/plymouth/themes/j2-shutdown/shutdown.png
grep -n J2_SHARED_PNG_V1 /usr/local/bin/j2_shutdown_display
```

The two hashes should match when using the default source. No reboot, service restart, package reinstall or initramfs rebuild is required for an image update. The boot theme remains unchanged. Re-run the updater after reinstalling the original GTK helper or hybrid package, which may overwrite the conversion or artwork.

### Shared-image backups and rollback

The updater preserves the first pre-conversion copies (not a history of every image update):

- `/usr/local/bin/j2_shutdown_display.pre-shared-image.bak`
- `/usr/share/plymouth/themes/j2-shutdown/shutdown.png.pre-shared-image.bak`

To restore the original independently rendered GTK splash and original installed Plymouth image, provided both backups exist:

```bash
sudo install -m 755 /usr/local/bin/j2_shutdown_display.pre-shared-image.bak /usr/local/bin/j2_shutdown_display
sudo install -m 644 /usr/share/plymouth/themes/j2-shutdown/shutdown.png.pre-shared-image.bak /usr/share/plymouth/themes/j2-shutdown/shutdown.png
```

Keep your own copies of custom PNGs if you need version-by-version rollback. Restore the helper **before** removing the custom Plymouth theme using `--restore`; otherwise the converted GTK helper will reference a missing image and may display only black. The updater requires an installed hybrid package and the Python GI/GdkPixbuf dependencies. An unrecognized helper layout is rejected rather than patched blindly.

## Troubleshooting

### Black Plymouth preview or existing daemon

Check the debug log and graphics device ownership:

```bash
sudo pgrep -a plymouthd
sudo plymouth --ping; echo "Ping status: $?"
sudo grep -Ei 'error|fail|drm|renderer|device|theme|script|master|denied|console|terminal|png' /tmp/j2-custom-debug.log | tail -150
sudo fuser -v /dev/dri/card*
cat /proc/cmdline
```

A ping status of 1 normally indicates no responding daemon. The original preview showed a black screen even with Labwc stopped; the corrected VT1 preview with the original kernel command line and custom configuration displayed the splash successfully. The individual contribution of each change was not isolated.

If the desktop fails to return after a preview, run from SSH:

```bash
sudo plymouth quit || true
sudo systemctl start display-manager
```

### Theme or display problems

```bash
cat /etc/j2-shutdown/plymouthd.conf
ls -lh /usr/share/plymouth/themes/j2-shutdown/
file /usr/share/plymouth/themes/j2-shutdown/shutdown.png
find /usr/lib -path '*plymouth*' -name '*.so'
systemctl cat rpi-display-backlight.service
ls -l /sys/class/backlight/
```

The original PNG is 600 x 230, RGB; custom artwork may have different dimensions. The theme uses the Plymouth script plugin and centers the image, scaling down when needed. The Pi backlight service can turn off compatible display backlights during actual shutdown; do not disable it without establishing that it is responsible. The observed libpng sRGB profile warning in the default-theme debug test was not by itself evidence of failure.

### Dependency check fails

```bash
systemctl list-dependencies --all --plain --no-pager poweroff.target | grep -i plymouth
```

The updated installer checks `poweroff.target`, not `systemd-poweroff.service`. If the vendor poweroff service is missing, investigate the package/service configuration rather than forcing shutdown ordering changes.

## Rollback

If shared artwork is enabled, first restore the original GTK helper as described in section 6. Then remove only the custom Plymouth configuration, keeping GTK shutdown active:

```bash
bash enable_j2_power_button.sh --restore
```

Restore the saved Labwc configuration separately (inspect the backup first; this restores the entire saved XML file, including any older unrelated settings):

```bash
bash enable_j2_power_button.sh --restore-gtk
sudo reboot
```

These commands do not uninstall dependencies or remove the GTK helper. The original Labwc backup is retained. The Plymouth restore removes the package's custom drop-in, theme files and shutdown-specific configuration, not the original boot theme.

## File layout

| Package file                 | Purpose                                                      |
| ---------------------------- | ------------------------------------------------------------ |
| `enable_j2_power_button.sh`  | Main installer, previews, status and rollback                |
| `update_shutdown_image.sh`   | Standalone shared-artwork converter and reusable PNG updater |
| `README.md`                  | Installation, testing, customization and rollback guide      |
| `install-gtk.sh`             | GTK helper and Labwc binding installer                       |
| `shutdown.conf`              | Shutdown-only theme selection                                |
| `90-j2-shutdown.conf`        | Systemd poweroff service override                            |
| `theme/j2-shutdown.plymouth` | Theme definition                                             |
| `theme/j2-shutdown.script`   | Image placement and scaling                                  |
| `theme/shutdown.png`         | Shared artwork source after running the updater              |
| `README.txt`                 | Original package quick reference                             |

Installed locations: `/usr/local/bin/j2_shutdown_display`, `/etc/xdg/labwc/rc.xml` and its `.bak` backup, `/etc/j2-shutdown/plymouthd.conf`, `/etc/systemd/system/plymouth-poweroff.service.d/90-j2-shutdown.conf`, and `/usr/share/plymouth/themes/j2-shutdown/`.

## Validation status

- Single-press graceful shutdown and GTK splash: previously reported working.
- Custom Plymouth splash: visually confirmed on the Pi using the corrected manual preview.
- Original boot theme: confirmed as `pix` during diagnostics.
- Updated ZIP installation and full GTK-to-Plymouth handoff during actual poweroff: still require hardware verification. The vendor shutdown ordering is unchanged; a successful standalone preview does not guarantee a seamless real shutdown.

- Shared-image updater: documented from the supplied script; its GTK rendering and repeated image updates still require testing on the Raspberry Pi.
