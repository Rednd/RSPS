# RSPS: cross-platform private servers for Roblox Studio

*RSPS = Roblox Studio Private Servers.*

RSPS turns Roblox Studio's built-in **local server** (the one behind *Test → Clients and Servers*) into a small private-server system. Host a `.rbxl` / `.rbxlx` place, and friends join it from their own Studio, over the internet or on your LAN.

- **Platforms:** Windows and macOS use the native Studio. Linux uses [Vinegar](https://vinegarhq.org) (Flatpak `org.vinegarhq.Vinegar`, or a `vinegar` binary on your PATH).
- **Finding servers:** a central **master server** lists online servers (the default is `https://rbx.rednd.xyz`), and hosts also broadcast on the **LAN**.
- **Connecting:** P2P (UDP hole punching), a port-forwarded tunnel, or relay through the master as a fallback. Passwords and player names work in every mode.
- **Chat and names:** an RSPS Studio plugin, installed automatically, makes chat work and shows everyone's RSPS name. Studio's local servers can't do either by themselves.

```
 Studio client ──UDP──▶ RSPS client tunnel ══ tunnel / P2P / relay ══▶ RSPS host tunnel ──UDP──▶ Studio server
 (127.0.0.1:53650)                              ▲                                    (127.0.0.1:53640)
                                                │  register / heartbeat / rendezvous
                                          RSPS master server (HTTP 8780, UDP 8781)
```

## Getting started

Everyone needs **Roblox Studio installed and signed in**. Then start the launcher:

| System | Run |
|---|---|
| Windows | `run-windows.bat` |
| macOS | `run-mac.command` |
| Linux | `run-linux.sh` |
| Any, with Python 3.9+ | `python rsps.py` |

This opens the GUI. Set your display name under **Settings** (the default is `Noob`) and click **Save**, then:

- **Join:** on the **Browse** tab, pick a server and click **Join** (enter the password first if it has one). Studio opens connected to the server. You don't need the place file.
- **Host:** on the **Host** tab, choose a place file and click **Start hosting**. Your server appears in everyone's list.

<details>
<summary><b>How the launchers find Python</b></summary>

RSPS is pure Python 3.9+ with no extra packages (the GUI uses tkinter). The launchers work even without Python installed. They pick one in this order:

1. A Python 3.9+ on your PATH. For the GUI it must also include tkinter 8.6 or newer.
2. A portable Python already in this folder's `python/` directory.
3. Otherwise they download a portable Python 3.12 ([python-build-standalone](https://github.com/astral-sh/python-build-standalone), about 30 MB) into `python/`, check its SHA-256, and use it.

The portable Python stays inside the project folder: nothing is installed system-wide, and your PATH isn't changed. Delete `python/` to remove it. The Windows download needs Windows 10 (1803) or newer.

| System | Downloads | Tested |
|---|---|---|
| Windows | x64, ARM64 | x64 |
| macOS | Apple Silicon, Intel | Apple Silicon. Intel is expected to work. Apple Silicon gets the native build even when Terminal runs under Rosetta. |
| Linux | x86-64, ARM64, RISC-V, POWER (ppc64le), IBM Z (s390x); x86-64 and ARM64 on musl (Alpine) | x86-64 (glibc) only. The others may or may not work. The musl builds have no tkinter, so the GUI needs the distro's Python there. |

32-bit systems aren't supported (Studio itself is 64-bit only). That includes 32-bit Raspberry Pi OS, even on a 64-bit Pi.

</details>

### Command line

Everything in the GUI also works from the command line:

```sh
python rsps.py config --set player_name=YourName
python rsps.py list                                  # servers on the master and the LAN
python rsps.py join 3fa9c2d1 --password secret       # by server id, from the list
python rsps.py join lan:192.168.1.20                 # a LAN server
python rsps.py join 203.0.113.7:53641                # a host that port-forwarded its tunnel port
python rsps.py host examples/baseplate.rbxlx --name "Friday build night" --password secret
python rsps.py detect                                # which Studio install will be used
```

Run `python rsps.py <command> --help` for every option.

## Hosting

RSPS starts a Studio server for your place, connects it to its tunnel, and lists it on the master and the LAN. Players get your place from the server as they join.

**Port forwarding is optional.** Most players connect by P2P, and the master's relay catches the rest. To let players connect straight to you instead, forward **UDP 53641** (the tunnel port) to your computer and host with `--port-forwarded` (GUI: *I port-forwarded the UDP tunnel port*). Add `--advertise-ip my.ddns.name` if your IP changes.

**Don't forward Studio's port, UDP 53640.** Anyone could connect straight to it and skip RSPS: no password check, no name, no chat. Only forward it for an open server where that doesn't matter.

**Passwords** are checked by your tunnel with an HMAC challenge, so the password itself is never sent. **Players on your own network don't need it:** anyone joining straight from your LAN (private addresses like `192.168.x.x`) gets in without the password, and your log says `joined … from the LAN (no password needed)`. Reserved names on the master still apply to them. Joins relayed through the master never count as LAN, even when the master is on your network.

### Connection modes

Joining with `--mode auto` (the default) tries `tunnel` if the host is port-forwarded, then `p2p`, then `relay`.

| Mode | Path | Host needs | Password, name, chat |
|---|---|---|---|
| `tunnel` | RSPS tunnel → host's tunnel port | UDP **53641** forwarded, or the same LAN | yes |
| `p2p` | the master introduces the two launchers, then they connect directly (hole punching) | nothing | yes |
| `relay` | all traffic through the master | nothing | yes |
| `direct` | Studio client → host's Studio port, bypassing RSPS | UDP **53640** forwarded, or the same LAN | no |

- **P2P** works through most home routers. It fails when *both* sides are behind symmetric NAT or CGNAT; `auto` then falls back to relay.
- **Relay** uses the master's bandwidth. A master run with `--no-relay` doesn't offer it.

### Chat and player names

Studio's local servers don't deliver chat (messages reach the server but never arrive, even in Studio's own *Clients and Servers* test), and they always name players `Player1`, `Player2` and so on. When you host, RSPS installs a small Studio plugin, `RSPSCompanion.rbxmx`, that fixes both:

- **Chat** is relayed through the server, shown in the chat window and as speech bubbles, and copied into the host's log.
- **Names:** each player shows up with their RSPS name (`player_name`, or `rsps join --as NAME`) above their character, in chat, and in a replacement player list (Tab toggles it). `/nick <name>` renames you in-game.
- **The game's own text:** no script can rename a Studio player (Studio refuses even the plugin), so a game's own chat, leaderboards and name tags would say `Player1`. The companion swaps those for RSPS names in what each player sees: labels and buttons in the game's UI, name tags and signs in the world, and messages the game posts to the chat. Only whole words change (`Player10` isn't touched when renaming `Player1`), text boxes are left alone, and it's display only, so the game's scripts and data still see `Player1`.
- **Leaving:** when a player clicks *Leave*, they disappear from the server within about a second, instead of their character lingering until Studio's connection times out.

**Only the host needs the plugin.** In each Studio server it asks the local RSPS host (over HTTP on `127.0.0.1:53643`) whether this is an RSPS-hosted server. If it is, it adds the chat and name scripts at runtime. In every other Studio session (editing, your own play tests) it does nothing, and your place files are never modified.

**Without the plugin, connections still work:** passwords, tunnelling, P2P, relay, the server list and LAN discovery are all handled by the launcher. You lose chat, names, the player list, `/nick`, instant removal on Leave and `--studio-output`.

- Turn it off with `rsps host --no-companion`, or the GUI checkbox. Manage it with `rsps companion install|remove`.
- To add it to a place by hand instead, run `rsps companion export RSPSCompanion.rbxmx` and insert the file into ServerScriptService.
- **Debugging:** `rsps host --studio-output` mirrors the Output (prints, warnings, script errors) of the server and every player into the host log.

**Limitations:**
- Studio doesn't reveal which connection is which player, so names are matched in join order. If two players join within the same second, their names may be swapped; `/nick` fixes it.
- Chat bypasses Roblox's text filter. That's fine among friends, but never publish a game containing the companion scripts.
- The companion replaces `TextChatService.OnIncomingMessage` and blocks default delivery on `RBXGeneral`, so a game with its own chat callbacks may behave differently.

### Player data (DataStores)

Hosted places save players' progress. Games that use DataStores (coins, levels, inventories, leaderboards) work as usual, and players get their data back on their next visit. The saves are kept on the host's PC.

- **How:** a place loaded from a file can't use Roblox's DataStores (Studio says "You must publish this place to the web"). So when hosting, RSPS points the place's server scripts at its own stand-in. It only changes the copy Studio opens, never your place file. The host log says how many scripts use DataStores and where the saves are: the RSPS config folder, under `playerdata/<place name>.json`, one file per place.
- **Whose data is whose:** Studio numbers test players by seat (`Player1` is UserId -1, and so on), so whoever got a seat would get its data. Instead, each launcher makes a secret key once (`player_key`) and gives each host an id made from it. Keys that contain a player's UserId or `PlayerN` name are swapped for that id, so your saves follow you, not your seat. Someone joining under your name can't load them.
- **Each host has its own saves:** the same game hosted by two people has two separate sets of saves. On one PC, only one host at a time keeps a place's saves: a second RSPS hosting the same place runs with player data off (the log says so), so the two can't overwrite each other's saves. The lock is released when hosting stops, even after a crash.
- **Your identity file:** the key is kept in `identity.json`, next to `config.json` in the RSPS config folder, apart from your settings, so resetting or deleting `config.json` doesn't lose your saves. Hosts also keep their `save_id` there. Back it up, and don't share it: anyone with your `player_key` could load your saves. If it's lost, you start fresh on every host. If it's damaged, RSPS warns you and leaves it alone so it can still be repaired. Players on a launcher without player data get saves that last for that visit only.
- **Supported:** `GetDataStore`, `GetGlobalDataStore` and `GetOrderedDataStore`, with `GetAsync`, `SetAsync`, `UpdateAsync`, `IncrementAsync`, `RemoveAsync`, `ListKeysAsync` and `GetSortedAsync`. Version history and `ListDataStoresAsync` aren't supported. A script that reaches DataStoreService some other way than `game:GetService("DataStoreService")` (or `FindService`, or `game.DataStoreService`) keeps getting Roblox's error.
- **Leaderboards:** they work, but some games skip players whose UserId isn't positive, and Studio test players' UserIds always are negative.
- **Binary places** (`.rbxl`) saved by recent Studio versions are zstd-compressed, which needs Python 3.14 or newer on the host (or `pip install zstandard`); `.rbxlx` places work everywhere.
- **When it's saved:** whenever the game saves (most save when a player leaves, some also every few minutes). The host writes it to the file within about 2 seconds. When you stop hosting, RSPS first removes everyone from the game ("The host stopped the server."), so the game's own leave-saves run, and waits until they're done (a few seconds, at most 20) before closing Studio. Closing Studio straight away would lose anything since the game's last save. Hosting with `rsps host --studio-output` also lists each save request in the log.
- **Turning it off:** untick **Save player data** on the Host tab, or host with `--no-save-data`. It also needs the companion plugin (**Chat + player names**).

### What joiners can see and save

Players join with a full copy of Roblox Studio, not the Roblox player app. Their window keeps Studio's interface (Explorer, Properties, the File menu), and RSPS can't hide it or block saving: Studio has no setting for either, and plugins can't disable built-in panels or menus. Even on real Roblox servers, players can save whatever reaches their computer.

What protects a host is what never reaches the players:

| Location | Sent to players? |
|---|---|
| `ServerScriptService` (server scripts) | **No**: runs only on the host |
| `ServerStorage` | **No** |
| `Workspace` (the map, parts, models) | Yes: a player can save it |
| `ReplicatedStorage`, `ReplicatedFirst` | Yes |
| `StarterPlayer`, `StarterGui`, `StarterPack` and LocalScripts | Yes, including the source of client scripts |
| `Lighting`, `SoundService`, `Teams` and other replicated services | Yes |

So keep game logic in server `Script`s in **ServerScriptService**, keep anything you don't want copied (unreleased maps, models, tools) in **ServerStorage** until it's needed, and assume anything players can see can be saved.

## Voice chat (experimental)

Proximity voice chat, built into the launcher. (Roblox's own voice chat only works in published games on Roblox's servers.)

- **Setup, once per player:** click **Install voice** in the GUI, or run `rsps voice-setup`. It installs the `sounddevice` package into this project's `vendor/` folder, not system-wide. Linux also needs your distro's PortAudio (`sudo apt install libportaudio2`, `sudo pacman -S portaudio`, …).
- **Use headphones.** There's no echo cancellation, so speakers feed back into your mic.
- **You join muted.** Unmute with the round mic button in the game's topbar, beside Roblox's chat button, or the **Mute mic** box in the launcher; the two stay in sync. To join with your mic on, set *Voice: join with mic muted* to `false` in Settings, `rsps config --set voice_join_muted=false`, or join with `--unmute`.
- **Turning it off:** players untick **Voice chat** (or join with `--no-voice`). Hosts untick **Proximity voice chat** (or host with `--no-voice`).
- **Who's talking:** the mic button fills up while your mic is picking you up, and the same icon pops up above other players while they're being heard, filling as they talk, and hides when they go quiet or are out of voice range (too far away to hear). If someone mutes mid-sentence, a crossed-out mic shows for a moment before it hides.
- **Only players in the game:** voice reaches only players who are in the game. A player who's kicked or disconnected, with their Studio window still open on the "Disconnected" screen, stops hearing and being heard straight away, even though their launcher is still connected. (Without the RSPS Studio plugin, the host can't tell who's in the game, so everyone connected with voice chat hears everyone.)
- **Muting someone for yourself:** click the icon above a player's head while they talk. The host stops sending you their voice; everyone else still hears them. While they're muted for you, their icon still pops up when they talk, as a muted mic on red, so you can click it again to unmute. It lasts until either of you leaves.
- **Mic sensitivity and volumes:** the gear button beside the mic opens a panel to change them mid-game. *Mic sensitivity* (1-10, default 6): lower it if background noise keeps your mic sending, raise it if quiet speech gets cut off. *Mic volume* (0-200%) is how loud you are to everyone else; it doesn't change what counts as speech. *Voice volume* (0-200%) is how loud everyone else is, for you. All three are also in the launcher's Settings tab. Changes apply right away, and the game, the launcher and your saved settings stay in sync. From a terminal: `rsps config --set voice_threshold=800` (the speech level behind sensitivity; higher is less sensitive), `rsps config --set voice_mic_volume=150` and `rsps config --set voice_volume=150`.

**How it works:** each player's launcher sends their mic audio over its existing RSPS connection, and the host forwards it to the other players. The host's plugin reports where each character is, so voice is at full volume within 15 studs and fades out completely at 80 (`voice_range`, or `rsps host --voice-range STUDS`); without the plugin, everyone hears everyone at full volume. Audio is 24 kHz mono, about 110 kbit/s per person while they talk and nothing while silent.

- The mic and settings buttons come from the host's plugin, so players don't need it (the settings button needs players on a launcher with this feature). Studio clients can't make web requests, so a click goes through the server to the host's launcher, then over the RSPS connection to yours; it takes a moment to change.
- Direct mode has no voice, because it bypasses RSPS.
- Relayed voice needs a master running this version; older masters drop the voice packets.
- **Tested:** Linux and Windows players over the internet. macOS audio is untested.

## Running your own master server

You only need this if you don't want to use the default master. To point launchers at another one:

```sh
python rsps.py config --set master_url=https://master.example.com     # GUI: Settings → Master server URL
```

The master needs **TCP 8780** (its HTTP API) and **UDP 8781** (P2P introductions and relay) reachable from the internet. UDP has to reach the **same hostname** as the master URL. Run it with Python or Docker:

```sh
python rsps.py master                              # plain, in the foreground
deploy/master-start.sh                             # Docker: HTTP on 8780 + UDP 8781
deploy/master-start.sh --domain master.example.com # Docker: HTTPS on 443 with an automatic certificate (Caddy) + UDP 8781
deploy/master-stop.sh                              # stop (--purge also removes the image, network and certificates)
```

- **Updating:** `master-start.sh` rebuilds the image from your checkout and replaces the running container, so `git pull` and re-run it. Containers restart automatically after a reboot. Logs: `docker logs -f rsps-master` (and `rsps-caddy` for HTTPS).
- **Firewall:** without `--domain`, open TCP 8780 and UDP 8781. With `--domain`, open TCP 80 and 443 plus UDP 8781, and ports 80/443 must be free for Caddy.
- **DNS:** the hostname must point straight at the server. With Cloudflare, use the grey cloud (DNS only) and an **A record**; the orange-cloud proxy only carries HTTP, not UDP 8781.
- **Ports:** override with `HTTP_PORT=… UDP_PORT=… deploy/master-start.sh`.

**Options for the master itself go after `--`.** Without it, the script rejects them as unknown options:

```sh
deploy/master-start.sh -- --trust-proxy                              # correct
deploy/master-start.sh --trust-proxy                                 # wrong: "unknown option"
deploy/master-start.sh --domain master.example.com -- --no-relay     # script options first, then master options
```

### Behind an existing nginx

If nginx already handles HTTPS for your domain, don't use `--domain`: its Caddy would compete with nginx for ports 80 and 443. Run the plain mode and trust nginx's forwarded addresses:

```sh
deploy/master-start.sh -- --trust-proxy
```

Then proxy the domain to the master's HTTP port:

```nginx
server {
    listen 443 ssl;
    server_name master.example.com;
    # ... your certificate lines ...

    location / {
        proxy_pass http://<master-lan-ip>:8780;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;   # set it, don't append
    }
}
```

- **Use `$remote_addr`**, not the usual `$proxy_add_x_forwarded_for`. The master trusts the first address in the header, and the append form would let a player fake theirs.
- **Only nginx may reach port 8780.** With `--trust-proxy`, anyone who connects to 8780 directly could fake their IP. Don't port-forward 8780, and if the master machine has a firewall, allow 8780 only from nginx.
- **UDP 8781 doesn't go through nginx.** If nginx and the master share a router (one public IP), forward UDP 8781 straight to the master machine. If nginx is on a different public IP (a VPS), run the master there instead: relaying UDP through nginx's `stream` module hides players' real addresses from the master, which breaks P2P.

### Hosting on the master's own network

If you also host games from the network the master runs on, the master only sees your LAN address, so it would send outside players there and P2P would fail. Tell the master your network's public IP:

```sh
deploy/master-start.sh -- --trust-proxy --public-ip 203.0.113.7      # drop --trust-proxy if not behind a proxy
```

- **Outside players** get the public IP for hosts on your network. **Players on your network** still get the LAN address, which matters if your router has no NAT loopback. It works both ways: a player on your network joining an outside host is introduced by the public IP too.
- **A hostname works too.** It's re-resolved every 5 minutes, which helps if your IP changes, but it must resolve to the *public* IP on the master's machine. A LAN DNS or hosts-file override defeats it, and the master warns about that in its log. Check for `public address for LAN hosts and players: …` in `docker logs rsps-master`.
- P2P from outside also relies on your router keeping the host's UDP port when it goes out to the internet, which most home routers do. If it doesn't, relay takes over.

### Moderation: reserved names and admins

The master can reserve names and give chosen addresses admin rights, from a JSON file:

```json
{
  "blocked_names": ["Rednd", "*admin*", "*moderator*"],
  "admins": ["203.0.113.7", "192.168.1.0/24"]
}
```

- **With Docker,** edit `master-data/moderation.json` in your checkout. `master-start.sh` creates it on the first run (from `master-data/moderation.example.json`) and mounts it into the container. Without Docker, run `python rsps.py master --moderation moderation.json`.
- **Changes apply within 5 seconds** of saving, with no restart. The log shows `moderation: N blocked name(s), N admin address(es)`, or a warning if the file isn't valid JSON (the previous settings stay in force).
- **`blocked_names`:** nobody but an admin can join or host on this master under these names, or take them in-game with `/nick`. Case, spaces and symbols are ignored, so `Rednd` also blocks `R e d_n.d`, and `*` matches anything: `*admin*` blocks `SuperAdmin1`.
- **`admins`:** IP addresses, or ranges like `192.168.1.0/24`, as the master sees them. An admin's own public IP works from outside. **On the master's own network,** the master sees you by your LAN address, so list that (or your whole LAN range).

**What admins can do,** on any server listed on this master:
- use reserved names
- join without the server's password (the launcher doesn't ask for it)
- join when the server is full

The host's log shows `joined … as a master admin` when one does.

**How it's enforced:** hosts get the reserved names from the master and refuse them when players join. An admin's launcher gets a one-time pass from the master for each join, which the host checks with the secret only it and the master share; the pass can't be reused for another join or another server.

**Limits:**
- Hosts and players need a launcher with moderation support; older ones ignore it.
- Admin passes come from the master, so they need the server to be listed there. Joining from the GUI's LAN list works when the host is also on the master; joining by IP or `rsps join lan:…` doesn't ask the master, so there's no pass, though hosts still refuse reserved names they've received from it.
- Hosts who run modified code can ignore it: moderation is for keeping names and access straight among people using RSPS normally, not a security boundary against a hostile host.

### Banning addresses

Admins get an **Admin** tab in the launcher, with **Bans** and **Customization** sub-tabs. It only appears when the master confirms your address is on its `admins` list, and the master checks that again for every change, so nobody else can make them.

- **The tab** lists every server's host and the players in each game, with the IP address the master would ban, and the current bans. Select a host or player to fill in their address, or type an address or range (like `198.51.100.0/24`).
- **Message:** add a message to a ban, and the banned person sees it (`banned from this master server: <message>`). Banning the same address again replaces its message.
- **A banned address** can't host (its servers come off the list immediately), see the server list, or join a server on this master. Players already in a game are disconnected within about 15 seconds. **Unban selected** lifts a ban.
- **Admins can't be banned,** so you can't lock yourself out: remove an address from `admins` first.
- **Where bans are kept:** `master-data/bans.json` (next to the moderation file), which you can also edit by hand. The master re-reads it within 5 seconds. A master run without `--moderation` keeps bans only until it restarts.
- **Limits:** players on a host's own LAN have no address the master can ban, and like the rest of moderation, bans need hosts and players on a launcher with this feature.

### Name colors

The Admin tab's **Customization** sub-tab gives names a custom color in chat and the RSPS player list, on every server on this master.

- **A color** is a hex value like `#FF4040` (or pick one with **Pick...**), or `rainbow`: each letter a different color, slowly cycling in the player list. The preview shows how it'll look.
- **Names are matched like reserved names:** case, spaces and symbols are ignored. Anyone using the name gets its color, so also add colored names to `blocked_names` to keep them yours.
- **Players see changes** within about 20 seconds. Other names keep their usual automatic colors.
- Colors are kept in `master-data/name_colors.json`, next to the moderation file. It needs hosts on a launcher with this feature.

## Troubleshooting

**`… answered with HTTP …, not the RSPS master API`.** Something other than the master answered, usually a web server's default page. Check the master URL: a master served over HTTPS needs `https://`, and the plain master listens on port 8780.

**`SSL: WRONG_VERSION_NUMBER` in the launcher, or `ERR_SSL_PROTOCOL_ERROR` in a browser, for just one player.** Their ISP or router is probably filtering HTTPS by hostname (T-Mobile's Web Guard does this, for example), and a new subdomain on a home IP is a typical victim. Nothing from them shows up in your web server's logs, while other players connect fine. To confirm, have them run:

```
curl -vk https://master.example.com/api/health
curl -vk --resolve example.com:443:<your-public-ip> https://example.com/api/health
```

If the first fails the handshake and the second completes it (your web server answers, even with an error page), the hostname is being filtered. The best fix is turning the filter off or using a VPN. If they can't, serve the master on a second HTTPS port too, which these filters usually don't inspect (not guaranteed):

1. Add `listen 8443 ssl;` next to `listen 443 ssl;` in the master's nginx block, then run `sudo nginx -t && sudo systemctl reload nginx`.
2. Forward **TCP 8443** on your router to the nginx machine.
3. The player sets their master URL to `https://master.example.com:8443`. P2P and relay still use UDP 8781, so nothing else changes.

**Hosting or joining broke after a Studio update.** Roblox doesn't document the flags RSPS launches Studio with (see [Studio launch details](#studio-launch-details)). To find the new ones:

1. Open any place in Studio → **Test** tab → **Clients and Servers** → **Start**.
2. Run `python rsps.py capture-args`, or click *Show running Studio args* in the GUI's Settings, to print Studio's real command lines.
3. Copy the flags into `server_args` / `client_args`, using the placeholders `{port}`, `{place}` and `{server}`, for example `python rsps.py config --set 'client_args=["-task","StartClient","-server","{server}","-port","{port}"]'`.

`python rsps.py config --reset` restores the defaults. When Studio closes, RSPS also prints the relevant lines from Studio's own log, such as place-loading errors.

**Roblox's menu button (or the chat and player list buttons) didn't load.** It's a Roblox startup glitch in Studio clients: Roblox's own menu sometimes starts before the server has sent it what it needs ("Invalid value for enum CreatorType" in Studio's log), and nothing in the game can restart it. Click **Rejoin** next to *Join*/*Leave* in the launcher: it restarts just your Studio window, while you stay connected and keep your name and voice chat. The game sees you leave and come back, so it saves and loads your progress as usual. On hosts running the RSPS plugin, the launcher notices the glitch in Studio's log and rejoins by itself, at most 3 times in a row.

**Windows:** allow both Studio and Python through Windows Firewall when prompted.

## Reference

### Studio launch details

| OS | Studio found at | Notes |
|---|---|---|
| Windows | `%LOCALAPPDATA%\Roblox\Versions\*\RobloxStudioBeta.exe` (newest), or the `roblox-studio:` handler | |
| macOS | `/Applications/RobloxStudio.app` or `~/Applications` | |
| Linux | `flatpak run org.vinegarhq.Vinegar <args>` (Vinegar passes the args straight to Studio) | place files are copied into `~/.var/app/org.vinegarhq.Vinegar/data/rsps/` so the sandbox can read them, then passed as `Z:\…` Wine paths |

Override the Studio command with `python rsps.py config --set 'studio_command=["/path/to/studio"]'`, or under Settings in the GUI.

RSPS launches Studio with these flags, taken from the command lines of Studio's own *Clients and Servers* windows (verified on Studio 0.750, December 2026):

```
server: -task StartServer -localProjectFile {place} -placeId 0 -universeId 0 -port {port}
        -creatorId 0 -creatorType 0 -placeVersion 0 -numTestServerPlayersUponStartup 0
client: -task StartClient -placeId 0 -universeId 0 -server {server} -port {port}
```

- The server takes `-localProjectFile`; the older `-localPlaceFile` fails with *"Cannot open place file for reading"*.
- **The server actually loads `server.rbxl`, not `{place}`.** It always opens `server.rbxl` in Studio's Roblox folder (`%LOCALAPPDATA%\Roblox` on Windows, the same folder inside the Vinegar prefix), the scratch copy Studio's own *Clients and Servers* test writes. So RSPS copies your place there before launching (`.rbxlx` works too). Without that, the server would run whatever you last play-tested.
- Studio's own clients also get `-rbxTransportPort`/`-rbxTransportToken` for a newer transport. Without them the client logs *"falling back from RbxTransport to RakNet"* and connects over RakNet, which is what RSPS tunnels.
- On Linux, if Vinegar is already running, `flatpak run` hands the launch to the existing instance and exits, so RSPS tracks Studio by its `-task`/`-port` flags rather than by the process it started.

### Ports

| Port | Protocol | Where | Purpose |
|---|---|---|---|
| 53640 | UDP | host | Studio server (`studio_port`) |
| 53641 | UDP | host | RSPS tunnel (`tunnel_port`) |
| 53642 | UDP | LAN | discovery beacons (`lan_port`) |
| 53643 | TCP | host, localhost only | API for the RSPS Studio plugin (`companion_port`) |
| 53650 | UDP | player, localhost only | where the Studio client connects (`client_local_port`) |
| 8780 | TCP | master | HTTP API, and a status page at `/` |
| 8781 | UDP | master | P2P introductions and relay |

### Master HTTP API

- `GET /api/servers`: list online servers.
- `GET /api/servers/{id}`: one server.
- Each listed server includes `admin`: whether the address asking is an admin on this master.
- `GET /api/health`: health check, including the master's UDP port and whether relay is on.
- `POST /api/servers`: register a server. Body: `{name, description, place, host_name, max_players, password: bool, modes, studio_port, tunnel_port, advertise_ip}`. Response: `{id, secret, your_ip, udp_port, relay, heartbeat_interval, blocked_names}`.
- `POST /api/servers/{id}/heartbeat`: body `{secret, players, roster}`; response `{ok, blocked_names, banned, kick, name_colors}`. Servers are dropped after 45 s without one.
- `POST /api/servers/{id}/admin`: body `{session}`. For an admin address, a pass `{exp, mac}` for that join; otherwise 403.
- Admin addresses only (otherwise 403): `GET /api/admin` (servers, their players' addresses, and bans), `POST /api/admin/ban` with `{ip, reason, name}`, `POST /api/admin/unban` with `{ip}`, and `POST /api/admin/color` with `{name, color}` (an empty color removes it).
- A banned address gets 403 with the ban message from `/api/servers`.
- `POST /api/servers/{id}/unregister`: body `{secret}`.

The UDP protocol is described at the top of `rsps/protocol.py`.

### Tests

```sh
python -m unittest discover -s tests -v
```

They run a master, a host and players over loopback, with a UDP echo server standing in for Studio, and cover the tunnel, P2P, relay, passwords, the plugin's API, the master's address handling, moderation, bans and player data (place rewriting, the save store, player ids).

### Limitations

- Studio's local server is a development tool, so expect play-test behaviour rather than a production Roblox server: no MarketplaceService, badges or cross-server messaging, and so on. (DataStores are covered by RSPS's own player data.)
- The tunnel and master are IPv4 only.
- Relay and P2P add about 9 bytes to each packet. RakNet's MTU discovery handles this.

## License

MIT. See [LICENSE](LICENSE).
