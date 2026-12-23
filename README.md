# ClaudeUsageWidget

> **Note:** The code and documentation in this repository were written by an AI coding agent (Claude). Kleber Cabral specified the tool, directed the work and tested it.

A small progress bar in the Linux top bar that shows how much of your current Claude session is used, so you can tell at a glance whether to keep going or slow down.

```
[■■□□□□□□] 18% · 2h39m
```

- **Bar:** how much of the current 5-hour session window is used. It fills left to right as you use Claude, green, then amber from 75% and red from 90% (the server's own thresholds are used when it sends them). A dashed grey outline means no data (not logged in, or the login expired).
- **Label:** percentage used, then time until the session resets. `idle` means no session is running: the 5-hour window starts with your next message, so until then there is no reset time.
- **Click:** a menu with the details (session and weekly usage, reset times, last update), *Refresh now*, *Open usage page* (claude.ai usage settings) and *Quit*.

It counts usage across Claude Code and the Claude apps, as the account's plan limits do.

## How it works

Every 2 minutes the widget asks Anthropic's usage service the same question Claude Code's `/usage` command asks, authenticating with the Claude Code login already on the machine (`~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR/.credentials.json`). Between polls the countdown is updated locally.

- **No personal data in this repo, no extra secrets:** the login is read at run time, from its usual place, and is sent only to `api.anthropic.com`. The widget never writes to it, never prints it, and never refreshes it (refreshing would rotate Claude Code's own token); when it expires, the widget says so until Claude Code renews it, which happens next time you use `claude`.
- **No dependencies to install** on Ubuntu desktop: it talks to the top bar directly over D-Bus (the StatusNotifierItem protocol that Ubuntu's AppIndicator extension displays), using only `python3-gi` and `python3-cairo`.
- **No logout needed:** unlike a GNOME Shell extension, a tray item appears immediately, on Wayland and X11.

The usage service is not a documented public API; if Anthropic changes it, the widget will show an error until it is updated.

## Structure

```
src/claude_usage_widget.py   the widget (tray item, menu, bar drawing, polling)
install.sh                   per-user install as a systemd user service
```

## Install

Requirements: Linux desktop with a StatusNotifierItem/AppIndicator tray (Ubuntu's GNOME has one enabled by default, `ubuntu-appindicators@ubuntu.com`; KDE Plasma has one built in), Python 3 with `python3-gi` and `python3-cairo`, and Claude Code logged in with a Claude subscription.

```bash
git clone https://github.com/klebermc/ClaudeUsageWidget.git
cd ClaudeUsageWidget
./install.sh
```

This copies the script to `~/.local/share/claude-usage-widget/` and installs a systemd user service that starts with your desktop session and restarts it if it crashes. No `sudo`. Run `./install.sh` again to update; `./install.sh --uninstall` removes it.

## Run

```bash
python3 src/claude_usage_widget.py           # tray item, without installing
python3 src/claude_usage_widget.py --once    # print the numbers once and exit
python3 src/claude_usage_widget.py --poll 300  # poll every 5 minutes (minimum 60 s)
systemctl --user status claude-usage-widget  # installed copy
```

*Quit* in the menu stops it until the next login; `systemctl --user start claude-usage-widget` brings it back.

On a remote machine, `--once` over ssh works without a desktop.

## Key dependencies

- Python 3.8+
- PyGObject (`python3-gi`) for D-Bus and the main loop
- pycairo (`python3-cairo`) to draw the bar

## Status

Working on Ubuntu 24.04 with GNOME 46, on both Wayland and X11 (2026-12-22). Not tried on other desktops.
