# Palemu

Run several Android phones side by side on your Linux PC, each with its own Google account.
Made for playing mobile games on a desktop: every device is a real Android system, running in
a container on top of [Waydroid](https://waydro.id), with your graphics card doing the drawing.

- **One device per account**: each has its own apps, Google sign-in, settings and window
- **Google Play** on every device (Waydroid's official Android 13)
- **Fast graphics** on AMD, Intel and NVIDIA (proprietary driver)
- **Made for games**: keys and mouse mapped onto the touchscreen (WASD sticks, mouse aiming),
  portrait phone screens, pinch zoom with Ctrl+scroll or the toolbar, a portrait/landscape button
- **Clone** a device for another account: the copy starts signed out, as a new phone. Make
  several devices or clones in one step
- **Input sync**: play one device and the others copy it, for the same game on several accounts
- **Macros**: record taps and keys once, then play them back, once, several times or on a loop
- **Voice typing**: hold the mic button, speak, and what you said is typed into the game's chat.
  Speech becomes text on your PC, offline
- **Shared folder**: one folder on the PC that every device shows in its storage, to move files
  in and out
- **Safe by design**: Android can't reach your files (but the one folder you share with it), your
  disks, your home network or the programs on your PC. It reaches the internet only, unless you let
  a device **cast to TVs**: then it finds the Chromecasts and Google TVs on your network and can
  reach those, only to cast (it needs Google Play)

## Install

On **Ubuntu 24.04, 25.10 or 26.04** (and flavours such as Kubuntu, Linux Mint and Pop!_OS built
on them) or **Arch Linux / CachyOS** (and EndeavourOS, Manjaro), paste this into a terminal:

```bash
wget -qO- https://palemu.com/install.sh | sh
```

(`curl -sSfL https://palemu.com/install.sh | sh` does the same.) It fetches the newest release,
checks that the download is the file it should be, and runs its setup, which shows what it will
do and asks before it changes anything.

Or download a release from the [releases page](https://github.com/lootmancerstudios/palemu/releases),
unpack it, and in its folder run:

```bash
sh scripts/setup.sh
```

Run it as yourself, not with sudo: it asks for your password once. It installs what Palemu needs,
sets up Android (about 1 GB to download), creates your first device, starts it and tells you
whether Android runs on this computer. Running it again is safe. To see what it would do without
changing anything:

```bash
wget -qO- https://palemu.com/install.sh | sh -s -- --check    # or: sh scripts/setup.sh --check
```

Setup never removes a package, and never installs or changes a kernel, a graphics driver or the
boot loader. With an NVIDIA card, Android's graphics need Linux 6.19 or newer: on an older kernel
devices draw on the CPU (slower), and setup says how to get the newer one. Ubuntu 26.04 comes with
a new enough kernel, and so does Ubuntu 24.04 once its updates are in. On a 24.04 still on its
first kernel, `sh scripts/setup.sh --with-kernel` installs Ubuntu's own newer kernel beside yours,
once it has checked that NVIDIA's driver exists for it. Ubuntu 25.10 has no kernel new enough.

### Updating

When a new version is out, the app says so at the top of its window: **Update…** opens a terminal
that installs it the same way, asking for your password there. Devices that are running
keep running, and get what's new once you restart them. From a terminal:

```bash
palemu update            # install the newest version, if there is a newer one
palemu update --check    # only say whether there is
```

To know, Palemu asks GitHub for its list of releases, at most once a day: that request carries
nothing but Palemu's version (and, as any connection does, your address). To stop it:
`palemu update --notify off`, or untick **Notify me of new versions** in the app's menu.

## Using it

Open **Palemu** from your app grid, or from a terminal:

```bash
palemu list              # your devices
palemu start 1           # start device 1 and open its window
palemu stop 1
```

The toolbar on the right of each window has settings, restart, volume, **zoom in / out**,
**portrait / landscape**, screenshot, install APK and fullscreen, and Back / Home / Recents at
the bottom. **Ctrl + mouse wheel** pinches to zoom in games.

### A device per account

Sign in to Google on one device, then create the next one from the app (*New device*), or clone
a device from its menu. A clone starts signed out with a new device identity: sign in to it with
the other account. Never sign the same account in on two devices.

A new device is a portrait phone (a Pixel 7, 720 x 1600), as the first one setup makes; the
toolbar's **portrait / landscape** button turns it for landscape games, and *Display* in its
settings sets another size.

Both dialogs have **How many**, to make several in one go: they are named after the name given,
*Farm 1*, *Farm 2* and so on, and made one after another. A clone is quick where the disk can share
the copy's data with the original (btrfs, XFS); elsewhere each one is a full copy.

```bash
palemu create --name Farm --count 4           # Farm 1 to Farm 4
palemu clone 1 --name Alt --count 3           # three copies of device 1, each signed out
```

A new device runs **Android 13**, Waydroid's own image, unless you pick **Android 16** or **17**,
community builds of newer LineageOS for Waydroid: worth it for an app that needs a newer Android.
Those three are the ones that fully work, and the only ones the app offers.

14 and 15 are experimental, picked only with `palemu create --android 14` (or 15): on them text
copied on the PC can't be pasted in Android. Android 11 is no longer offered for new devices; a
device made with it keeps running.

**Root** (Magisk) and a **writable system** are switches on *System* in a device's settings. Turning
one on asks for your password; turning it off doesn't. On the command line: `sudo palemu config 1
set root true`.

### Game controls

Press the **gamepad button** on the toolbar to put controls on the game: pick *Tap*, *Stick*, *Aim*,
*Fire*, *Swipe*, *Repeat*, *Walk*, *Macro*, *Skill*, *Skill cancel* or *Move* from the palette, drag
it where the game's button is, and press the key or mouse button for it. *Save* (or Enter) keeps
them for that game; every device uses them.

- **Tap**: a finger on that spot while the key is held
- **Stick**: four keys (WASD to start with) push a finger round a joystick; the wheel resizes it
- **Aim**: hold the right mouse button (or press a key to switch it on and off) and the mouse
  looks round; the pointer stays put. Esc lets go
- **Fire**: a tap that only works while aiming, the left mouse button to start with
- **Swipe** and **Repeat**: one drag, or taps over and over while the key is held
- **Walk**: keys that move the device's [location](#location) rather than a finger
- **Macro**: a key, mouse button or pad button that plays one of the game's [macros](#macros). The
  wheel picks which; press it to start and again to stop, or (T in the editor) have it play over
  and over while held
- **Skill**: for skills that are aimed by dragging their button (MOBAs and the like). Put it on
  the skill's button and drag its cross onto your hero: while the key is held the skill points
  where the mouse pointer is from the hero, and letting go casts it. T in the editor makes it cast
  at once instead, towards the pointer. The wheel sets how far the button is dragged; on the
  cross, how far from the hero the pointer is at the skill's full range
- **Skill cancel**: put it on the game's cancel button. While a skill is held its key calls the
  skill off; at any other time the key is the game's as usual
- **Move**: put it on the game's joystick, and its cross on your hero (skills share the cross).
  While the right mouse button is held the hero walks towards the pointer; with T in the editor
  one click starts it walking after the pointer and the next stops it

**Gamepads** work on the same controls: bind a pad button like a key (select a control in the
editor and press it). A profile's stick follows the left stick and its aim area the right one, and
a skill on a pad button is aimed with the right one; lean another stick while one is selected to
change that. Only the device window in front reads the pad.

F12 switches the controls off and on, for typing; they also step aside while Android's own
keyboard is up.

```bash
palemu controls list                          # games with controls
palemu controls export com.some.game game.json
palemu controls import game.json com.some.game
```

### Macros

The **record button** on the toolbar opens the device's **Macros** window. Press **Record**, play,
then **Stop**: the new macro is listed, named after the date and time, ready to be renamed. Each
macro has **play/stop**, **edit** and **delete**; edit sets its name, a shortcut (F1–F10 in the
game window), whether it plays once, several times or until stopped, the pause between runs and
its speed, from half to eight times as fast as it was recorded. Played fast, each tap still lasts
long enough for the game to see it. Played on a device in an input sync group, a macro plays on
every device in it.

Each macro is a plain text file, so its timings can be made exact in any text editor (**Edit →
Steps**, or `palemu macros edit`). Save it and it plays as written; your notes (after a `#`) and the
way you wrote the steps stay when you change its settings in the window:

```text
name      Daily rewards
repeat    3            # how many times; 0 = until stopped
pause     1.5          # seconds between runs

0.000     down  p      50.000%   80.000%
0.090     up    p
+0.300    key   A      down       # + : after the step before
+0.080    key   A      up
2.000     tap   25%    40%
3.000     swipe 50% 80%  50% 20%  0.3
```

```bash
palemu macros list
palemu macros play "Daily rewards" 3 --loop    # on device 3, until stopped
palemu macros edit "Daily rewards"             # in $EDITOR
```

### AI agents (MCP)

`palemu mcp` is a [Model Context Protocol](https://modelcontextprotocol.io) server: an AI agent
with an MCP client can look at a device's screen, tap, swipe, type and open apps, and use Palemu's
own features: record a macro of what it did (so the task repeats without it), write macros, set
up game controls, sync groups and a virtual location. It comes with Palemu; there is nothing else
to install. The AI app has to run on the same PC.

1. **Allow agents on a device.** Nothing is open to agents until you allow it, per device: **Let
   AI agents use this device** in its settings, or `palemu config 2 set agent on`.
2. **Connect your AI app.**
   - **Claude Code:** `claude mcp add palemu --scope user -- palemu mcp`, then `claude mcp list`
     shows it connected.
   - **Claude Desktop:** Settings › Developer › Edit Config, add the block below, save and restart
     it. (Claude Desktop has no official Linux version; on Linux, Claude Code is the easy way.)
   - **Cursor, Windsurf, Zed and other MCP apps:** the same block in their MCP settings:

     ```json
     { "mcpServers": { "palemu": { "command": "palemu", "args": ["mcp"] } } }
     ```
3. **Open the device's window and ask**, in plain words: "take a screenshot of device 2", "collect
   the daily rewards and record it as a macro". The app reads the list of tools Palemu offers and
   picks the ones it needs.

To give an agent less, change the command the app runs:

```bash
palemu mcp                     # every device that allows it
palemu mcp --devices 2,3       # only these
palemu mcp --read-only         # screenshots and reading, no taps or changes
```

Agents never get a shell, can't delete devices, remove apps or change root settings, and act only
while the device's window is open, through the same touches and keys you'd use. Android never sees
the channel they use.

Tools: `list_devices`, `start_device`, `stop_device`, `get_settings`, `set_setting`, `screenshot`,
`ui_tree`, `current_app`, `wait_for`, `tap`, `long_press`, `double_tap`, `swipe`, `pinch`,
`type_text`, `press_key`, `list_apps`, `launch_app`, `install_apk`, `logcat`, `list_macros`,
`get_macro`, `save_macro`, `play_macro`, `stop_macro`, `record_macro_start`, `record_macro_stop`,
`get_controls`, `set_controls`, `get_location`, `list_places`, `set_location`, `travel_to`,
`stop_location`, `get_sync`, `set_sync`. More, with example requests:
[palemu.com/ai-agents](https://palemu.com/ai-agents).

### Input sync

Play one device and the others copy it: taps, drags, keys, game controls and zoom land on the same
spot of each screen, whatever its size. Press the **two-screens button** on each window's toolbar
to join, or:

```bash
palemu sync 1 2 3      # these devices copy the window in front
palemu sync off
```

The window you're using leads; click another one and it leads instead.

### Performance

- **Eco mode** (on by default): a device whose window isn't the one in front gets a smaller share
  of the CPU, so the one you're playing stays smooth; games in the background keep running. It's
  back at full speed when you click it, and stays there while a macro plays or it's in an input
  sync group. Turn it off per device: *Run slower in the background* in its settings.
- **Presets**: *Low*, *Balanced* and *High* set a device's CPU cores and memory, sized to your PC
  (`palemu config 2 set performance balanced`); changing a limit by hand makes it *Custom*.
- **FPS counter**: *Show frames per second* in a device's settings puts a counter on its picture.
- **Sound**: a device can be silent while its window isn't the one in front, or always: *Sound* in
  its settings, or `palemu config 2 set mute background` (`on`, `off`). It is muted on the PC, so
  Android's own volume stays as you set it, and each device has its own entry (*Palemu 2*) in your
  sound mixer. A device that was running while Palemu was updated needs a restart first.

### Recording the screen

The **video camera** button on the toolbar records the device's screen with its sound until you
press it again (or `palemu record 2` to start and stop). Recordings go to
`~/Videos/Palemu/<device>/`. It needs `ffmpeg`, which setup installs.

### Voice typing

Click a text box in Android (a game's chat, a search box), then hold the **mic** button on the
window's toolbar and speak. Your words show on the screen as you go; let go, and they're typed into
the text box. Drag off the button before letting go, or press Esc, and nothing is typed.

Speech becomes text on your PC with [Moonshine](https://github.com/moonshine-ai/moonshine), run by
[transcribe.cpp](https://github.com/handy-computer/transcribe.cpp) (both MIT): nothing you say
leaves the PC, and nothing is kept. They're a one-time download of about 320 MB, kept apart from
Palemu so updates don't download them again. The first press of the mic button opens *Voice
typing*, where you download them, pick a microphone and try it out (also in the main window's menu),
or:

```bash
palemu voice setup           # the accurate model (Moonshine Medium); "setup small" for older PCs
palemu voice                 # what's set up and chosen
palemu voice remove          # delete the download
palemu type 2 "gg, rally at the gate" --enter    # type text without speaking; --enter goes last or first
```

- **Look**: how the screen shows it's listening, for every device: a **capsule** with a waveform
  of your voice, a glowing **orb** with captions, or an **edge glow** along the bottom with large
  captions (`palemu voice look orb`). It's on each device's settings too (the cog, *Voice typing*).
- **Press Enter after typing** sends a chat message straight away; **Type on devices in input
  sync** gives the devices copying this one the same text.
- The text is typed as key presses: neither your PC's clipboard nor Android's is touched. It
  types English letters, digits and punctuation (é is typed as e). On Android 13, with no text box
  open, nothing is typed and the window says so.
- English only. It isn't available in fullscreen, where the toolbar is hidden.

### Location

The **location pin** on the toolbar opens a map of where the device is. Search for a place (or
type `LAT, LON`), click the map to **Jump here** or **Go here**, or add points to a **route** that
stops at the end, starts again, or goes back and forth. The device walks, jogs, bikes or drives
there at the speed you pick, turning and speeding up the way a person or car does; *Natural
movement* adds the small wander of speed, heading and GPS a real phone shows. Steer it by hand
with the window's joystick, or put a **Walk** control in a game's controls (arrow keys, Shift to
run, or a pad's stick).

**Star** a place to keep it (the star by *Position*, in a search result, or *Save this place…*
on the map's menu): saved places are listed in the window with **Jump** and **Go**, shown as stars
on the map, shared by all your devices, and usable by name on the command line. A place's **⋮**
menu makes it the **home**: where a device that has never been anywhere starts when its location
is switched on (a device that has been somewhere comes back where it was). While the device
travels, the window shows how far and how long is left; a route shows its length and time before
you start it, and the map's menu how far the place clicked is.

```bash
palemu location 2 set 40.758,-73.9855
palemu location 2 go 40.7614,-73.9776 --speed jog
palemu location 2            # where it is, what it's doing, how long is left
palemu location 2 save Home  # keep where it is; then: palemu location 2 go Home
palemu location 2 places     # the saved places (forget NAME removes one)
palemu location 2 home Home  # new devices start there
palemu location 2 off
```

**Use my location** puts the device in the town your internet connection comes from, as a
starting point (it asks ipinfo.io, only when you press it; behind a VPN that is the VPN's end).

It uses Android's own test location provider, so apps see a **mock location**: Palemu doesn't
hide that, and games that refuse mock locations will refuse it. The map is OpenStreetMap's (it
needs `libshumate`, which setup installs); searches go to OpenStreetMap too.

### Shared folder

**Palemu** in your home folder shows up in every device, in Android's storage, as the folder **PC**:
put a file in on the PC and it is there in Android, save one there from Android and it is on the PC,
yours to open. Because every device sees the same folder, it also carries files from one device to
another. Files put in show up in Android's galleries and file pickers a moment later.

A device's settings (*General → Shared folder*) switch it off for that device, or point it at
another folder; the change applies while the device runs. After Android's storage restarts (it
does now and then) the folder is back within a minute.

```bash
palemu config 2 set shared_folder off
palemu config 2 set shared_folder ~/Documents/Android    # another folder, for this device
palemu config 2 set shared_folder on                     # ~/Palemu again
```

- Android's apps can read and change everything in the folder, so the home folder itself, hidden
  folders and Palemu's own can't be shared.
- The folder has to be on an ordinary disk (ext4, btrfs, XFS and the like): network and encrypted
  folders can't be shared this way. `palemu config ID` then says so, as the settings do.
- A file changed or replaced on the PC under the same name is read in Android as it is now, and
  shows its new size a few seconds later (if an Android app has it open just then, some time after
  that app closes it: up to a few minutes). For this Android 13 and later read the folder's files
  from the disk each time instead of keeping them in memory, so reading one over and over is
  slower than elsewhere in their storage.
- On Android 11 the file is still its old self for those few seconds (old, or cut short), and an
  app that has it open goes on seeing the old one until it closes it.

### Moving or backing up a device

Save a device to one file, with its apps, their data and sign-ins, its settings, and your game
controls and macros for its apps, then make a device from it later or on another PC:

```bash
palemu export 2                    # ~/Farm.palemu
palemu import Farm.palemu --copy   # a new phone: same apps and data, sign in to Google once
palemu import Farm.palemu --restore  # the same phone, still signed in
```

Or **Export to a file…** in a device's menu and **Import a device…** in the main menu. Use a
copy to play on two PCs at once; a restore is the same phone, so don't run it while the original
runs. The file doesn't hold Android itself (the importing PC downloads it if it lacks that
version), but it does hold the device's sign-ins: keep it as private as an unlocked phone.

### Look

```bash
palemu wallpaper 1 ~/Pictures/my-wallpaper.jpg    # a device's default wallpaper (JPEG or PNG)
palemu config 1 set wheel_zoom wheel               # zoom with the wheel alone, no Ctrl
```

## If something is off

```bash
palemu doctor      # what Palemu needs of this computer, and what is missing
palemu selftest    # start a device and see that Android draws its screen
palemu report      # one file to send with a question: versions, graphics, logs
```

The app has these too: *Check this computer* and *Save a problem report* in Palemu's menu. The
report leaves out your name and the computer's; it can name apps that were opened.

**Google says the device isn't certified,** or the Play Store won't sign in: open *Google
registration* in the device's menu, copy its number to the page it opens, and restart the device
a few minutes later. On the command line, `palemu gsf-id 1` prints the number.

Problems and questions go to the [issues](https://github.com/lootmancerstudios/palemu/issues), with
that file attached. Releases are marked pre-release for now: Palemu is young, and has been run on
few computers. To work on Palemu, see [CONTRIBUTING.md](CONTRIBUTING.md); to report a security
problem privately, [SECURITY.md](SECURITY.md).

## Uninstall

```bash
sudo /usr/lib/palemu/uninstall.sh            # keeps your devices
sudo /usr/lib/palemu/uninstall.sh --purge    # removes them too
```

## License

GPL-3.0-or-later: see [LICENSE](LICENSE) and [NOTICE](NOTICE).
