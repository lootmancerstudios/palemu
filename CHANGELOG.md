# Changelog

## Unreleased

**Devices**
- A device whose settings file is damaged (after a power cut, say) no longer hides the other
  devices or keeps Palemu from starting. `palemu doctor` names it. Settings are now written so
  that a power cut can't empty them.
- Deleting a device that was cut short is finished at the next start, and a device that won't stop
  isn't deleted.
- When another DNS server on the PC (Pi-hole, AdGuard Home) holds port 53, starting a device says
  so and what to do. Before, it started without a network.
- Interrupted or damaged downloads of Android recover by themselves.
- Importing a device file that is incomplete is refused, instead of making a broken device.
- Updating Palemu while a device starts up no longer skips the last steps of its setup.
- Cast finds TVs on a network that is joined after Palemu started (Wi-Fi, a dock).
- *Run slower in the background* no longer raises the limit of a device with less than one CPU.

**The device's window**
- A toolbar button that fails says why, and the other buttons keep working.
- Screen recordings are no longer cut short when the sound stops early. When Android restarts or
  stops, what was recorded is saved, and you are told.
- Dragging off a toolbar or title bar button before letting go cancels it, the microphone's too.
- Stopping a macro no longer leaves fingers or keys held on the devices in its sync group.
- The title bar, the toolbar and what is drawn over the picture are sharp on HiDPI screens.
- The automatic size fits monitors that are rotated or scaled by a fraction. Windows there may
  open at another size than before.
- Game controls are saved to the app the editor was opened on, also when another app came to the
  front meanwhile.
- Texts typed shortly after each other no longer mix.

**The app**
- **Root** and **Writable system** can be turned on in a device's settings: Palemu asks for your
  password. Before, saving them failed.
- The settings, new device and clone windows stay open until it worked. An error shows in them,
  and what you filled in is kept.
- Settings saves only what you changed, so it no longer undoes what the toolbar changed meanwhile.
- The Location window shows its side panel (search, saved places, speed) when it opens, and its
  switches go back when the device isn't running.
- Changing a macro's settings keeps your notes in its file and the way you wrote its steps.
- After an update, the settings window no longer offers the version that is already installed.
- In a narrow window the list keeps to the name and the state. New devices take their place by
  number, long messages can be read to the end, and names with `&` or `<` show as written.
- *About* opens without a pause.

**Command line and `palemu mcp`**
- `palemu logcat | grep …` shows lines as they come.
- `palemu type 2 "-x"` types text that starts with a dash.
- A file that can't be read or written gives an error in one line.
- `palemu mcp` keeps working after Palemu's service restarts. A repeat count given to `play_macro`
  applies to that one time and leaves your macro as it is, and `wait_for` keeps looking while the
  screen changes.

## 0.7.20

**When something goes wrong**
- A device that stops by itself, keeps rebooting, gets stuck starting up or loses its window says
  so in a dialog that stays, with buttons to start it again and to save a report. Before, the
  window just closed, or a short notification came and went.
- A device that doesn't start says why, also when it was started from the app menu, where nothing
  showed at all. `palemu start` prints the reason too.
- *Check this computer* in Palemu's menu shows what `palemu doctor` finds, what needs fixing first.
  If your firewall blocks devices, its **Allow…** button lets them through, also after
  "Don't Ask Again".
- *Save a problem report…* in Palemu's menu writes the file `palemu report` does, and shows where
  it is.
- *Google registration…* in a device's menu shows the number to register when Google says the
  device isn't certified, and opens Google's page for it.

## 0.7.19

**Fixes**
- Input sync: switching windows while holding a control (WASD, aiming, a drag) no longer leaves
  that finger down on the other devices.
- Eco mode: a device that joins a sync group while in the background gets full speed at once.
- Esc stops a playing macro in fullscreen too, and works in the controls editor there. Before, it
  left fullscreen and the macro went on.
- Restart and Portrait / landscape on the toolbar ask first: both close Android's open apps.
- Voice typing says so when the text couldn't be typed, instead of "Typed", and no longer stays on
  "Typing…" when something went wrong.
- Updating Palemu on Arch works with system updates waiting, and with packages held back
  (`IgnorePkg`). On any system it needs 1 GB free instead of 6, and on Ubuntu another program's
  broken repository doesn't stop it.
- The update prompt said running devices would stop. They keep running, and use the new version
  once restarted.
- Cloning checks first that the disk has room for the copy, and keeps 2 GB free.
- `palemu doctor` says to restart the computer when Linux was updated since it started, instead of
  listing missing modules.
- The firewall prompt calls Palemu by its name.

## 0.7.18

**Fixes**
- Ctrl+V, Ctrl+C and Ctrl+X work in the text boxes of games that swallow them, such as Last Z's
  chat. While Android's on-screen keyboard is up, they reach Android as its own Paste, Copy and Cut
  keys, which a text box handles before the game does. Terminal apps still get the plain keys.

## 0.7.17

**Fixes**
- The "Saved" notice on a device's picture goes away after a few seconds again. Stopping a
  recording from the Macros window left it there until the next recording or playback.

## 0.7.16

**New**
- Voice typing: hold the mic button on a device window's toolbar, speak, and let go: what you said
  is typed into Android's text box in focus. Speech is turned into text on the PC, offline, with
  Moonshine run by transcribe.cpp: a one-time download (about 320 MB) from the new *Voice typing*
  window or `palemu voice setup`, kept apart from Palemu. Drag off the button or press Esc to
  cancel. While you speak, your words show over the game, in the look you pick: a capsule with a
  waveform of your voice, a glowing orb, or an edge glow with large captions. Options: look,
  microphone, model (Medium or Small), press Enter after typing, type on the devices in input sync.
  Also on each device's settings, under Voice typing.
- `palemu type <device> TEXT` types text into a running device's text box in focus.

## 0.7.15

**Fixes**
- In a QEMU virtual machine (GNOME Boxes, virt-manager) without 3D, Android draws on the CPU.
  Before, Palemu picked the machine's virtual graphics card, on which Android showed nothing.
  With 3D turned on, the card is still used.
- On systems with AppArmor (Ubuntu), the system log no longer fills with "ALLOWED" lines for
  signals between a device's own processes. Nothing was blocked; Palemu now loads Waydroid's app
  and adb profiles under its own names, as it already did the container's.
- A slow first start (Android drawing on the CPU in a small virtual machine) gets 10 minutes to
  finish booting instead of 3 before the steps that follow it are left for the next start, and
  the log says when that happens.

## 0.7.14

**Setup**
- Checking before installing (`setup.sh --check`, or the check command on palemu.com) is now a
  short report with a result at the end: **Ready**, **Ready, with things to know** (the lines
  marked `!`), or **Not ready** with what stops it. Before, it listed every step of an install
  under the install's own headings, and read as if it were installing.
- The commands an install would run are no longer listed in a check; add `--verbose` to see them.

## 0.7.13

**Fixes**
- Dragging with the left button scrolls web pages: in the built-in browser and in the pages apps
  show inside themselves (sign-in pages, a game's login or shop). Before, only the wheel scrolled
  them, while Chrome and games were fine.
- The left button is now a finger on Android, as on a phone: a click taps, holding it presses
  long and a drag swipes. Before, Android got a mouse click marked as a touch, which its older
  web view took for selecting text. The right button, the wheel, game controls and input sync
  work as before.
- In a VMware or VirtualBox virtual machine, Android draws on the CPU, as setup says it will.
  Before, Palemu picked the machine's virtual graphics adapter, on which Android shows nothing.
- If AppArmor refuses Palemu's profile, a device starts under Waydroid's own instead of not
  starting.

**Setup (Ubuntu)**
- Setup waits when Ubuntu's own update check is using apt's package lists (it runs for a few
  minutes after the computer starts) instead of stopping there.
- Ctrl-C ends setup completely: the progress dots stop, and so does what kept your password
  from being asked again.
- apt keeps a config file you changed without asking; the question couldn't be seen and looked
  like a hang.
- `pkexec` is installed with the rest: the app asks for your password through it.
- The list before "Go ahead?" also names the services setup starts, the kernel module it loads
  at startup and the lxc network bridge it keeps off.

## 0.7.12

**Cast to TVs**
- A device can cast to the Chromecasts and Google TVs on your home network: turn on **Cast to TVs**
  in its settings (or `palemu config ID set cast on`). It's off for every device until you turn it
  on, and takes effect while the device runs.
- With it on, the device finds the Cast devices on your network and can reach only those, only on
  Cast's ports. The router, NAS, printers and everything else on the network stay out of reach, and
  devices with it off see nothing. Palemu asks the network for Cast devices itself; nothing a device
  sends goes out to the home network.
- Apps that cast (YouTube, Netflix, Spotify) need Google Play on the device. Casting files stored on
  the device to a TV doesn't work, since the TV would have to reach the device.
- The setting stays with the PC: it isn't carried in an exported device file.

## 0.7.11

**Security**
- Importing a device file can no longer change anything outside the new device: a file that made a
  link and then a folder at the same path could give the folder's permissions to whatever the link
  pointed at. What a file unpacks to is also limited, so a small file can't fill the disk.
- Exporting and cloning read a device's data without following links, so a folder swapped for a
  link while the copy runs is skipped instead of followed. Clones keep sharing data on filesystems
  that can (Btrfs, XFS).
- A running device's screen and sound connections are reachable by root only, not by other
  accounts on the PC.
- Setup adds Waydroid's signing key only when the download holds that key and no other.

**Network**
- Devices reach the internet only: no longer your home network (router, NAS, printers), a VPN's or
  Tailscale's network, or ports containers publish on the PC. Casting to a TV and playing over the
  home network from a device don't work.
- Starting a device puts the firewall rules back in one step, never leaving a gap; if they can't
  be put in place, the device doesn't start.

**Fixes**
- Game controls, macros and input sync land where they were placed on a turned device (a portrait
  phone running a landscape game). Before, touches on one side ended up at the screen's edge.
- ARM apps see as many cores as the device was given.
- A restart during a copied device's first start still gives it its own identity, and Android
  restarting itself no longer starts the device twice.
- Exporting over an earlier file keeps that file until the new one is complete, and the app asks
  before stopping a running device to export it (`palemu export --stop` from scripts).
- Stopping a recording on a paused device keeps its last part, and a recording that can't be put
  together (a full disk) keeps what was recorded.
- **Restart Palemu** appears once the update has finished, and checking for updates offline says
  so instead of "up to date".
- Unfinished Android downloads are cleaned up; Android's notifications show as plain text, at most
  20 new ones a minute per device.

## 0.7.10

**Updating**
- Updating (the Update button, or `palemu update`) leaves your devices alone: setup no longer
  starts a device at the end to try Android, as it does on a first install.
- Once the update is installed, the main window's bar says so and offers **Restart Palemu**, which
  reopens the window on the new version. Before, the window went on saying the update was out.
  It notices an update made from a terminal too, when you come back to it.
- The update that installs this version still starts a device once, as the version before it
  asks for that; updates from this version on don't.

## 0.7.9

**Fixes**
- Opening a device's About page asks GitHub again when the last answer is more than an hour old.
  Before, it showed the answer from as long as a day ago as "Palemu is up to date", missing a
  release made since. The main window's bar still looks at most once a day.

## 0.7.8

**Setup**
- A kernel without Android's binder driver is found while setup looks at the computer, before
  anything is installed: Arch's linux-lts (Arch's linux and linux-zen and CachyOS's kernels have
  it), or an Ubuntu kernel Ubuntu has no extra modules for (one not made by Ubuntu, or one that
  updates replaced before a restart). Before, setup installed everything first and then stopped.
- A laptop whose built-in graphics show the screen beside an NVIDIA card is judged the way Palemu
  itself judges it: Android draws with the built-in graphics, so setup no longer says it will
  draw on the CPU, offers a newer kernel, or stops when NVIDIA's driver isn't loaded.
- Ubuntu 25.10 is past its support: setup says so and goes on while Ubuntu still has its
  packages. When they are gone and the package lists can't be refreshed, it says to upgrade to
  26.04.

## 0.7.7

**Updates**
- A device's settings (the ⚙ on its toolbar) end in an **About** page: Palemu's version, its About
  dialog, whether a newer version is out with **Update…** or **Check Now**, and the switch for
  looking once a day. A dot on the page's entry says an update is waiting, so it can be found
  without the main window.

**Fixes**
- A device being exported or imported shows as busy in the main window, instead of offering Start.
- Names and errors with "&" or "<" in them show as written in the Macros and Location windows.
- Android's list of packages is looked at before it is opened, like the other files Android
  writes that the daemon reads: something other than a file there can no longer hold the daemon
  up. A reboot reason dated in the future no longer counts as a fresh one.
- Deleting a macro asks with **Cancel** as the default answer.

**Project**
- Code written several times over in the daemon, the app and the device window now lives in one
  place each; a file Palemu writes for the user alone is never readable by others while it is
  written.
- Tests for who may act on whose devices, Android's reboots, reading stock Waydroid's data,
  deleting a device's files and the fixes to Android's system files, and tests that couldn't fail
  now check what they say.

## 0.7.6

**Systems**
- Ubuntu 25.10 and 26.04 are supported, along with 24.04, and so are flavours built on them (by
  the Ubuntu they name). Setup takes Waydroid's packages for the Ubuntu it runs on, and moves
  Waydroid's repository along after an upgrade from an earlier Ubuntu.
- With NVIDIA, Ubuntu 26.04's own kernel is new enough for Android's graphics; on 25.10 Android
  draws on the CPU.

**Updates**
- Palemu says when a new version is out: a bar at the top of the app's window, whose **Update…**
  opens a terminal that installs it the same way as the first time. `palemu update` does the same
  from a terminal, `palemu update --check` only looks, and `palemu doctor` mentions it. To know,
  Palemu asks GitHub for its list of releases at most once a day; `palemu update --notify off`
  (or the app's menu) stops that.

**Devices**
- The performance presets follow the new memory default: **Balanced** gives a device what a new
  one gets (half the PC's memory, up to 6 GB), and **High** up to 8 GB.

**Fixes**
- Right after a device starts, Android's media index may not answer yet, so the first look at the
  shared folder could fail. It is now tried again a few seconds later.

**Project**
- CONTRIBUTING.md (how to report a problem and work on the code) and SECURITY.md (how to report a
  vulnerability privately).

## 0.7.5

**Devices**
- A new device may use half the PC's memory, up to 6 GB (4 GB before). A game can take 2 GB or
  more by itself, and past the limit Android's memory goes to swap, where the game stutters. On a
  PC with 8 GB a device still gets 4 GB. Devices made before keep their limit; raise it in the
  device's settings or with `palemu config ID set memory 6G`.

## 0.7.4

**Android versions**
- Android 17 joins 13 and 16 in the app's list: its setup finishes, adb works after it, and text
  copied on the PC can be pasted in it (Google's sign-in included), and Android's copies reach the PC.

**Fixes**
- Android sees a battery: full, on mains power, in place of none. Its status bar showed an unknown
  battery, and Android 17's setup stopped at "Low battery". The PC's own battery and chargers stay
  hidden from Android.
- Android 17 switches USB debugging on after each boot, as the other versions ship it: without it
  adb stopped working once setup was done.

## 0.7.3

**Android versions**
- The app offers the Android versions that fully work: 13 (recommended, Waydroid's own) and 16.
  14, 15 and 17 are experimental and picked only with `palemu create --android`: on 14 and 15 text
  copied on the PC can't be pasted in Android, and Android 17's setup stops at a low battery warning.
- Android 11 is no longer offered for new devices. Devices made with it keep running, and can still
  be cloned, exported and imported.

## 0.7.2

**Devices**
- A new device is a portrait phone, a Google Pixel 7 at 720 x 1600, like the first device setup
  makes, whatever its Android version. Before, one made in the app or with `palemu create` was a
  1280 x 720 landscape tablet with Waydroid's generic model. Devices made before keep their size;
  the toolbar's portrait / landscape button turns any of them.
- Where an Android version is picked, 13 is marked recommended, and 14 and 16 community builds
  (15 and 17 stay experimental). Picking a community build says what that means: not Waydroid's
  own image, newer and less tried, and on 14 and 15 text copied on the PC can't be pasted.

**Fixes**
- On Hyprland, an Android 11 device in a window larger than its picture (tiled or maximized) showed
  the desktop through the window's bottom part. Its picture now sits at the window's top-left, with
  black over the rest.
- Copying text in Android that the PC had copied earlier now reaches the PC. Before, it was taken
  for Android echoing the PC's clipboard back and dropped.
- A copy in Android whose text never arrives no longer leaves the PC's clipboard waiting on it: after
  two seconds the copy goes ahead without the text, and a newer copy replaces it at once.
- Making the PC's text Android's own copy now goes through Android's clipboard service directly,
  from a short-lived helper running as Android's shell user. The copied text is never put on a
  command line, where other programs on the PC could read it.

## 0.7.1

**Clipboard**
- Text copied on the PC can be pasted into web pages in Android: Google's sign-in, browsers and
  apps' web views. Waydroid's Android hands the PC's text to an app that asks, but never tells
  apps the clipboard changed, and web pages go by that: they showed no Paste, or pasted what they
  had copied themselves. Now the PC's text is made Android's own copy when it reaches Android, the
  way a copy on a phone is. Android 13 shows its "copied" preview for it, as for any copy. On
  Android 11, 13 and 16; the Android 14 and 15 images don't take the PC's clipboard at all.
- Text copied in Android can be pasted in Android again. Before, while Android's own copy was on
  the clipboard, apps were told the clipboard was empty.

## 0.7.0

**Setup**
- At the end, setup starts the first device and says whether Android runs on this computer: it
  asks Android for a picture of its screen and looks whether anything was drawn. A graphics driver
  that doesn't work with Palemu shows up there, in plain words, instead of later. `palemu selftest`
  does the same at any time.
- Setup is quiet: what the package manager prints goes to `~/.cache/palemu/setup.log`, a failed
  step shows the log's last lines, and the password is asked for once. `--verbose` shows it all.
- `palemu report` writes one file to send when something is off: versions, graphics cards and
  drivers, devices' settings, the host check and the last lines of the logs, without the user's
  name or the computer's. The About dialog's troubleshooting page saves the same file.
- `palemu doctor` ends with what it found in plain words, and a kernel before 6.19 is a fault only
  where it matters (NVIDIA): on Ubuntu 24.04's first kernel with an AMD or Intel card it used to
  show a fault where nothing was missing.
- A one-line installer (`scripts/web-install.sh`, made into `dist/install.sh` for a release)
  fetches a release, checks its checksum and runs its setup.

## 0.6.2

**Setup**
- Ubuntu: setup no longer installs what its packages merely recommend. Mesa's video decoding
  drivers came in that way, and took the rest of Mesa (the AMD and Intel graphics drivers) and
  libdrm to their newer version on a system with updates waiting. About a third fewer packages
  are installed.
- Ubuntu: setup stops before installing anything if an installed graphics library (Mesa, libdrm,
  the X server) would be updated, and asks before it updates any other installed package that the
  new ones need newer.

## 0.6.1

**Setup**
- Ubuntu: setup installs only the packages that are missing. Before, it named every package it
  needs, and apt updated the ones already there: Mesa (the AMD and Intel graphics drivers) with
  libgbm1, on a system with updates waiting.
- Ubuntu: setup stops before installing anything if apt would also install or change a kernel,
  NVIDIA's driver, a driver built on the computer (DKMS), firmware or the boot loader. Before, it
  looked for kernel images only.
- Ubuntu with NVIDIA on a kernel before 6.19: setup no longer offers a newer kernel on its own. It
  says what would help, and `--with-kernel` installs Ubuntu's newer kernel only when NVIDIA's
  driver comes ready-made from Ubuntu for exactly that kernel, the driver in use stays as it is and
  /boot has room. Before, a driver built on the computer counted as ready, though it may not
  build for the newer kernel, as did one Ubuntu last built for an older kernel (the 470 driver's
  ready-made modules stop at 6.11).
- Ubuntu: apt takes only Waydroid's own packages from Waydroid's repository.
- Ubuntu: the bridge LXC switches on for itself (lxcbr0) stays off after a restart too.
- The first device of a new install is made from the Android that setup just fetched. Before, the
  same build was downloaded a second time, and where copying it took a while (ext4) the two got
  in each other's way and setup ended with an error.

**Graphics**
- NVIDIA on a kernel before 6.19: devices on Android 11, 13 and 16 render on the CPU instead of
  refusing to start.

## 0.6.0

**Shared folder**
- *Palemu* in the home folder appears in every device's storage as *PC*: files go in and out
  without adb, and from one device to another. What Android saves there is yours on the PC; what
  is put in on the PC shows in Android's galleries and pickers a moment later.
- On by default. A device's settings switch it off or pick another folder, with no restart
  (`shared_folder`: on, off or a folder).
- A file changed or replaced on the PC under the same name is read in Android as it is now, and
  shows its new size a few seconds later (on Android 11 it is its old self for those seconds).
- Changes in the folders inside it are noticed like those at its top.

**Sound**
- A device can be silent while its window isn't the one in front, or always: *Sound* in its
  settings (`mute`: off, background or on). Android's own volume is left alone.
- Each device's sound has its own name on the PC (*Palemu 2*, not *Waydroid* for all of them), so
  a sound mixer shows them apart and remembers each one's volume.

**Devices**
- Several devices in one step: *How many* in the New device and Clone dialogs, and `--count` on
  `palemu create` and `palemu clone`. They are named after the name given (*Farm 1*, *Farm 2*, …),
  passing over names already in use.

**Game controls**
- A Skill control for skills aimed by dragging their button, as in MOBAs: hold its key and the
  skill points where the mouse pointer is from your hero, let go and it is cast; or have it cast at
  once towards the pointer (T in the editor). On a pad button the right stick aims it.
- A Skill cancel control on the game's cancel button: its key calls off the skill being held.
- A Move control on the game's joystick: hold the right mouse button (or another key) and the hero
  walks towards the pointer.

**Macros**
- A Macro control in a game's controls plays a macro from any key, mouse button or pad button:
  press to start and again to stop, or over and over while it is held. The wheel picks the macro in
  the editor. An exported device's macro controls still play their macros after it is imported.
- A macro plays at up to eight times its recorded speed (it was three). Played fast, a tap still
  stays down for a frame, so games don't miss it.

## 0.5.0

**Location**
- The toolbar's new location button opens a map: search for a place or click it, then jump there
  or travel there, through a route that can loop or go back and forth. Walk, jog, bike, drive or a
  speed of your own. A joystick in the window steers by hand.
- Natural movement: turns are curves, speed eases up and down, and the speed, heading and reported
  position wander a little and smoothly, with an accuracy that changes, the way a real phone's
  location does.
- A Walk control in a game's controls moves the location with keys (arrow keys, Shift to run) or
  a pad's stick.
- Saved places: star where the device is, a search result or a spot on the map, and jump or travel
  back to it from the window's list or by name. One saved place can be the home: a device that has
  never been anywhere starts there when its location is switched on.
- How far and how long is left while travelling, a route's length and time before it starts, and
  the distance to a place clicked on the map.
- Use my location puts the device in the town the internet connection comes from (ipinfo.io).
- `palemu location <id>` shows and sets it, by LAT,LON or a saved place's name; agents get
  get_location, set_location, travel_to, stop_location and list_places.
- It uses Android's test location provider: apps see a mock location. Setup installs libshumate
  for the map.

**Input sync**
- A sync group of one device ends when that device starts or stops, rather than waiting for a
  second device at every start until logout.

## 0.4.0

**Performance**
- Eco mode, on by default: a device whose window isn't the one in front gets a fifth of the CPU
  weight and at most half its cores, so the one you're playing stays smooth while the others keep
  running. Full speed again on a click, and while a macro plays or the device is in a sync group.
- Performance presets (low, balanced, high) set CPU cores and memory sized to the PC.
- An FPS counter on the picture, switched on per device.

**Screen recording**
- The toolbar's new video camera button records the device's screen with its sound into
  ~/Videos/Palemu/<device>/, until pressed again; `palemu record <id>` does the same.

## 0.3.0

**Moving and backing up devices**
- `palemu export` saves a device to one file: its apps, their data and sign-ins, its settings,
  and your game controls and macros for its apps. `palemu import` makes a device from it, on this
  PC or another: as a copy (a new phone, sign in once; safe beside the original) or a restore (the
  same phone, still signed in). Also in the device manager's menus.
- The file leaves out Android's system image (fetched on import if missing) and anything tied to
  the PC. Importing checks every entry before writing it, and refuses files from a newer Palemu.

**AI agents**
- `palemu mcp`: a Model Context Protocol server, so an AI agent can see a device's screen and its
  elements, tap, swipe, type, press keys, open and install apps, read logs, and use macros,
  game controls and input sync, including recording a macro of what it did to replay without it.
- Off for every device until allowed in its settings ("Let AI agents use this device"). Agents act
  through the window like the user's own touches, get no shell, and can't delete devices or
  remove apps; `--devices` and `--read-only` narrow a server further.

## 0.2.0

**Game controls**
- Keys and mouse buttons can touch the screen: taps, a WASD stick, mouse aiming with the pointer
  held still, fire buttons, swipes and repeated taps. They are placed on the game itself from the
  toolbar's new gamepad button, saved per game, and shared by every device.
- F12 switches them off and on; they step aside while Android's keyboard is up.
- `palemu controls` lists, exports and imports them, and switches a window's on or off.
- Gamepads drive the same controls: buttons, triggers and the D-pad bind like keys, the left stick
  moves a stick and the right stick turns the aim. Only the window in front reads the pad;
  `palemu doctor` says when a pad can't be read.

**Macros**
- The toolbar's record button opens a device's Macros window: record what is done on a game
  (touches, clicks, keys and game controls, with their timing), name it, and play, stop, edit or
  delete each macro. A macro plays once, several times or until stopped, with a pause between
  runs and at a chosen speed, and can have F1-F10 as a shortcut in the game window. On a device in
  a sync group it plays on every device. `palemu macros` lists, plays, renames, exports and
  imports them.
- Macros are plain text files, for exact timings in any text editor: each step is a time and a
  touch, key, tap, swipe or press, with positions as percentages of the screen. A file with a
  mistake is listed with the line that's wrong.

**Input sync**
- Devices in a sync group copy what is done on the window in front: taps, drags (the left mouse
  button as a finger), keys, game controls, pads and pinch zoom, at the same place on each screen
  whatever its size. Join from the toolbar's new two-screens button, or `palemu sync 1 2 3`.

**Fixes**
- On Hyprland, a window that opened small and grew (moved to an empty workspace, say) showed the
  desktop through it beyond its first size; it stays black behind the picture now.
- `palemu stop` no longer says it stopped a device that wasn't running.

## 0.1.4

**Security**
- Palemu no longer loads a `palemu` folder from the directory a command is run in. Before, a
  folder by that name in a shared directory such as `/tmp` could be run in place of the
  installed program, as root for the commands that ask for your password. Every launcher and
  helper now starts Python with the current directory left out.

## 0.1.3

**A look of its own**
- Palemu has its own icon: three screens fanned out, in the app menu, on every device's launcher
  and in the About dialog. The main window is titled Palemu.
- The About dialog shows what's new, the projects Palemu is built on, and a Troubleshooting page
  with details to copy into a problem report.

**Under the hood**
- The window proxy, the daemon, the device sessions, the command line and the settings windows are
  reorganised into smaller parts, each with one job. Nothing changes in how they work.
- A notification still used the project's old name.

## 0.1.2

**Warnings before anything that can't be taken back**
- Arch-based systems: setup stops while system updates are waiting (installing new packages over
  an outdated system can break programs) or another package manager is running, and says what to
  do when pacman can't install.
- Setup asks before downloading Waydroid's Android again, which resets Waydroid's own settings.
- Existing Waydroid users are told their apps and data stay; Snapper snapshots are noticed too.
- `uninstall.sh --purge` asks for "delete" to be typed before removing every device's data.

## 0.1.1

**Setup safety**
- Checks free space, the package manager's health and Timeshift before changing anything, then
  shows what it will do and asks.
- apt runs a simulation first and stops if it would remove a package or bring in a kernel; it
  waits for automatic updates instead of failing.
- The newer kernel for NVIDIA on Ubuntu is offered only when NVIDIA's driver comes with it,
  defaults to no, and setup says how to start the previous kernel.
- A failed Android download is noticed and done again; Ubuntu's extra LXC bridge is switched off.
- What setup adds is recorded: `uninstall.sh --undo-setup` takes it back out.
- A failed install leaves the installed version working.

## 0.1.0

First version of Palemu.

**Setup**
- `scripts/setup.sh`: one command for Ubuntu 24.04 and Arch-based systems that installs
  everything, checks the kernel and GPU, sets up Android and creates a first device.
- An install from before the rename moves over on its own: devices, data and desktop entries.

**Games**
- Pinch zoom with Ctrl + mouse wheel and toolbar buttons; a `wheel_zoom` setting.
- Portrait / landscape toolbar button: turns the device and restarts Android in place.
- Per-device default wallpaper (`palemu wallpaper`); no navigation bar on Android 13.
- Apps open in the device's window; the notification shade no longer stays down at start.
- Android's pointer shows at the desktop's cursor size.

**Security**
- Android's root can't reach host devices beyond its own: disks, uinput, uhid, webcams and the
  framebuffer are out of reach, and the host's device nodes are never opened to all users.
- Android sees only debugfs's sync directory, not all of debugfs.
- The network keeps devices away from the LAN, the host's services and each other; the subnet
  picks itself on any LAN or VPN.
- A clone starts signed out with a new identity; downloads must be https; requests are checked
  against the device's owner again once they run.
- Hardened mounts, settings, desktop entries and clipboard sharing.

**Reliability**
- Hyprland: windows no longer fail or flicker.
- A boot that hangs is restarted once; reboot loops stop after three in five minutes.
- A failed state check no longer stops a running device; frozen devices aren't "not responding".
- Unfinished clones are cleaned up; image updates no longer delay the watcher.
