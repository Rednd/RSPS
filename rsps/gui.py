"""Tkinter launcher: browse servers, host a place, edit settings."""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import config as C
from . import lan
from . import studio
from .services import HostOptions, JoinTarget, MasterAPI, MasterError, resolve_target, run_host, run_join


class AsyncRunner:
    """Runs an asyncio loop in a background thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def event(self) -> asyncio.Event:
        return self.submit(self._mk_event()).result()

    @staticmethod
    async def _mk_event():
        return asyncio.Event()

    def set(self, ev: asyncio.Event):
        self.loop.call_soon_threadsafe(ev.set)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = C.load()
        self.runner = AsyncRunner()
        self.logq: queue.Queue[str] = queue.Queue()
        # Tk may only be used from the main thread (macOS's Tk crashes the whole app
        # otherwise), so worker threads hand UI work over through this queue.
        self.uiq: queue.Queue = queue.Queue()
        self.host_job = self.host_stop = None
        self.join_job = self.join_stop = None
        self.join_rejoin = None
        self.servers: dict[str, dict] = {}

        root.title("RSPS - Roblox Studio private servers")
        # big enough that every tab's buttons show, but never taller than the screen
        height = min(800, root.winfo_screenheight() - 80)
        root.geometry(f"1000x{height}")
        root.minsize(820, min(660, height))

        pane = ttk.PanedWindow(root, orient="vertical")
        pane.pack(fill="both", expand=True, padx=6, pady=6)
        nb = ttk.Notebook(pane)
        pane.add(nb, weight=3)
        self._build_browse(nb)
        self._build_host(nb)
        self._build_settings(nb)
        self._build_admin(nb)

        logframe = ttk.LabelFrame(pane, text="Log")
        pane.add(logframe, weight=1)
        self.logtext = tk.Text(logframe, height=8, state="disabled", wrap="word")
        sb = ttk.Scrollbar(logframe, command=self.logtext.yview)
        self.logtext.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.logtext.pack(fill="both", expand=True)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._drain_log)
        self.log(f"config: {C.config_path()}")
        try:
            self.log("Studio: " + studio.detect(self.cfg).describe())
        except studio.StudioNotFound as e:
            self.log(f"Studio not found: {e}")
        root.after(300, self.refresh)

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str):
        self.logq.put(time.strftime("[%H:%M:%S] ") + msg)

    def ui(self, fn, *args):
        """Run fn(*args) on the Tk thread. Safe to call from any thread."""
        self.uiq.put((fn, args))

    def _drain_log(self):
        while True:
            try:
                fn, args = self.uiq.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception as e:  # keep the UI loop alive
                self.log(f"UI error: {e}")
        while True:
            try:
                line = self.logq.get_nowait()
            except queue.Empty:
                break
            self.logtext.configure(state="normal")
            self.logtext.insert("end", line + "\n")
            self.logtext.see("end")
            self.logtext.configure(state="disabled")
        self._update_buttons()
        self.voice_status.configure(text=self.voice_ctl.status())
        if self.voice_ctl.engine and self.voice_mute.get() != bool(self.voice_ctl.muted):
            self.voice_mute.set(bool(self.voice_ctl.muted))   # changed by the in-game mic button
        self._sync_voice_settings()
        self.root.after(150, self._drain_log)

    def _update_buttons(self):
        hosting = self.host_job is not None and not self.host_job.done()
        joined = self.join_job is not None and not self.join_job.done()
        self.host_btn.configure(text="Stop hosting" if hosting else "Start hosting")
        self.join_btn.configure(text="Leave" if joined else "Join")
        self.rejoin_btn.configure(state="normal" if joined else "disabled")

    def _install_voice(self):
        from . import voice
        threading.Thread(target=voice.install_deps, args=(self.log,), daemon=True).start()

    def _job_done(self, fut, what):
        exc = fut.exception()
        if exc:
            self.log(f"{what} failed: {exc}")

    # ------------------------------------------------------------------ browse tab
    def _build_browse(self, nb):
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text="Browse")
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="left")
        self.status = ttk.Label(top, text="")
        self.status.pack(side="left", padx=10)

        cols = ("name", "place", "players", "pass", "modes", "address")
        self.tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        for c, w in zip(cols, (220, 140, 70, 50, 160, 160)):
            self.tree.heading(c, text=c.title())
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, pady=6)
        self.tree.bind("<Double-1>", lambda e: self.toggle_join())

        bottom = ttk.Frame(f)
        bottom.pack(fill="x")
        ttk.Label(bottom, text="Mode").pack(side="left")
        self.join_mode = ttk.Combobox(bottom, values=["auto", "direct", "tunnel", "p2p", "relay"],
                                      width=8, state="readonly")
        self.join_mode.set("auto")
        self.join_mode.pack(side="left", padx=4)
        ttk.Label(bottom, text="Password").pack(side="left", padx=(10, 0))
        self.join_pw = ttk.Entry(bottom, show="*", width=14)
        self.join_pw.pack(side="left", padx=4)
        self.join_btn = ttk.Button(bottom, text="Join", command=self.toggle_join)
        self.join_btn.pack(side="right")
        # restarts just the Studio window (stays connected): for when Roblox's menu didn't load
        self.rejoin_btn = ttk.Button(bottom, text="Rejoin", command=self.rejoin, state="disabled")
        self.rejoin_btn.pack(side="right", padx=(0, 4))

        # voice chat (experimental)
        from .voice import VoiceControl
        # mute is applied when joining; sensitivity and volume (Settings tab) apply live
        self.voice_ctl = VoiceControl(threshold=float(self.cfg["voice_threshold"]),
                                      volume=self.cfg["voice_volume"], mic_volume=self.cfg["voice_mic_volume"])
        vrow = ttk.Frame(f)
        vrow.pack(fill="x", pady=(6, 0))
        self.voice_on = tk.BooleanVar(value=bool(self.cfg["voice_chat"]))
        self.voice_mute = tk.BooleanVar(value=bool(self.cfg["voice_join_muted"]))
        ttk.Checkbutton(vrow, text="Voice chat (experimental)", variable=self.voice_on).pack(side="left")
        ttk.Checkbutton(vrow, text="Mute mic", variable=self.voice_mute,
                        command=lambda: setattr(self.voice_ctl, "muted", self.voice_mute.get())).pack(side="left",
                                                                                                    padx=8)
        ttk.Button(vrow, text="Install voice", command=self._install_voice).pack(side="left")
        self.voice_status = ttk.Label(vrow, text="", foreground="gray")
        self.voice_status.pack(side="left", padx=8)

        manual = ttk.Frame(f)
        manual.pack(fill="x", pady=(6, 0))
        ttk.Label(manual, text="Direct connect (IP[:tunnel port] or server id):").pack(side="left")
        self.manual = ttk.Entry(manual, width=28)
        self.manual.pack(side="left", padx=4)
        ttk.Button(manual, text="Connect", command=self.join_manual).pack(side="left")

    def refresh(self):
        self.status.configure(text="searching...")
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        found, errors = {}, []
        api = MasterAPI(self.cfg["master_url"])
        try:
            for s in api.list():
                found["m:" + s["id"]] = {**s, "source": "master"}
        except MasterError as e:
            errors.append(str(e))
        try:
            admin = api.admin_view()      # refused unless the master lists this address as an admin
        except MasterError:
            admin = None
        self.ui(self._show_admin, admin)
        try:
            for s in lan.scan(2.5, self.cfg["lan_port"]):
                found[f"l:{s['address']}:{s.get('tunnel_port')}"] = {
                    **s, "source": "lan", "players": "?", "modes": ["lan"]}
        except OSError as e:
            errors.append(f"LAN: {e}")
        self.ui(self._show_servers, found, errors)

    def _show_servers(self, found, errors):
        self.servers = found
        self.tree.delete(*self.tree.get_children())
        for key, s in found.items():
            self.tree.insert("", "end", iid=key, values=(
                s.get("name", "?"), s.get("place", ""), f"{s.get('players', '?')}/{s.get('max_players', '?')}",
                "yes" if s.get("password") else "", ", ".join(s.get("modes", [])), s.get("address", "")))
        msg = f"{len(found)} server(s)"
        if errors:
            msg += "  |  " + "; ".join(errors)
        self.status.configure(text=msg)

    # ------------------------------------------------------------------ admin tab
    # Shown only while the master confirms this computer's address is one of its admins;
    # the master checks that again for every ban and unban.
    def _build_admin(self, nb):
        self.nb = nb
        f = self.admin_tab = ttk.Frame(nb, padding=8)
        nb.add(f, text="Admin")
        nb.hide(f)
        self.admin_shown = False
        self.admin_pick = ("", "")   # (ip, name) of the selected host, player or ban

        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="left")
        self.admin_status = ttk.Label(top, text="")
        self.admin_status.pack(side="left", padx=10)

        # sub-tabs: Bans first, then Customization
        sub = ttk.Notebook(f)
        sub.pack(fill="both", expand=True, pady=(8, 0))
        bans = ttk.Frame(sub, padding=6)
        sub.add(bans, text="Bans")
        custom = ttk.Frame(sub, padding=6)
        sub.add(custom, text="Customization")
        self._build_customization(custom)

        ttk.Label(bans, text="Hosts and players (select one to fill in its address)").pack(anchor="w", pady=(4, 0))
        cols = ("who", "name", "server", "ip", "via")
        self.people = ttk.Treeview(bans, columns=cols, show="headings", selectmode="browse", height=7)
        for c, w in zip(cols, (60, 150, 200, 150, 70)):
            self.people.heading(c, text={"ip": "IP address"}.get(c, c.title()))
            self.people.column(c, width=w, anchor="w")
        self.people.pack(fill="both", expand=True, pady=4)
        self.people.bind("<<TreeviewSelect>>", self._admin_pick)

        form = ttk.Frame(bans)
        form.pack(fill="x", pady=4)
        ttk.Label(form, text="IP or range").pack(side="left")
        self.ban_ip = ttk.Entry(form, width=18)
        self.ban_ip.pack(side="left", padx=4)
        ttk.Label(form, text="Message").pack(side="left", padx=(8, 0))
        self.ban_reason = ttk.Entry(form)
        self.ban_reason.pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(form, text="Ban", command=self._ban).pack(side="left")

        ttk.Label(bans, text="Bans (banning an address again replaces its message)").pack(anchor="w", pady=(8, 0))
        cols = ("ip", "name", "reason", "at")
        self.bans_tree = ttk.Treeview(bans, columns=cols, show="headings", selectmode="browse", height=5)
        for c, w, t in zip(cols, (150, 130, 300, 130), ("IP address", "Name", "Message", "When")):
            self.bans_tree.heading(c, text=t)
            self.bans_tree.column(c, width=w, anchor="w")
        self.bans_tree.pack(fill="both", expand=True, pady=4)
        self.bans_tree.bind("<<TreeviewSelect>>", self._ban_pick)
        ttk.Button(bans, text="Unban selected", command=self._unban).pack(anchor="e")

    def _build_customization(self, f):
        ttk.Label(f, text="Custom name colors, shown in chat and the player list on every server on this master. "
                          "Anyone using the name gets the color, so reserve names you color in blocked_names.",
                  wraplength=760, justify="left").pack(anchor="w")
        cols = ("name", "color")
        self.colors_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse", height=8)
        for c, w, t in zip(cols, (220, 160), ("Name", "Color")):
            self.colors_tree.heading(c, text=t)
            self.colors_tree.column(c, width=w, anchor="w")
        self.colors_tree.pack(fill="both", expand=True, pady=6)
        self.colors_tree.bind("<<TreeviewSelect>>", self._color_pick)

        form = ttk.Frame(f)
        form.pack(fill="x", pady=4)
        ttk.Label(form, text="Name").pack(side="left")
        self.color_name = ttk.Combobox(form, width=20)
        self.color_name.pack(side="left", padx=4)
        ttk.Label(form, text="Color").pack(side="left", padx=(8, 0))
        self.color_value = ttk.Entry(form, width=10)
        self.color_value.pack(side="left", padx=4)
        ttk.Button(form, text="Pick...", command=self._choose_color).pack(side="left")
        ttk.Button(form, text="Rainbow", command=lambda: self._set_color_field("rainbow")).pack(side="left", padx=4)
        for w in (self.color_name, self.color_value):
            w.bind("<KeyRelease>", lambda e: self._preview_color())
        self.color_name.bind("<<ComboboxSelected>>", lambda e: self._preview_color())

        prev = ttk.Frame(f)
        prev.pack(fill="x", pady=4)
        ttk.Label(prev, text="Preview").pack(side="left")
        self.color_preview = tk.Text(prev, height=1, width=32, bg="#1E1E1E", relief="flat", padx=8, pady=4,
                                     font=("TkDefaultFont", 12, "bold"), state="disabled", cursor="arrow")
        self.color_preview.pack(side="left", padx=6)
        ttk.Button(prev, text="Set color", command=self._apply_color).pack(side="right")
        ttk.Button(prev, text="Remove selected", command=self._remove_color).pack(side="right", padx=4)
        ttk.Label(f, foreground="gray", text="Colors are #RRGGBB hex values (like #FF4040) or rainbow. "
                                            "Players see changes within a few seconds.").pack(anchor="w")

    def _set_color_field(self, value):
        self.color_value.delete(0, "end")
        self.color_value.insert(0, value)
        self._preview_color()

    def _choose_color(self):
        from tkinter import colorchooser
        current = self.color_value.get().strip()
        _rgb, hexcolor = colorchooser.askcolor(color=current if current.startswith("#") else None,
                                               title="Name color")
        if hexcolor:
            self._set_color_field(hexcolor.upper())

    def _preview_color(self):
        from . import protocol as P
        name = self.color_name.get().strip() or "Name"
        color = P.clean_color(self.color_value.get())
        t = self.color_preview
        t.configure(state="normal")
        t.delete("1.0", "end")
        if color == "rainbow":
            import colorsys
            for i, ch in enumerate(name):
                r, g, b = colorsys.hsv_to_rgb(i / max(len(name), 1), 0.7, 1)
                tag = f"c{i}"
                t.tag_configure(tag, foreground=f"#{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}")
                t.insert("end", ch, tag)
        else:
            t.tag_configure("one", foreground=color or "#FFFFFF")
            t.insert("end", name, "one")
        t.configure(state="disabled")

    def _color_pick(self, _event=None):
        sel = self.colors_tree.selection()
        if sel:
            name, color = self.colors_tree.item(sel[0], "values")
            self.color_name.set(name)
            self._set_color_field(color)

    def _apply_color(self):
        from . import protocol as P
        name, color = self.color_name.get().strip(), P.clean_color(self.color_value.get())
        if not name:
            messagebox.showinfo("Name color", "Type or pick a name.")
            return
        if not color:
            messagebox.showinfo("Name color", "Use a #RRGGBB hex color (like #FF4040), Pick..., or Rainbow.")
            return
        api = MasterAPI(self.cfg["master_url"])
        self._admin_call(f"name color of {name}: {color}", api.set_color, name, color)

    def _remove_color(self):
        sel = self.colors_tree.selection()
        if not sel:
            messagebox.showinfo("Name color", "Select a name first.")
            return
        name = self.colors_tree.item(sel[0], "values")[0]
        api = MasterAPI(self.cfg["master_url"])
        self._admin_call(f"removed the name color of {name}", api.set_color, name, "")

    def _show_admin(self, data):
        if data is None:
            if self.admin_shown:
                self.nb.hide(self.admin_tab)
                self.admin_shown = False
            return
        if not self.admin_shown:
            self.nb.add(self.admin_tab)
            self.admin_shown = True
            self.log("this master lists you as an admin: see the Admin tab")
        self.people.delete(*self.people.get_children())
        for s in data.get("servers", []):
            self.people.insert("", "end", values=("host", s.get("host_name", ""), s.get("name", ""),
                                                  s.get("host_ip", ""), ""))
            for p in s.get("players", []):
                self.people.insert("", "end", values=("player", p.get("name", ""), s.get("name", ""),
                                                      p.get("ip") or "(on the host's LAN)", p.get("via", "")))
        self.bans_tree.delete(*self.bans_tree.get_children())
        for b in data.get("bans", []):
            self.bans_tree.insert("", "end", iid=b["ip"], values=(b["ip"], b.get("name", ""), b.get("reason", ""),
                                                                  b.get("at", "")))
        self.admin_status.configure(text=f"admin on {self.cfg['master_url']} (it sees you as {data.get('you')})")
        self.colors_tree.delete(*self.colors_tree.get_children())
        for i, c in enumerate(data.get("name_colors", [])):
            tag = f"color{i}"
            fg = c["color"] if c["color"].startswith("#") else "#FFD24A"
            self.colors_tree.tag_configure(tag, foreground=fg, background="#1E1E1E")
            self.colors_tree.insert("", "end", values=(c["name"], c["color"]), tags=(tag,))
        names = {s.get("host_name", "") for s in data.get("servers", [])}
        names |= {p.get("name", "") for s in data.get("servers", []) for p in s.get("players", [])}
        self.color_name.configure(values=sorted(n for n in names if n))

    def _admin_pick(self, _event=None):
        sel = self.people.selection()
        if not sel:
            return
        _who, name, _server, ip, _via = self.people.item(sel[0], "values")
        self.admin_pick = (ip, name)
        self.ban_ip.delete(0, "end")
        if not ip.startswith("("):
            self.ban_ip.insert(0, ip)

    def _ban_pick(self, _event=None):
        sel = self.bans_tree.selection()
        if sel:
            ip, name, reason, _at = self.bans_tree.item(sel[0], "values")
            self.admin_pick = (ip, name)
            self.ban_ip.delete(0, "end")
            self.ban_ip.insert(0, ip)
            self.ban_reason.delete(0, "end")
            self.ban_reason.insert(0, reason)

    def _admin_call(self, what, fn, *args):
        def work():
            try:
                fn(*args)
                self.log(what)
            except MasterError as e:
                self.ui(messagebox.showerror, "Admin", str(e))
            self.ui(self.refresh)
        threading.Thread(target=work, daemon=True).start()

    def _ban(self):
        ip, reason = self.ban_ip.get().strip(), self.ban_reason.get().strip()
        if not ip:
            messagebox.showinfo("Ban", "Select a host or player, or type an IP address.")
            return
        if not messagebox.askyesno("Ban", f"Ban {ip} from hosting and joining on this master?"
                                   + (f"\n\nThey'll see: {reason}" if reason else "")):
            return
        api = MasterAPI(self.cfg["master_url"])
        name = self.admin_pick[1] if self.admin_pick[0] == ip else ""   # only if still the selected one
        self._admin_call(f"banned {ip}" + (f": {reason}" if reason else ""), api.ban, ip, reason, name)

    def _unban(self):
        sel = self.bans_tree.selection()
        if not sel:
            messagebox.showinfo("Unban", "Select a ban first.")
            return
        api = MasterAPI(self.cfg["master_url"])
        self._admin_call(f"unbanned {sel[0]}", api.unban, sel[0])

    def toggle_join(self):
        if self.join_job and not self.join_job.done():
            self.runner.set(self.join_stop)
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Join", "Select a server first.")
            return
        s = self.servers[sel[0]]
        mode = self.join_mode.get()
        if s["source"] == "lan":
            target = JoinTarget(s["address"], s.get("studio_port", self.cfg["studio_port"]),
                                s.get("tunnel_port", self.cfg["tunnel_port"]), name=s.get("name", ""),
                                password_required=False)   # hosts let their own LAN in without it
            # the same server on the master: its admins get their pass for this LAN join too
            listed = self.servers.get(f"m:{s.get('server_id')}")
            if listed and listed.get("admin"):
                target.server_id, target.admin, target.password_required = listed["id"], True, False
            if mode == "auto":
                mode = "tunnel"  # carries your name/password; 'direct' bypasses RSPS entirely
        else:
            target = JoinTarget.from_master(s)
        self._start_join(target, mode)

    def rejoin(self):
        if self.join_job and not self.join_job.done() and self.join_rejoin:
            self.runner.set(self.join_rejoin)

    def join_manual(self):
        text = self.manual.get().strip()
        if not text:
            return
        mode = self.join_mode.get()  # read Tk state here, not in the worker

        def work():
            try:
                t = resolve_target(text, self.cfg)
            except MasterError as e:
                self.log(str(e))
                return
            self.ui(self._start_join, t, mode)
        threading.Thread(target=work, daemon=True).start()

    def _start_join(self, target: JoinTarget, mode: str):
        if self.join_job and not self.join_job.done():
            return
        pw = self.join_pw.get()
        if target.password_required and not pw:
            messagebox.showwarning("Join", "This server needs a password.")
            return
        self.log(f"joining {target.name or target.address} (mode {mode})")
        self.join_stop = self.runner.event()
        if self.cfg["voice_join_muted"]:
            self.voice_mute.set(True)          # every join starts muted
        self.voice_ctl.muted = self.voice_mute.get()
        self.join_rejoin = self.runner.event()
        self.join_job = self.runner.submit(run_join(target, self.cfg, mode, pw, self.log,
                                                    stop_event=self.join_stop, rejoin_event=self.join_rejoin,
                                                    voice_control=self.voice_ctl if self.voice_on.get() else None))
        self.join_job.add_done_callback(lambda f: self._job_done(f, "join"))

    # ------------------------------------------------------------------ host tab
    def _build_host(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Host")
        self.h = {}

        def row(r, label, widget):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=3)
            widget.grid(row=r, column=1, sticky="we", pady=3)
            return widget

        f.columnconfigure(1, weight=1)
        place = ttk.Frame(f)
        self.h["place"] = ttk.Entry(place)
        self.h["place"].pack(side="left", fill="x", expand=True)
        ttk.Button(place, text="Browse...", command=self._pick_place).pack(side="left", padx=4)
        row(0, "Place file (.rbxl)", place)
        self.h["name"] = row(1, "Server name", ttk.Entry(f))
        self.h["name"].insert(0, f"{self.cfg['player_name']}'s server")
        self.h["description"] = row(2, "Description", ttk.Entry(f))
        self.h["password"] = row(3, "Password (optional)", ttk.Entry(f, show="*"))
        self.h["max"] = row(4, "Max players", ttk.Spinbox(f, from_=1, to=50, width=6))
        self.h["max"].set(8)
        self.h["motd"] = row(5, "Message to players", ttk.Entry(f))

        opts = ttk.LabelFrame(f, text="Reachability", padding=6)
        opts.grid(row=6, column=0, columnspan=2, sticky="we", pady=8)
        self.hv = {k: tk.BooleanVar(value=v) for k, v in
                   (("master", True), ("lan", True), ("p2p", True), ("relay", True), ("forwarded", False),
                    ("no_studio", False), ("companion", True), ("voice", True), ("saves", True))}
        for i, (k, text) in enumerate((
                ("master", "Advertise on master server"),
                ("lan", "Broadcast on LAN"),
                ("p2p", "Allow P2P (NAT hole punching)"),
                ("relay", "Allow relay through master (fallback)"),
                ("forwarded", "I port-forwarded the UDP tunnel port"),
                ("no_studio", "Don't launch Studio (a Studio server is already running)"),
                ("companion", "Chat + player names (installs the RSPS Studio plugin)"),
                ("voice", "Proximity voice chat (experimental)"),
                ("saves", "Save player data (DataStores) on this PC"))):
            ttk.Checkbutton(opts, text=text, variable=self.hv[k]).grid(row=i // 2, column=i % 2, sticky="w", padx=4)

        self._restore_host(self.cfg.get("host_last") or {})

        self.host_btn = ttk.Button(f, text="Start hosting", command=self.toggle_host)
        self.host_btn.grid(row=7, column=1, sticky="e")
        ttk.Label(f, foreground="gray", wraplength=700, justify="left", text=(
            "Port forwarding: forward the tunnel port, UDP {t}, to this computer. Don't forward Studio's "
            "port (UDP {s}): it has no password, so anyone could join straight to Studio, skipping the "
            "password check, names and chat. Players joining through the tunnel get all of those.").format(
            s=self.cfg["studio_port"], t=self.cfg["tunnel_port"])).grid(row=8, column=0, columnspan=2, sticky="w",
                                                                        pady=8)

    HOST_FIELDS = ("place", "name", "description", "password", "max", "motd")

    def _restore_host(self, last: dict):
        """Fill the Host tab with the settings last used to start hosting."""
        for k in ("place", "name", "description", "password", "motd"):
            if isinstance(last.get(k), str):
                self.h[k].delete(0, "end")
                self.h[k].insert(0, last[k])
        if isinstance(last.get("max"), (str, int)) and str(last["max"]).isdigit():
            self.h["max"].set(int(last["max"]))
        for k, var in self.hv.items():
            if isinstance(last.get(k), bool):
                var.set(last[k])

    def _remember_host(self):
        """Save the Host tab to the config, so it's filled in the same way next time."""
        last = {k: self.h[k].get() for k in self.HOST_FIELDS}
        last.update({k: v.get() for k, v in self.hv.items()})
        if last == self.cfg.get("host_last"):
            return
        self.cfg["host_last"] = last
        saved = C.load()        # change only this key in the file, keep the rest as it is on disk
        saved["host_last"] = last
        try:
            C.save(saved)
        except OSError as e:
            self.log(f"couldn't save the host settings: {e}")

    def _pick_place(self):
        p = filedialog.askopenfilename(filetypes=[("Roblox place", "*.rbxl *.rbxlx"), ("All files", "*")])
        if p:
            self.h["place"].delete(0, "end")
            self.h["place"].insert(0, p)

    def toggle_host(self):
        if self.host_job and not self.host_job.done():
            self.runner.set(self.host_stop)
            return
        place = self.h["place"].get().strip()
        if not place and not self.hv["no_studio"].get():
            messagebox.showwarning("Host", "Choose a place file, or tick \"Don't launch Studio\".")
            return
        try:
            maxp = int(self.h["max"].get())
        except ValueError:
            maxp = 8
        self._remember_host()
        opts = HostOptions(
            place=None if self.hv["no_studio"].get() else place,
            name=self.h["name"].get().strip() or "My server", description=self.h["description"].get().strip(),
            password=self.h["password"].get(), max_players=maxp, motd=self.h["motd"].get().strip(),
            studio_port=self.cfg["studio_port"], tunnel_port=self.cfg["tunnel_port"],
            use_master=self.hv["master"].get(), master_url=self.cfg["master_url"], use_lan=self.hv["lan"].get(),
            allow_p2p=self.hv["p2p"].get(), allow_relay=self.hv["relay"].get(),
            port_forwarded=self.hv["forwarded"].get(), companion=self.hv["companion"].get(),
            voice=self.hv["voice"].get(), voice_range=float(self.cfg["voice_range"]),
            save_data=self.hv["saves"].get())
        self.host_stop = self.runner.event()
        self.host_job = self.runner.submit(run_host(opts, self.cfg, self.log, self.host_stop))
        self.host_job.add_done_callback(lambda f: self._job_done(f, "host"))

    # ------------------------------------------------------------------ settings tab
    def _build_settings(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Settings")
        f.columnconfigure(1, weight=1)
        self.s = {}
        fields = [
            ("master_url", "Master server URL"),
            ("player_name", "Your display name"),
            ("studio_command", "Studio command (JSON list, blank = auto)"),
            ("server_args", "Server args template (JSON)"),
            ("client_args", "Client args template (JSON)"),
            ("studio_port", "Studio port"),
            ("tunnel_port", "Tunnel port"),
            ("client_local_port", "Client local port"),
            ("lan_port", "LAN discovery port"),
            ("companion_port", "Companion API port (TCP, local)"),
            ("voice_join_muted", "Voice: join with mic muted (true/false)"),
            ("voice_range", "Voice: range when hosting (studs)"),
        ]
        for r, (key, label) in enumerate(fields):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=3)
            e = ttk.Entry(f)
            e.grid(row=r, column=1, sticky="we", pady=3)
            val = self.cfg.get(key)
            e.insert(0, "" if val is None else (json.dumps(val) if isinstance(val, list) else str(val)))
            self.s[key] = e

        # live voice settings: saved and applied right away, also changed from the in-game panel
        from . import voice as V
        r = len(fields)
        live = ttk.Frame(f)
        live.grid(row=r, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Label(live, text="Voice: mic sensitivity (1-10, higher picks up quieter speech)").pack(side="left")
        self.voice_sens = tk.IntVar(value=V.sensitivity_level(self.cfg["voice_threshold"]))
        ttk.Spinbox(live, from_=1, to=len(V.SENSITIVITY), width=4, state="readonly",
                    textvariable=self.voice_sens, command=self._voice_settings_changed).pack(side="left", padx=(6, 18))
        live2 = ttk.Frame(f)
        live2.grid(row=r + 1, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Label(live2, text="Voice: your mic volume (%)").pack(side="left")
        self.voice_gain = tk.IntVar(value=V.clean_volume(self.cfg["voice_mic_volume"]))
        ttk.Spinbox(live2, from_=0, to=V.VOLUME_MAX, increment=V.VOLUME_STEP, width=5, state="readonly",
                    textvariable=self.voice_gain, command=self._voice_settings_changed).pack(side="left", padx=(6, 18))
        ttk.Label(live2, text="Voice volume of other players (%)").pack(side="left")
        self.voice_vol = tk.IntVar(value=V.clean_volume(self.cfg["voice_volume"]))
        ttk.Spinbox(live2, from_=0, to=V.VOLUME_MAX, increment=V.VOLUME_STEP, width=5, state="readonly",
                    textvariable=self.voice_vol, command=self._voice_settings_changed).pack(side="left", padx=6)
        btns = ttk.Frame(f)
        btns.grid(row=r + 2, column=1, sticky="e", pady=8)
        ttk.Button(btns, text="Show running Studio args", command=self._capture).pack(side="left", padx=4)
        ttk.Button(btns, text="Reset arg templates", command=self._reset_args).pack(side="left", padx=4)
        ttk.Button(btns, text="Save", command=self._save_settings).pack(side="left")
        ttk.Label(f, foreground="gray", wraplength=700, justify="left", text=(
            "Studio's local server flags are undocumented and change between versions. If hosting or joining "
            "stops working after a Studio update: open any place in Studio, Test > Clients and Servers > Start, "
            "then press 'Show running Studio args' and copy the flags into the templates. "
            "Placeholders: {port}, {place}, {server}.")).grid(row=r + 3, column=0, columnspan=2, sticky="w")

    def _voice_settings_changed(self):
        # from the Settings tab: apply now (also mid-game) and remember
        from . import voice as V
        self.voice_ctl.threshold = float(V.threshold_for(self.voice_sens.get()))
        self.voice_ctl.volume = V.clean_volume(self.voice_vol.get())
        self.voice_ctl.mic_volume = V.clean_volume(self.voice_gain.get())
        self._save_voice_settings()

    def _sync_voice_settings(self):
        # changes made in game (the voice panel) show up here and are remembered
        now = self.voice_ctl.settings()
        if (now["sens"], now["vol"], now["gain"]) != (self.voice_sens.get(), self.voice_vol.get(),
                                                      self.voice_gain.get()):
            self.voice_sens.set(now["sens"])
            self.voice_vol.set(now["vol"])
            self.voice_gain.set(now["gain"])
            self._save_voice_settings()

    def _save_voice_settings(self):
        vals = {"voice_threshold": int(self.voice_ctl.threshold), "voice_volume": self.voice_ctl.volume,
                "voice_mic_volume": self.voice_ctl.mic_volume}
        if all(self.cfg.get(k) == v for k, v in vals.items()):
            return
        self.cfg.update(vals)
        saved = C.load()
        saved.update(vals)
        C.save(saved)

    def _save_settings(self):
        new = dict(self.cfg)
        try:
            for key, e in self.s.items():
                new[key] = C.parse_value(key, e.get().strip())
        except ValueError as ex:
            messagebox.showerror("Settings", f"{key}: {ex}")
            return
        if not new["server_args"]:
            new["server_args"] = C.DEFAULTS["server_args"]
        if not new["client_args"]:
            new["client_args"] = C.DEFAULTS["client_args"]
        new["voice_chat"] = bool(self.voice_on.get())
        self.cfg = new
        self.log(f"saved {C.save(new)}")

    def _reset_args(self):
        for key in ("server_args", "client_args"):
            self.s[key].delete(0, "end")
            self.s[key].insert(0, json.dumps(C.DEFAULTS[key]))

    def _capture(self):
        lines = studio.running_studio_cmdlines()
        if not lines:
            self.log("no running Studio processes found (start a Clients and Servers test in Studio first)")
        for l in lines:
            self.log("running: " + l)

    # ------------------------------------------------------------------ shutdown
    def on_close(self):
        pending = []
        for job, ev in ((self.host_job, self.host_stop), (self.join_job, self.join_stop)):
            if job and not job.done():
                self.runner.set(ev)
                pending.append(job)
        for job in pending:
            try:
                job.result(timeout=35)    # hosting may wait up to 20s for the game's final saves
            except Exception:
                pass
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()
