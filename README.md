# ramblame

**Which applications are using my RAM?**

`htop` shows hundreds of processes, and even with tree view you can't easily tell how much memory *Firefox* or *Steam* actually uses. Adding up the RSS column over-counts badly, because every process gets charged in full for the libraries and memory it shares with others. `ramblame` gives you one line per application with numbers that actually add up.

```
RAM 30.0G used of 62.7G (48%)  ·  32.8G available  ·  swap 5.7G/69.1G  ·  VRAM 5.5G/24.0G
████████████████████████████████████████████████████████████▓▓▓▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒░░░░░░░░░░░░░░░░░░░░░
█ apps 28.6G   ▓ kernel & other 1.3G   ▒ cache 18.0G (reclaimable)   ░ free 14.8G

 Application      Procs   Memory                                    % RAM   Private    Swap    VRAM   Σ RSS
 ──────────────────────────────────────────────────────────────────────────────────────────────────────────
 firefox             35    17.3G   █████████████████████████████▒   27.5%     16.9G            830M   21.4G
 steam               17     1.9G   ███░                              3.0%      1.8G    514M   87.0M    2.1G
 Mailspring          18     1.9G   ███░░                             3.0%      1.7G    1.1G    105M    2.2G
 brave               24     1.3G   ██░                               2.1%      1.1G    257M   32.0M    2.9G
 kitty ×6            14     1.0G   ██                                1.7%     1023M   18.1M    127M    1.5G
 slack                9     498M   █                                 0.8%      433M    195M    157M    688M
 Discord              7     446M   █                                 0.7%      399M    193M    192M    587M
 …
```

## What it does differently

- **Measures PSS, not RSS.** PSS (proportional set size) splits each shared page evenly between the processes that share it, so per-app totals add up to real memory use. You also get:
  - **Private** (USS): roughly what you'd get back by closing the app.
  - **Swap**: how much of the app is swapped out (proportional, like PSS).
  - **VRAM**: GPU memory per app (NVIDIA, via `nvidia-smi`).
  - **Σ RSS**: what you'd get adding up htop's numbers, for comparison.
- **Groups by application using the process tree.** All of Firefox's content processes, Chromium/Electron helpers and Steam's web helpers count under the app that started them. Terminals, shells, tmux and `sudo` are treated as containers, so a program you run in a terminal is its own app instead of being lumped into "kitty".
- **Gives generic processes real names.** `electron`, `python`, `node`, `java`, `bwrap` (Flatpak) and AppImages are named from their systemd app scope, script, module or jar. Steam games are named from your Steam library.
- **Escalates privileges only when needed.** Other users' processes (root daemons, Xorg, …) can't be measured without root. If you aren't root, ramblame re-runs *only its data-collection step* via `sudo` (or `pkexec` when there's no terminal) using an isolated interpreter (`python -I`, standard library only). Display and the GUI stay with your user. Decline, or pass `--no-sudo`, to get partial results.

## Install

Requires Linux and Python 3.8+ with [`rich`](https://github.com/Textualize/rich). `--gui` also needs `matplotlib`.

```sh
pipx install git+https://github.com/craymichael/ramblame
# with the GUI treemap:
pipx install 'ramblame[gui] @ git+https://github.com/craymichael/ramblame'
```

Or just grab the single file:

```sh
curl -o ~/.local/bin/ramblame https://raw.githubusercontent.com/craymichael/ramblame/main/ramblame.py
chmod +x ~/.local/bin/ramblame   # needs `rich` installed for python3
```

## Usage

```sh
ramblame                 # top 20 applications
ramblame -w              # live view, refreshes every 2s, with growth since start (Δ)
ramblame -t              # break each app down by process type
ramblame -f firefox      # only apps matching a regex, broken down
ramblame -a              # hide background services
ramblame -s swap         # sort by pss | private | swap | vram | rss | procs | name
ramblame -g name         # group by process name / systemd unit / user instead
ramblame --gui           # treemap window
ramblame --json          # machine-readable output
```

### Reading the bars

| | |
|---|---|
| `█` | private memory: freed if you close the app |
| `▒` | shared memory: this app's fair share of pages shared with other processes |
| `░` | swapped out |

The strip at the top divides all of RAM into the top apps (matching the colors in the table), other apps, kernel & other, reclaimable cache, and free memory.

### Why do my numbers not match htop?

htop's RES column is RSS: every page a process has in RAM, **including pages shared with other processes, counted in full for each one.** If 20 processes share a 100 MB library, adding up their RSS says 2 GB. PSS charges each of them 5 MB. For multi-process apps like browsers and Electron apps the difference is often several gigabytes. ramblame shows both (`Memory` vs `Σ RSS`) so you can see the gap.

"Used" in the header is `MemTotal − MemAvailable`, the same definition as `free` and htop. Apps' PSS includes file-backed pages they have mapped, so it overlaps a little with what `free` calls cache.

## License

MIT
