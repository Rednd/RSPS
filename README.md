# RSPS: cross-platform private servers for Roblox Studio

*RSPS = Roblox Studio Private Servers.*

RSPS turns Roblox Studio's built-in **local server** (the one behind *Test → Clients and Servers*) into a small private-server system:

- **Host**: start a Studio server for a `.rbxl` / `.rbxlx` place and advertise it.
- **Join**: find a server and open a Studio client connected to it.
- **Platforms**: Windows and macOS use the native Studio. Linux uses [Vinegar](https://vinegarhq.org) (Flatpak `org.vinegarhq.Vinegar`, or a `vinegar` binary on your PATH).
- **Discovery**: a central **master server** lists online servers, and hosts also broadcast on the **LAN**.
- **Connectivity**: **direct / port forwarding**, **P2P** (UDP hole punching), or **relay** through the master as a fallback.

It's pure Python 3.9+ with no extra packages. It includes a GUI (tkinter) and a CLI.

**No Python? Use the launchers.** `run-windows.bat`, `run-mac.command` and `run-linux.sh` work without Python installed. They pick a Python in this order:

1. A Python 3.9+ on your PATH. For the GUI it must also include tkinter.
2. A portable Python already in this folder's `python/` directory.
3. Otherwise they download a portable Python 3.12 ([python-build-standalone](https://github.com/astral-sh/python-build-standalone), about 30 MB) into `python/`, check its SHA-256, and use it.

The portable Python stays inside the project folder. Nothing is installed system-wide and your PATH isn't changed. To remove it, delete `python/`. The Windows download needs Windows 10 (1803) or newer.

The launcher downloads the build that matches the machine:
- **Windows:** x64 and ARM64.
- **macOS:** Apple Silicon (tested) and Intel (untested, but expected to work). On Apple Silicon it gets the native build even when Terminal runs under Rosetta.
- **Linux:** x86-64 (glibc) is tested.
  - **Untested; may or may not work:** ARM64, RISC-V, POWER (ppc64le) and IBM Z (s390x), plus x86-64 and ARM64 on musl distros such as Alpine.
  - The musl build has no tkinter, so the GUI needs the distro's Python there.

32-bit systems aren't supported. That includes 32-bit Raspberry Pi OS, even on a 64-bit Pi.

```
 Studio client ──UDP──▶ RSPS client tunnel ══ tunnel / P2P / relay ══▶ RSPS host tunnel ──UDP──▶ Studio server
 (127.0.0.1:53650)                              ▲                                    (127.0.0.1:53640)
                                                │  register / heartbeat / rendezvous
                                          RSPS master server (HTTP 8780, UDP 8781)
```

## Quick start

```sh
python rsps.py                 # GUI (or: run-windows.bat / run-mac.command / run-linux.sh)
python rsps.py detect          # which Studio install will be used, and the exact commands
```

**1. Run a master server** somewhere everyone can reach, such as a cheap VPS. Open TCP 8780 and UDP 8781.

```sh
python rsps.py master                              # run directly, or with Docker:
deploy/master-start.sh --domain rbx.rednd.xyz      # HTTPS on 443 (Caddy, automatic certificate) + UDP 8781
deploy/master-start.sh                             # or plain HTTP on 8780 + UDP 8781
deploy/master-stop.sh                              # stop (--purge also removes image, network, certificates)
```

`master-start.sh` rebuilds the image from your checkout and replaces the running container, so after a `git pull` you can re-run it to update. Containers restart automatically after a reboot. Logs: `docker logs -f rsps-master`, or `rsps-caddy` for the HTTPS proxy.

**Firewall:**
- With `--domain`: open TCP 80 and 443, plus UDP 8781. The DNS record must point straight at the server (Cloudflare: grey cloud / DNS only), and ports 80/443 must be free for Caddy.
- Without `--domain`: open TCP 8780 and UDP 8781.

Override ports with `HTTP_PORT=… UDP_PORT=…`.

Options for the master itself go after `--`. Without the `--`, the script rejects them as unknown options:

```sh
deploy/master-start.sh -- --trust-proxy                          # correct
deploy/master-start.sh --trust-proxy                             # wrong: "unknown option"
deploy/master-start.sh --domain rbx.rednd.xyz -- --no-relay      # script option first, then master options
```

You can run the scripts from the project folder (`deploy/master-start.sh`) or from inside `deploy/` (`./master-start.sh`). They find the project files either way.

<details>
<summary><b>Behind an existing nginx reverse proxy</b> (e.g. on another machine)</summary>

If nginx already handles HTTPS for your domain, don't use `--domain`. Its Caddy would compete with nginx for ports 80/443. Run the plain mode and trust nginx's forwarded IPs:

```sh
deploy/master-start.sh -- --trust-proxy
```

In nginx, proxy the domain to the master's HTTP port:

```nginx
server {
    server_name rbx.rednd.xyz;
    # ... your existing `listen 443 ssl` and certificate lines ...

    location / {
        proxy_pass http://<master-lan-ip>:8780;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;   # set it, don't append
    }
}
```

Use `$remote_addr`, not the usual `$proxy_add_x_forwarded_for`. The master trusts the first address in the header, and the append form would let a player fake theirs.

**UDP 8781 doesn't go through nginx.** Launchers send UDP to the same hostname as the master URL, so the packets arrive wherever `rbx.rednd.xyz` points:

- **nginx and the master behind the same router (same public IP):** forward **UDP 8781** on the router straight to the master machine.
- **nginx on a different public IP (e.g. a VPS):** UDP lands on the nginx machine. Relaying it with nginx's `stream` module hides players' real addresses from the master, which breaks P2P. Run the master on the nginx machine instead.

**Security:** with `--trust-proxy`, only nginx may reach port 8780; otherwise anyone could connect directly and fake their IP. Don't port-forward 8780, and if the master machine has a firewall, allow 8780 only from the nginx machine.

**Players whose network blocks the hostname (alternate HTTPS port):** some ISP or router content filters, such as T-Mobile's Web Guard, read the hostname in each HTTPS connection on port 443 and block names they don't recognise. A new subdomain on a home IP is a typical victim.

- **Symptoms:** the launcher shows `SSL: WRONG_VERSION_NUMBER`, browsers show `ERR_SSL_PROTOCOL_ERROR`, and nothing from the player shows up in nginx's logs. Other players, and the same player's phone on another network, connect fine.
- **To confirm,** have the player run these:
  ```
  curl -vk https://rbx.rednd.xyz/api/health
  curl -vk --resolve example.com:443:<your-public-ip> https://example.com/api/health
  ```
  If the first fails the handshake and the second completes it (your nginx answers, even with an error page), the hostname is being filtered.
- **Best fix:** the player turns off the filter in their ISP or router settings, or uses a VPN.
- **If they can't,** serve the master on a second HTTPS port as well. These filters usually inspect only port 443, though it isn't guaranteed.
  1. Add a listen line to the master's nginx block:
     ```nginx
     server {
         listen 443 ssl;
         listen 8443 ssl;          # alternate port for filtered players
         server_name rbx.rednd.xyz;
         # ... certificate and location lines unchanged ...
     }
     ```
  2. Run `sudo nginx -t && sudo systemctl reload nginx`.
  3. Forward **TCP 8443** on your router to the nginx machine.
  4. The affected player sets their master URL with the port:
     ```sh
     python rsps.py config --set master_url=https://rbx.rednd.xyz:8443
     ```
     Or, in the GUI, under *Settings → Master server URL*. P2P and relay still use UDP 8781 on the same hostname, so nothing else changes.

</details>

**Hosting on the master's own network:** if you also host games from the network the master runs on, the master only sees your LAN address. Outside players would get that address, so P2P can't reach you and joins fall back to relay. Tell the master its public IP:

```sh
deploy/master-start.sh -- --public-ip 172.124.186.95       # or: python rsps.py master --public-ip ...
```

- **Who gets which address:** outside players get the public IP for hosts on the master's network. Players on that network still get the LAN address, which matters if your router has no NAT loopback. It also works the other way round: a player on the master's network joining an outside host is introduced by the public IP.
- **Hostname instead of an IP:** `--public-ip` also takes a hostname, re-resolved every 5 minutes, which helps if your IP changes. The hostname must resolve to the *public* IP on the master's machine. A LAN DNS or hosts-file override (like `rbx.rednd.xyz → 192.168.x.x`) defeats it, and the master warns about this in its log.
- **Behind nginx:** combine it with `--trust-proxy`, for example `-- --trust-proxy --public-ip 172.124.186.95`.
- **P2P from outside:** this also relies on your router keeping the host's UDP port when it goes out to the internet, which most home routers do. If P2P still fails, relay takes over.

**2. Point launchers at it.** The default master is `https://rbx.rednd.xyz`, and the default display name is `Noob`. To use another master:

```sh
python rsps.py config --set master_url=http://your-vps:8780
python rsps.py config --set player_name=YourName
```

**Serving the master over HTTPS** (as `rbx.rednd.xyz` does):
- **Proxy:** `deploy/master-start.sh --domain …` sets this up for you. To do it yourself, put a reverse proxy (Caddy, nginx, …) in front of the master's HTTP port, and run the master with `--trust-proxy` so it sees players' real IPs.
- **UDP:** port **8781** must be reachable directly at the **same hostname**. Launchers send P2P rendezvous and relay traffic there. A proxy that only passes HTTP, such as Cloudflare's orange-cloud proxy, won't carry it.

**3. Host:**

```sh
python rsps.py host examples/baseplate.rbxlx --name "Friday build night" --password secret
# prints: advertised on master as id 3fa9c2d1; players can run: rsps join 3fa9c2d1
```

**4. Join:**

```sh
python rsps.py list                          # master + LAN
python rsps.py join 3fa9c2d1 --password secret
python rsps.py join lan:192.168.1.20         # LAN server (via the tunnel, so your name carries over)
python rsps.py join 203.0.113.7:53641        # host that port-forwarded its tunnel port
```

Everyone needs Roblox Studio installed and signed in. Joining players don't need the place file, because the server replicates the game to them.

## Connection modes

`--mode auto` (the default) tries `tunnel` if the host says it's port-forwarded, then `p2p`, then `relay`.

| Mode | Path | Host needs | Password enforced |
|---|---|---|---|
| `direct` | Studio client → host's Studio port | UDP **53640** forwarded (or same LAN) | no: Studio port is open |
| `tunnel` | via RSPS tunnel → host's tunnel port | UDP **53641** forwarded (or same LAN) | yes |
| `p2p` | master introduces peers, then UDP hole punching, direct traffic | nothing | yes |
| `relay` | all traffic through the master | nothing | yes |

- **P2P** works through most home routers. It fails when *both* sides are behind symmetric NAT or CGNAT. In that case `auto` falls back to relay.
- **Relay** uses the master's bandwidth. Run the master with `--no-relay` to disable it.
- **Port forwarding:** forward the **tunnel port, UDP 53641**. Then host with `--port-forwarded` (GUI: *I port-forwarded the UDP tunnel port*), optionally adding `--advertise-ip my.ddns.name`.
- **Don't forward Studio's port (UDP 53640).** A player can connect straight to it in `direct` mode, skipping the tunnel. That skips the password check, and the player also gets no RSPS name. Only forward 53640 for an open server where that doesn't matter.
- **Passwords** are checked by the host's tunnel with an HMAC challenge, so the password itself is never sent. They can't protect a forwarded Studio port, because Studio has no password of its own. If you set a password, don't forward 53640.

## Studio launch details

| OS | Studio found at | Notes |
|---|---|---|
| Windows | `%LOCALAPPDATA%\Roblox\Versions\*\RobloxStudioBeta.exe` (newest), or the `roblox-studio:` handler | allow Studio *and* Python through Windows Firewall when prompted |
| macOS | `/Applications/RobloxStudio.app/Contents/MacOS/RobloxStudio` or `~/Applications` | |
| Linux | `flatpak run org.vinegarhq.Vinegar <args>` (Vinegar passes the args straight to Studio) | place files are copied into `~/.var/app/org.vinegarhq.Vinegar/data/rsps/` so the sandbox can read them, then passed as `Z:\…` Wine paths |

Override the Studio command with `python rsps.py config --set 'studio_command=["/path/to/studio"]'`. The GUI has the same setting under Settings.

### Studio flags (undocumented: verified on Studio 0.750, Dec 2026)

RSPS launches Studio with:

```
server: -task StartServer -localProjectFile {place} -placeId 0 -universeId 0 -port {port}
        -creatorId 0 -creatorType 0 -placeVersion 0 -numTestServerPlayersUponStartup 0
client: -task StartClient -placeId 0 -universeId 0 -server {server} -port {port}
```

These come from the command lines of Studio's own *Test → Clients and Servers* windows. Note that the server takes `-localProjectFile`: the older `-localPlaceFile` now fails with *"Cannot open place file for reading"*. Studio's own client also gets `-rbxTransportPort`/`-rbxTransportToken` for its newer transport. Without them, the client logs *"falling back from RbxTransport to RakNet"* and connects over RakNet, which is what RSPS tunnels. Joining players don't need the place file.

**The server loads `server.rbxl`, not `{place}`.** A Studio server started this way ignores the file it's given and always opens `server.rbxl` in Studio's Roblox folder (`%LOCALAPPDATA%\Roblox` on Windows, the same folder inside the Vinegar prefix). That's the scratch copy Studio's own *Clients and Servers* test writes. So before launching, RSPS copies the chosen place there. `.rbxlx` files work too. Without the copy, a hosted server would run whatever place you last play-tested in Studio.

Roblox doesn't document these flags. If a Studio update breaks hosting or joining:

1. Open any place in Studio → **Test** tab → **Clients and Servers** → **Start**.
2. Run `python rsps.py capture-args`, or click *Show running Studio args* in the GUI, to print the real command lines.
3. Copy the flags into `server_args` / `client_args`, using the placeholders `{port}`, `{place}` and `{server}`. Example: `python rsps.py config --set 'client_args=["-task","StartClient","-server","{server}","-port","{port}"]'`

`python rsps.py config --reset` restores the defaults. When Studio closes, RSPS prints the relevant lines from Studio's own log, such as place-loading errors.

Linux note: if Vinegar is already running, `flatpak run` hands the launch to the existing instance and exits. RSPS therefore tracks the Studio process by its `-task`/`-port` flags, not by the process it spawned.

## Chat and player names (companion)

Studio's local servers don't deliver chat: messages reach the server but never arrive, even in Studio's own *Clients and Servers* test. Studio also always names players `Player1`, `Player2` and so on. RSPS's **companion** fixes both:

- **Chat** is relayed through the server and shown in the normal chat window and as speech bubbles. Each player sees each message once.
- **Names:** each player gets their RSPS display name (`player_name`, or `rsps join --as NAME`), shown above their character, in chat, and in a replacement player list (Tab toggles it). `/nick <name>` renames you in-game.
- **Host log:** chat appears in the host's log.
- **Leaving:** when a player clicks *Leave* (or their launcher disconnects), the host tells the plugin, which removes them from the server within about a second. Without the companion, Studio keeps the player's character until their connection times out, because the closed client never says goodbye.

**Without the plugin, connections still work.** Passwords, tunnelling, P2P, relay, the server list and LAN discovery are all handled by the RSPS launcher, not by Studio. What you lose is chat, names, the player list, `/nick`, instant removal on Leave, and the `--studio-output` mirror. Only the host needs the plugin; joining players don't.

**How it gets into the game:** when hosting, RSPS installs a small Studio plugin, `RSPSCompanion.rbxmx`, into Studio's local plugin folder. In each Studio server it asks the local RSPS host, over HTTP on `127.0.0.1:53643`, whether it's an RSPS-hosted server. If it is, the plugin injects the companion scripts at runtime and fetches each player's name. In every other Studio session (editing, your own play tests) nobody answers, and the plugin does nothing. Your place files are never modified.

- Turn it off with `rsps host --no-companion`, or the GUI checkbox.
- Manage the plugin with `rsps companion install|remove`.
- To add the companion to a place by hand (for a host without the plugin), use `rsps companion export RSPSCompanion.rbxmx` and insert the file into ServerScriptService.

**Limitations:**
- Players are matched to names in the order they join, because Studio doesn't expose player addresses. If two players join within the same second, their names may be swapped; `/nick` fixes it.
- Chat bypasses Roblox's text filter. That's fine among friends on a private server, but never publish a game containing the companion.
- The companion replaces `TextChatService.OnIncomingMessage` and blocks default delivery on `RBXGeneral`. A game that relies on its own chat callbacks may behave differently.

**Debugging:** `rsps host --studio-output` mirrors the Output (prints, warnings, script errors) of the Studio server and every player into the host log.

## Voice chat (experimental)

Proximity voice chat built into the launcher. It doesn't use Roblox's voice chat: that only works in published games on Roblox's servers.

**How it works:**
- **Path:** each player's launcher sends mic audio over its existing RSPS connection (tunnel, P2P or relay), and the host forwards it to the other players. Direct mode has no voice, because it bypasses RSPS.
- **Proximity:** the RSPS Studio plugin reports where each character is, and the host turns each speaker down with distance. Voice is at full volume within 15 studs and silent at 80 studs (`voice_range`). Without the plugin, everyone hears everyone at full volume.
- **Bandwidth:** about 110 kbit/s per person talking, and nothing while silent. The audio is 24 kHz mono, using a simple built-in codec.
- **Echo:** use headphones. There's no echo cancellation, so speakers would feed back into your mic.

**Setup:**
- **Each player installs the audio package once:** `rsps voice-setup`, or the GUI's *Install voice* button. It installs `sounddevice` into this project's `vendor/` folder, not system-wide. On Linux you also need your distro's PortAudio (`sudo apt install libportaudio2`, `sudo pacman -S portaudio`, …).
- **Hosts:** voice is on by default. Turn it off with `rsps host --no-voice`, or untick *Proximity voice chat* in the GUI. Change the range with `--voice-range STUDS`.
- **Players:** voice is on by default when the host allows it. Use `rsps join --no-voice` or `--mute`, or the GUI's *Voice chat* and *Mute mic* boxes. The status beside them shows who's talking.
- **In-game mic button:** players in voice chat get a round mic button in the topbar, beside Roblox's chat button, using Roblox's own mic icons (a red slash when muted). It mutes your own mic and stays in sync with the launcher's *Mute mic* box. It comes from the host's RSPS Studio plugin, so players don't need the plugin themselves. Studio clients can't make web requests, so a click goes through the server: the plugin passes it to the host's launcher, which tells your launcher over the RSPS connection. It takes a moment to change, and both launchers need this version.
- **Mic sensitivity:** if background noise keeps your mic sending, raise `voice_threshold` (default 400) in Settings or with `rsps config --set voice_threshold=800`.
- **Relay:** relayed voice needs a master running this version. Older masters drop the voice packets.

**Tested:** voice between Linux and Windows players over the internet. macOS audio is untested.

## What joiners can see and save

Players join with a full copy of Roblox Studio, not the Roblox player app. Their window keeps Studio's interface (Explorer, Properties, the File menu), and RSPS can't hide it or block saving: Studio has no setting for either, and plugins can't disable built-in panels or menus. Even on real Roblox servers, players can save whatever reaches their computer.

What protects a host is what never reaches the joiners:

| Location | Sent to joiners? |
|---|---|
| `ServerScriptService` (server scripts) | **No**: runs only on the host |
| `ServerStorage` | **No** |
| `Workspace` (the map, parts, models) | Yes: a joiner can save it |
| `ReplicatedStorage`, `ReplicatedFirst` | Yes |
| `StarterPlayer`, `StarterGui`, `StarterPack` and LocalScripts | Yes, including the source of client scripts |
| `Lighting`, `SoundService`, `Teams` and other replicated services | Yes |

**Practical advice for hosts:**
- Keep game logic in server `Script`s in **ServerScriptService**, and keep client scripts limited to input and UI.
- Store anything you don't want copied in **ServerStorage**, such as unreleased maps, models and tools. Clone it into the Workspace only when it's needed.
- Assume anything a player can see in the game can be saved.

## Ports

| Port | Proto | Who | Purpose |
|---|---|---|---|
| 53640 | UDP | host | Studio server (`studio_port`) |
| 53641 | UDP | host | RSPS tunnel (`tunnel_port`) |
| 53642 | UDP | LAN | discovery beacons (`lan_port`) |
| 53643 | TCP | host, localhost only | companion API for the RSPS Studio plugin (`companion_port`) |
| 53650 | UDP | client, localhost only | where the Studio client connects (`client_local_port`) |
| 8780 | TCP | master | HTTP API + status page at `/` |
| 8781 | UDP | master | P2P rendezvous and relay |

## Master HTTP API

- `GET /api/servers`: list online servers.
- `GET /api/servers/{id}`: details for one server.
- `GET /api/health`: health check.
- `POST /api/servers`: register a server. The body is `{name, description, place, max_players, password: bool, modes, studio_port, tunnel_port, advertise_ip}`, and the response is `{id, secret, your_ip, udp_port}`.
- `POST /api/servers/{id}/heartbeat`: body `{secret, players}`. Servers are dropped after 45 s without a heartbeat.
- `POST /api/servers/{id}/unregister`: body `{secret}`.

The UDP protocol is documented at the top of `rsps/protocol.py`.

## Tests

```sh
python -m unittest tests.test_e2e -v
```

The tests run a master, a host and clients over loopback, with a UDP echo server standing in for Studio. They cover tunnel, P2P, relay, a wrong password, and two clients on one server.

## Limitations

- Studio's local server is a development tool. Expect Studio's play-test behaviour, not production Roblox servers: no DataStores without API access, no MarketplaceService, and so on.
- The tunnel and master are IPv4 only.
- Relay and P2P add a small header to each packet, about 9 bytes. RakNet's MTU discovery handles this.

## License

MIT. See [LICENSE](LICENSE).
