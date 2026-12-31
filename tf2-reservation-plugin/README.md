# Summon TF2 SourceMod Plugins

SourceMod plugins used by Summon reservation servers:

- `summon.sp` manages the active reservation, owner permissions, competitive
  configs, expiry, and backend reporting.
- `mapdownloader.sp` changes maps and downloads missing BSPs from a FastDL
  server. It can run with Summon or as a standalone admin utility.

These sources are deployed through the
[`tf2-summon`](https://github.com/cometsmarsblackberry/tf2-summon) server
image. Operators do not install the plugins or their dependencies separately.

## Features

- Shows the reservation owner, number, and remaining time in game.
- Warns players as the reservation approaches expiry and removes them when it
  ends.
- Lets the reservation owner change maps, load approved competitive configs,
  restart the match, and end the reservation.
- Can pick the competitive config itself (Auto): the league of the server's
  region, the map's game mode, and 6v6 or Highlander from the team sizes.
- Gives the owner restricted access to an operator-maintained allowlist of
  server commands without granting unrestricted RCON access.
- Runs the same allowlisted commands for the owner's remote tools, such as
  lobby sites, which connect through the Summon agent's RCON gateway.
- Keeps players' IP addresses out of the game log and `status` output, which
  the owner and the owner's log receivers can see.
- Reports player count, SteamID64, connection time, and ping, along with the
  current map and config, to the Summon backend every 10 seconds, when players
  join or leave, when a map starts, and when a config loads.
- Reports logs.tf and demos.tf upload links when the corresponding plugins are
  installed.
- Downloads a missing map before changing to it when the companion map
  downloader is installed.
- Holds a map change during or after a match until SourceTV viewers have
  caught up, but only while someone is watching.
- Refuses [Mann vs. Machine](#mann-vs-machine) maps on servers with too few
  player slots for them, where the game would quit.
- Gives the owner chat commands for Mann vs. Machine waves, cash, robots, and
  missions.

## Commands

Chat triggers use SourceMod's usual `!command` syntax. The equivalent console
command begins with `sm_`.

### All players

| Chat command | Description |
| --- | --- |
| `!reservation`, `!res`, `!who` | Show the reservation number, owner, and time remaining. |
| `!config`, `!cfg` | Show the current competitive config. Only the reservation owner can load one. |
| `!pause` | Pause the game. Repeating it keeps the game paused. |
| `!unpause` | Unpause the game through the installed pause plugin's countdown. |

`!pause` and `!unpause` require `sv_pausable 1` and forward the native
`setpause` and `unpause` commands as the player. The bundled F2 pause plugin
retains player attribution, state restoration, and its five-second unpause
countdown. Both commands also support SourceMod's silent `/pause` and
`/unpause` chat triggers. The `summon_reset` config sets `sv_pausable 0`.

### Reservation owner

| Chat command | Description |
| --- | --- |
| `!admin` | Open the Summon menu for reservation information, maps, Mann vs. Machine controls (on MvM maps), configs, restarts, and ending or cancelling the reservation. |
| `!end` | Start a 10-second countdown, notify the backend, and then remove all players. |
| `!cancel` | Cancel an active `!end` countdown. |
| `!changemap <map>`, `!map <map>` | Change to a local map or download a missing map through `mapdownloader.smx`. [Part of a name](#partial-map-names) is enough. |
| `!config [name]`, `!cfg [name]` | Load an approved competitive config. With no name, show the current config and open the league/config menu. |
| `!config auto` | Turn on [Auto config](#auto-config). The league menu lists it too. |
| `!restart` | Open a menu to restart the tournament, game, or round. |
| `!whitelist_id <id>` | Load an item whitelist from whitelist.tf by ID, which also restarts the tournament. Needs the Whitelist Downloader plugin. |
| `!command <command> [arguments...]`, `!cmd ...`, `!rcon ...` | Run a command from the reservation-owner allowlist. `exec <config>` is accepted too and loads the config like `!config`. |

These work only on [Mann vs. Machine](#mann-vs-machine) maps:

| Chat command | Description |
| --- | --- |
| `!mvm` | Open a menu for Mann vs. Machine controls: starting or restarting the wave, jumping to a wave, changing missions, giving or taking cash, collecting cash, destroying a tank, and panic. With the [Bomb Path Picker](https://forums.alliedmods.net/showthread.php?p=2788098) plugin installed, **Bomb Path** opens its `!bpp` menu between waves, or during a wave if `tf2_bpp_allow_midwave` is on. Also available from `!admin` on MvM maps. |
| `!wave <number>` | Change to a wave of the mission. Players get all the money of the waves before it, and their upgrades are refunded. |
| `!wave_start` | Start the next wave now, without the ready-up. |
| `!wave_restart` | Restart the running wave. As after losing it, players go back to the upgrades they had when the wave before it ended, and get back the cash they spent since. |
| `!addcash [player] <amount>` | Give a player cash, or everyone on RED when no player is named. |
| `!removecash [player] <amount>` | Take cash from a player, or from everyone on RED when no player is named. Players who have less lose all they have. Upgrades they already bought stay. |
| `!collect_cash` | Collect all cash on the map for the team. |
| `!panic` | Destroy every robot and tank on the map, and the robots' buildings, and collect their cash. The wave goes on, so more robots can come. |
| `!kill_tank [number]` | Destroy one tank. With no number, list the tanks and their health. |
| `!mission [name]` | Change the map's mission. Part of a name is enough. With no name, open a menu of the map's missions. |

In the owner's `!admin` menu, **Change Map** lists installed maps and maps
offered on the reservation form, in the same order as `maps *`. Selecting
a missing map downloads it before changing level, just like `!map <map>`.

`!admin`, `!who`, `!map`, and `!rcon` overlap standard SourceMod commands.
Summon listens for these commands without registering duplicate callbacks. A
caller who has access to the corresponding SourceMod command retains its stock
behavior; otherwise, `!who` shows reservation information and the other aliases
are routed through Summon's reservation-owner checks. The aliases therefore
require the standard SourceMod plugins that register them. Use `!reservation`,
`!changemap`, or `!command`/`!cmd` as the collision-free alternatives.

The Whitelist Downloader plugin registers `sm_whitelist_id` and
`tftrue_whitelist_id` for every player. Summon limits both to the reservation
owner and to administrators with the SourceMod RCON flag, and accepts only a
plain ID from them. The owner's use counts as an
[owner command](#owner-command-allowlist), with the same safeguards. Configs
and the server console can still use both names freely.

If another plugin has already registered `sm_command` or `sm_cmd`, Summon leaves
that entry point to the other plugin and the remaining command aliases continue
to work.

Competitive config names must match an existing `cfg/<name>.cfg` file and
start with one of these prefixes:

```text
rgl_  etf2l_  fbtf_  tfarena_  ultitrio_  ozfortress_  cltf2_  afc_  af_
1v1mge  2v2mge  mge_unrestricted  kotf
```

The special `summon_reset` config resets the server to its defaults and
removes every bot except SourceTV. On a Mann vs. Machine map it removes only
bots on RED and leaves the game's robots. Loading an RGL config also enables
Summon's built-in RGL plugin set; loading any other config, including
`summon_reset`, disables it again. Disabling it also unloads
`p4sstime` and `roundtimer_override`, which RGL configs load from
`plugins/disabled/` themselves. While the set is loaded, RGL's QoL plugin holds
map changes for SourceTV instead of Summon; see
[SourceTV map-change wait](#sourcetv-map-change-wait).

SOAP DM, the deathmatch that runs until both teams ready up, is enabled only
by a competitive config. Without tournament mode no one readies up, so SOAP
would never unload, and the map would keep its objectives locked and its
resupply cabinets removed. Loading any competitive config moves `soap_tf2dm`
and `soap_tournament` from `plugins/disabled/` to `plugins/` and loads them,
so they stay loaded after a map change. Loading another config leaves them
as they are, so a live match does not restart its deathmatch. Loading
`summon_reset` unloads them, moves them back, and restarts the game to bring
back the map's objectives, resupply cabinets, and spawn rooms. An empty
server skips the restart, because the map is rebuilt when players join.

The MGE configs disable SOAP the same way, but without the restart.
`soap_tf2dm` refuses to load on MGE maps, so it has changed nothing there,
and MGEMod respawns players itself. Left enabled, `soap_tournament` would
keep loading `soap_tf2dm` again, and once both teams ready up it would unload
SourceMod's vote and chat trigger plugins.

Enabling SOAP does not restart the game, because a restart in tournament mode
ends the ready-up period. Loaded mid-round, `soap_tf2dm` would open the doors
and remove the resupply cabinets and spawn rooms only at the next round start.
A second after loading it, Summon changes `soap_opendoors` and
`soap_disablecabinet` and changes them back, which makes SOAP apply both at
once.

The current config is the last one loaded through Summon, whether by the agent
at boot, the web panel, `!config`, the menus, or `exec` through `!command`. It
shows as `none` before any config is loaded and after `summon_reset`. A config
executed with the native `exec` from the server console is not tracked.

After every map change the engine runs the config that `servercfgfile` names,
`server.cfg` by default. The RGL, MGE, CLTF2, and TFArena configs set it to
their own name, so they run again on each map. Other configs, such as the
ETF2L ones, leave it alone, and their settings keep their values across map
changes. Before loading any config, Summon sets `servercfgfile` back to
`server.cfg`, so it names only the current config or `server.cfg`. Without
that, loading `etf2l_6v6_5cp` after `1v1mge` would leave `1v1mge` to run again
at the next map, over the ETF2L settings, while Summon still reported
`etf2l_6v6_5cp`.

A config stays loaded when the map changes, so it can end up on a map of
another game mode. When the current config is named for one mode (`5cp`,
`3cp`, `koth`, `stopwatch`, `plr`, or `ctf`) and the map plays another, Summon says so
in chat and names the config for the map's mode in the same league and format,
if one exists:

```
[Summon] Config mismatch: koth_product_final is KOTH, but the config is etf2l_6v6_5cp.
[Summon] The reservation owner can load !config etf2l_6v6_koth instead.
```

The warning appears 30 seconds after the first player joins a map, a second
after a config loads, and when a team first readies up. Each map and config
pair is reported at most once after joining or loading and once at ready-up.
Summon changes the config only with [Auto config](#auto-config) on. The map's mode comes from the game
rules: Payload and Attack/Defend maps, where RED starts with every control
point, count as `stopwatch`, Payload Race maps as `plr`, and other control
point maps as `5cp` or `3cp`. A Payload Race config on a Payload map matters
most: its win limit counts checkpoints there, so the match can end before the
last one. Nothing is reported for configs named for no mode, such as
`etf2l_ultiduo`, for modes without a config of their own, or for BBall,
Ultiduo, Ultitrio, and King of the Flag maps. On a Mann vs. Machine map every
config but `summon_reset` is reported, and Summon suggests `summon_reset`.

### Auto config

With Auto on, Summon loads the config itself. The league is the main one of
the server's region, which the backend sends; the game mode comes from the
map, as for the mismatch warning; and the format starts as 6v6 and becomes
Highlander once both teams have 7 or more players. In 6v6 one team often has
7 or more for a while, with subs or before teams are picked, but both teams
rarely do. Auto loads a config:

- when it is turned on, for the current map and teams,
- at each map start, after the map's own configs, if the map needs another
  one,
- once, when the teams first reach Highlander size. It never does this during
  a live match, because league configs restart the tournament; the switch
  then waits until the match is over.

| Map | ETF2L | RGL | ozfortress |
| --- | --- | --- | --- |
| 5CP and 3CP | `etf2l_6v6_5cp`, `etf2l_9v9_5cp` | `rgl_6s_5cp_scrim`, `rgl_HL_5cp_scrim` | `ozfortress_6v6_5cp`, `ozfortress_hl_5cp` |
| KOTH | `etf2l_6v6_koth`, `etf2l_9v9_koth` | `rgl_6s_koth_scrim`, `rgl_HL_koth` | `ozfortress_6v6_koth`, `ozfortress_hl_koth` |
| Attack/Defend and Payload | `etf2l_6v6_stopwatch`, `etf2l_9v9_stopwatch` | `rgl_6s_stopwatch`, `rgl_HL_stopwatch` | Highlander only: `ozfortress_hl_stopwatch` |
| CTF | `etf2l_6v6_ctf`, `etf2l_9v9_ctf` | none | none |
| Ultiduo | `etf2l_ultiduo` | `rgl_ud_ultiduo` | `ozfortress_ultiduo` |
| BBall | `etf2l_bball` | none | `ozfortress_bball` |
| Mann vs. Machine | `summon_reset` | `summon_reset` | `summon_reset` |

Ultiduo and BBall maps are recognized by name, as for the mismatch warning.
League configs are for matches between two teams of players, so on Mann vs.
Machine maps Auto resets the server to its defaults. A server no config has
been loaded on yet counts as reset already.
On a map Auto has no config for, such as Payload Race or a 6v6 Attack/Defend
map under ozfortress, the loaded config stays and the mismatch warning
reports it. Loading any other config, through any of the ways listed above,
turns Auto off. Turning it on again starts over from the teams as they are.

### Administrators and server console

| Console command | Description |
| --- | --- |
| `sm_summon_reload_owner_commands` | Reload the owner-command allowlist. Requires the SourceMod config admin flag. |
| `sm_config <name>` | Load an approved competitive config from the server console. |
| `sm_config auto_<league>` | Turn on Auto config with a league: `etf2l`, `rgl`, or `ozfortress`. `sm_config auto` uses the league the backend sent. Intended for the Summon agent and backend. |
| `stopchangelevel` | Cancel a map change that is waiting for SourceTV viewers. |
| `sm_reservation_warning <minutes>` | Broadcast a remaining-time warning. Intended for the Summon agent. |
| `sm_reservation_ending` | Broadcast the final message and remove players after five seconds. Intended for the Summon agent. |
| `sm_summon_owner_command <actor_steamid64> <command> [arguments...]` | Run an allowlisted owner command for the Summon web console. Intended for the backend/agent integration. |
| `sm_summon_rcon_command <actor_steamid64> <command> [arguments...]` | Run an allowlisted owner command from a remote RCON client of the owner, without the cooldown. Intended for the agent's RCON gateway. |

The plugin also performs its own expiry countdown from `sm_reserve_ends_at`, so
agent-issued warning commands are not required for expiry enforcement.

## Configuration

The Summon agent sets these protected ConVars through local RCON during server
boot:

| ConVar | Description |
| --- | --- |
| `sm_reserve_owner` | Reservation owner's 17-digit SteamID64. |
| `sm_reserve_owner_name` | Reservation owner's display name. |
| `sm_reserve_number` | Numeric reservation identifier. |
| `sm_reserve_ends_at` | Reservation end time as a Unix timestamp in seconds. |
| `sm_reserve_backend_url` | Summon backend base URL, without a trailing slash. |
| `sm_reserve_api_key` | Internal API key sent as the `X-API-Key` header. |
| `sm_reserve_direct_connect` | `1` when the reservation has direct connections, so the server's address is public. Defaults to `0`. |

For local plugin testing, set the same ConVars through RCON. The plugin does
not load the provided, commented `configs/summon.cfg` automatically; the
current ConVar names are listed above.

### Owner-command allowlist

`configs/summon_owner_commands.cfg` is the policy source used by the web
application, and the one list for every route: `!command`, `!cmd`, `!rcon`,
the web console, and the RCON gateway. The `tf2-summon` image carries the same file at
`sourcemod/configs/summon_owner_commands.cfg` and installs it as
`addons/sourcemod/configs/summon_owner_commands.cfg`. Keep those copies in sync
when changing the policy.

Its `SummonOwnerCommands` sections are exact command or ConVar names:

```text
"SummonOwnerCommands"
{
    "mp_timelimit"
    {
    }
}
```

The supplied file contains the default gameplay-oriented allowlist, which
includes bots, player votes, and `sv_cheats` for practice. It also has what
lobby and pickup sites use to check a server, set up a match, and follow it:
`hostname`, `maxplayers`, `maps`, `status`, `users`, `kickid`, `kickall`,
`say`, `sv_password`, `sv_tags`, `log`, `sv_logsecret`,
`logaddress_add`, `logaddress_del`, `logaddress_delall`, `logaddress_list`,
`tv_port`, `tv_password`, `tv_status`, and `sm_whitelist_id`. Commands
provided by optional image plugins remain safe to list but are reported as
unavailable while their plugin is not loaded. The web and in-game checks must
agree before a command can run.

Owner-command execution has the following safeguards:

- It is available only while the reservation is active.
- Command names must exactly match the allowlist; an unreadable, invalid,
  duplicate, or empty allowlist disables the feature.
- Semicolons, line breaks, control characters, and command lines of 512 bytes
  or more are rejected.
- `changelevel` requires exactly one map name containing only letters, numbers,
  underscores, or hyphens, and refuses
  [Mann vs. Machine](#mann-vs-machine) maps on servers with fewer than 32
  slots.
- `mp_tournament_whitelist` may only read the current value, clear it, or name
  one existing `cfg/*.txt` file without path traversal.
- `kickid` takes a user ID from `status` or a SteamID, and refuses SourceTV's
  user ID. `kickall` leaves SourceTV connected.
- `sv_password` and `tv_password` can be read or set to 1 to 64 characters
  without quotes, but not cleared, so neither the server nor SourceTV can be
  left open. The reservation page shows a new password within seconds.
  Spectators already watching SourceTV stay connected.
- `log` only turns logging on.
- `logaddress_add` takes one public IPv4 address or host name, and a port.
  Private, loopback, and reserved addresses are refused, and at most four
  receivers can be added. The log includes chat and Steam IDs; remove the six
  logging entries to keep it on the server.
- The plugin looks up host names in the background over DNS-over-HTTPS. It tries
  Google first and falls back to Cloudflare if the lookup fails.
  The engine would resolve the name on the game thread, and
  could use an address the checks never saw, so it is given only the address
  the lookup found, after the same checks. The command answers before the
  lookup ends, so the result goes to the owner-command log, and to the
  owner's chat when they typed the command in game; `logaddress_list` shows
  the receiver once it is added. If any of the name's addresses is not
  public, the name is refused. Names that are never public, such as
  `localhost` or ones ending in `.internal`, are refused straight away.
  `logaddress_del` with the same name removes the address that
  `logaddress_add` added, or stops a lookup that has not finished.
- `logaddress_add` is refused unless the reservation has direct connections.
  Log packets come from the server's own address, which stays hidden when
  players connect through Steam's relays.
- `hostname`, `maxplayers`, `status`, `users`, `logaddress_list`,
  `logaddress_delall`, `tv_port`, and `tv_status` take no arguments, so the
  server's name, player limit, and SourceTV port and status can be read but
  not changed. `users` lists slots, user
  IDs, and names, without addresses. `status` output has every IPv4 address
  replaced with `0.0.0.0`, including the server's own, which owners do not
  otherwise see when players connect through Steam's relays. In game, the
  plugin does this. A command run over RCON prints its output after the
  plugin has returned, so for the web console and the RCON gateway, the
  backend and the agent mask any output that looks like `status`, whatever
  the command was called.
- `maps` takes at most one argument, part of a map name or `*` for every map.
  With one, Summon answers instead of the engine: it lists the maps on disk
  and the maps the reservation form offers, sorted, in the engine's
  `PENDING:   (fs) <map>` format. The image keeps one map besides the
  startup map and the maps the server has changed to, and the server
  downloads any other map from FastDL when it changes to one, but lobby sites
  look for their map in `maps *` before they use a server. Without an argument, the engine prints its usage.
- `tv_delay` may only read the current delay or set one whole number of
  seconds from 0 to 120, the range TF2 allows. The plugin makes `tv_delay` a
  notify ConVar, so the engine announces every change in chat, including
  changes made by configs. Players cannot see who watches SourceTV, so a
  shorter delay would otherwise go unnoticed.
- `sm_whitelist_id` takes one whitelist.tf ID of up to 64 letters, numbers,
  and underscores. The Whitelist Downloader plugin puts the ID into a file
  path and a server command without checking it.
- `tf_mvm_defenders_team_size` may only read the current size or set one whole
  number from 1 to 10.
- `sv_cheats` lets every player create entities and run scripts. On Valve's
  maps a `point_servercommand` entity, or a script that calls
  `SendToServerConsole`, would then run any server command for them. While
  cheats are on, the plugin holds `sv_allow_point_servercommand` at
  `disallow`, which blocks both. Entities and scripts that players set up
  stay after cheats are turned off, so the hold lasts until the first map
  load with cheats off. It applies however `sv_cheats` was changed. A value
  that a config or an admin sets during the hold takes effect when it ends.
  Do not allowlist `sv_allow_point_servercommand`.
- StAC stops itself when cheats are turned on. The plugin reloads it when
  they are turned off.
- A shared one-second cooldown applies between owner commands, including
  commands sent through the web console. Commands from the RCON gateway are
  exempt; see [RCON gateway](#rcon-gateway).
- Every dispatched command and policy rejection is written to the SourceMod
  log with the reservation number and actor SteamID64. Values given to
  `sv_password`, `sv_logsecret`, `tv_password`, and `rcon_password` are left
  out.
- In chat, output longer than one short line, such as the player list from
  `status`, goes to the owner's console.

After editing the file, run `sm_summon_reload_owner_commands` or reload the
plugin. Do not allowlist command-forwarding or config-execution commands unless
their transitive access is intentional.

### RCON gateway

Lobby and pickup sites configure a server over RCON.
Every reservation with direct connections gets RCON: the Summon agent
listens for RCON on the game port over TCP and checks a password of its own,
which the reservation page shows the owner. The server's real RCON password
stays with the agent. The agent splits every request into
single commands and passes each one to `sm_summon_rcon_command`. It refuses
a command that still contains a semicolon or a control character, so the
engine can never split a forwarded line and run part of it unchecked.

A remote tool holds the owner's password, so it gets exactly what the owner
gets: the same allowlist and argument checks as every other route. RCON
commands have no cooldown, because a lobby site sends dozens of them at once.
The agent's gateway limits their rate instead.

### Player addresses

The game logs a player's address once, when they connect:

```text
"Name<2><[U:1:123]><>" connected, address "203.0.113.9:27005"
```

With direct connections, the owner can send the game log to any public
address with `logaddress_add`, so the plugin takes players' addresses out of
it. It blocks this line and
logs a copy in which every IPv4 address in the address field is replaced with
`0.0.0.0`, so the log file, the console, and every log receiver get the copy.
Bots and SourceTV log `none` and are left alone. The line as the game wrote it
goes to `addons/sourcemod/logs/summon_player_addresses.log`, which the Summon
agent's log archive collects with the other SourceMod logs.

Plugins that read the game log through SourceMod see the line as the game
wrote it, because the copy goes straight to the engine. The logs.tf uploader
is one of them, and it removes the last two numbers of every address from its
own copy before uploading.

### Map downloader

The server image maps its `SM_MAP_DOWNLOAD_BASE` environment variable to the
plugin's protected `sm_map_download_base` ConVar:

| Image variable | Default | Description |
| --- | --- | --- |
| `SM_MAP_DOWNLOAD_BASE` | `https://fastdl.serveme.tf/maps` | Base URL containing uncompressed `<map>.bsp` files. A trailing slash is optional. |

When Summon is loaded, it owns the player-facing `!changemap` permission check
and the fallback behavior for `!map`, then forwards approved requests to the
downloader. In standalone mode, the downloader follows SourceMod's
`ADMFLAG_CHANGEMAP` access check. Server-console and RCON `changelevel` requests,
including allowlisted owner commands, can also download missing maps. Only
plain map names (letters, numbers, underscores and hyphens, at most 64
characters) are downloaded, because the name becomes part of the download URL
and of the saved file's path.

A map counts as installed only under its exact name. The engine itself also
accepts part of one, and would load an installed `cp_example_rc2` for
`cp_example` even when FastDL has `cp_example`.

Each download attempt has a five-second connection timeout and a three-minute
transfer timeout. Transport failures, HTTP 408/429 and 5xx responses, and files
smaller than 1 KiB are retried after two and five seconds, up to three attempts
within a four-minute overall budget. Other non-200 responses fail immediately.
Successful downloads are saved under the server's `maps/` directory before the
level changes.

#### Partial map names

When neither the server nor FastDL has a map by the exact name the owner gave
`!map` or `!changemap`, Summon looks for maps whose names contain it, ignoring
case, among the installed maps and those offered on the reservation form. It
changes to the only match, so `!map sunshine` loads `cp_sunshine`, or opens a
menu when there are several.

Other map changes, such as `changelevel` from the web panel or RCON, need a
full name for a map that is not installed. If FastDL does not have the map
either, they fall back to the engine's choice among the installed maps.

## SourceTV map-change wait

SourceTV viewers see the game `tv_delay` seconds late, so a map change cuts off
the end of a match for them. Summon holds `changelevel` until they have caught
up, but only while someone is watching. Demos are recorded in real time and
lose nothing either way.

- A map change waits while a tournament match is live, or after one ended on
  the current map. The wait lasts the full `tv_delay` during a match, and until
  `tv_delay` plus 3 seconds have passed since the match ended after it.
- Before waiting, Summon reads `tv_status`. With no SourceTV spectators and no
  relays connected, the map changes at once. During the wait it checks again
  every five seconds and changes the map as soon as nobody is watching.
- Players are told in chat when the map will change. A second map change
  request skips the wait, and `stopchangelevel` from the server console or RCON
  cancels it.

League configs turn on `tv_delaymapchange_protect`. With it, the engine refuses
every map change for `tv_delay` plus 3 seconds after a round ends, even when
nobody is watching, so Summon keeps it off. Under RGL configs, RGL's QoL plugin
holds map changes after a match itself, so Summon leaves the setting and the
wait to it.

## Mann vs. Machine

On a Mann vs. Machine map TF2 quits when the server has fewer than 32 slots,
SourceTV's included, and the slot count cannot change while the server runs.
The Summon agent starts servers with `+maxplayers 32` (33 slots with
SourceTV). The game itself then limits each mission to 6 defenders and 10
connected players, and keeps the other slots for its 22 robots. The owner can
allow up to 10 defenders with `!rcon tf_mvm_defenders_team_size 10`.

On a server started with fewer slots, Summon refuses maps named `mvm_*`, the
names Mann vs. Machine maps have, and says why in chat. It refuses the
owner's `!map` and map menu before downloading the map, `changelevel` among
the owner's allowlisted commands, and every other `changelevel`, such as one
from the web panel, the server console, or RCON, or the next map after a
match. Only the engine's `map` command, which owners cannot run, gets past
it.

The game connects the robots itself, and once kicked they stay away until the
map loads again, so `summon_reset` leaves them in place. With
[Auto config](#auto-config) on, a Mann vs. Machine map gets `summon_reset`.

The owner's [wave, cash, robot, and mission commands](#reservation-owner) also
work from the server console and RCON, as `sm_wave`, `sm_addcash`, and so on.

`!mission` offers the missions the game's own vote does: the files in
`scripts/population` named after the map, and those packed into the map. The
game loads the map's default mission when it does not know a name, so Summon
passes on only names from that list.

The game works out each player's cash again whenever a wave is changed,
restarted, or lost, when a player joins RED, and when they refund their
upgrades. It knows nothing of cash given with `!addcash` or taken with
`!removecash`, so Summon keeps count and gives or takes it again each time.
What everyone got or lost also applies to players who join later. The count
starts over with a new mission or map. No player has more than 30000, the
game's limit, or less than 0. When a lost wave leaves a player with less cash
than was taken from them, they do not owe the rest.

## Backend integration

When the backend URL, API key, and reservation number are set, `summon.smx`
sends authenticated JSON requests to:

| Endpoint | Purpose |
| --- | --- |
| `POST /internal/reservations/<number>/players` | Current human-player snapshot, map, config, whether Auto config is on, and the server's `sv_password` and `tv_password`, so the reservation page shows passwords changed in game or over RCON. Sent every ten seconds, and right after either password changes. The reply's `auto_league` names Auto's league for the server's region. |
| `POST /internal/reservations/<number>/end` | Owner-confirmed early end. |
| `POST /internal/reservations/<number>/uploads` | logs.tf or demos.tf upload metadata. |
| `GET /internal/reservations/<number>/maps` | The maps the reservation form offers, for the owner's Change Map menu and `maps` command. Fetched in the background at every map start and retried every minute after a failure. A 404 from an older backend waits for the next map. |

Besides the backend, the plugin sends a DNS-over-HTTPS query to
`dns.google` (or `cloudflare-dns.com` when that fails) for each log receiver
an owner names by host name. The query holds only that name.

Upload reporting listens for the optional `LogUploaded` and `DemoUploaded`
forwards. URLs beginning with `http://` are normalized to HTTPS before they are
sent.

## Deployment

Summon defaults to
`ghcr.io/cometsmarsblackberry/tf2-summon/i386:nightly`. That image includes
SourceMod, REST in Pawn (`ripext`), the compiled Summon and Map Downloader
plugins, the owner-command allowlist, and the supported competitive configs.
See the `tf2-summon` repository for image configuration, architecture variants,
manual container launches, builds, and contract tests.

The `tf2-summon` image build compiles `summon.sp` and `mapdownloader.sp` from
this directory at a pinned Summon commit. Plugin source changes in this
repository therefore do not update the server image by themselves. A release
must also update `SUMMON_PLUGIN_SOURCE` in `tf2-summon/docker-bake.hcl` to the
new commit, mirror any allowlist changes into `tf2-summon/sourcemod/configs/`,
and rebuild the image. Its contract test verifies that both plugins load and
that the allowlist can be reloaded. Set `SUMMON_PLUGIN_SOURCE` to a local
checkout of this directory to build an image with unpublished changes.

`summon.sp` requires the `ripext`, `logstf`, and `demostf` includes, which the
image build provides. `scripting/include/summon.inc` declares the forwards
through which Summon and Map Downloader work together. Without it,
`mapdownloader.sp` compiles in standalone mode and does not receive
owner-approved map changes, so the image build fails if it is missing.
