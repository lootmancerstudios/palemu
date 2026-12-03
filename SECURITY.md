# Security

Palemu runs a system service as root and gives Android devices access to parts of your PC: the
graphics card, the network, a shared folder and, if you allow it, AI agents. A hole in any of
those matters, so please report one privately.

## Reporting a vulnerability

Use GitHub's private reporting: on the [Security tab](https://github.com/lootmancerstudios/palemu/security)
of this repository, choose **Report a vulnerability**. Only the maintainers see the report. Please
don't open a public issue for it.

Include what an attacker could do, the steps to show it, and the Palemu version (`palemu --version`).
A fix comes in a new release, with credit to you if you'd like.

## Supported versions

Only the newest release gets fixes. Update with the same command you installed with:

```bash
curl -sSfL https://palemu.com/install.sh | sh
```

## What counts

For example:

- a local user who doesn't own a device reaching it, its data or its settings through the daemon's
  D-Bus API, or anyone gaining root through Palemu;
- an Android app escaping its device: reaching the PC's files, devices or network beyond what
  Palemu gives it;
- an AI agent connected through `palemu mcp` doing more than the device's agent setting and the
  documented tools allow;
- the installer or an update running code that isn't the published release.

Things that aren't Palemu's to fix, such as a hole in Android itself, Waydroid, LXC or the Linux
kernel, are best reported to those projects; tell us too if Palemu makes them easier to reach.
