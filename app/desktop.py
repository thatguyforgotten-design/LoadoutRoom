"""Native LoadoutRoom desktop interface."""
import io
import json
import os
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, colorchooser
from urllib.parse import urlparse

# pythonw has no console streams. Libraries must not depend on a terminal.
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

import requests
from PIL import Image, ImageTk
from src.desktop_backend import Collector, sample_snapshot, HeadshotCollector
from src.desktop_stats import team_summary, peak_label
from src import desktop_updates as updates
from src.desktop_colors import agent_color
from src.windows_identity import set_process_identity, set_window_identity
from src import desktop_appearance as appearance

BG, PANEL, CARD, LINE = "#080909", "#101211", "#171918", "#2B2D2B"
FG, MUTED, CORAL, BLUE, RED = "#F2F4F1", "#9B9E9A", "#FF4655", "#38BDF8", "#FF4655"
CYAN = "#A3F36B"


def percent(value):
    return "N/A" if value is None else format(value, ".1f") + "%"


def tracked_text(text):
    if isinstance(text, str) and text == text.upper() and any(char.isalpha() for char in text):
        return "\u200a".join(text)
    return text


def allowed_art(url):
    try:
        parsed = urlparse(url or "")
        return parsed.scheme == "https" and (parsed.hostname == "media.valorant-api.com"
            or (parsed.hostname == "cdn.source.gs" and parsed.path.startswith("/valorant/img/")))
    except ValueError:
        return False


def fetch_art(url):
    if not allowed_art(url):
        return None
    try:
        with requests.get(url, stream=True, timeout=10) as response:
            response.raise_for_status()
            parts, size = [], 0
            for part in response.iter_content(65536):
                size += len(part)
                if size > 4_000_000:
                    return None
                parts.append(part)
        image = Image.open(io.BytesIO(b"".join(parts))).convert("RGBA")
        image.thumbnail((230, 88), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return None


def rounded_points(x1, y1, x2, y2, r):
    r = min(r, max(0, (x2-x1)/2), max(0, (y2-y1)/2))
    return [x1+r,y1,x2-r,y1,x2,y1,x2,y1+r,x2,y2-r,x2,y2,
            x2-r,y2,x1+r,y2,x1,y2,x1,y2-r,x1,y1+r,x1,y1]


class Surface(tk.Frame):
    """A rounded panel with normal native widget layout inside."""
    def __init__(self, parent, fill=PANEL, border=LINE, padding=16, radius=15):
        super().__init__(parent, bg=parent.cget("bg"), bd=0)
        self.fill, self.border, self.radius = fill, border, radius
        self.backdrop = tk.Canvas(self, bg=parent.cget("bg"), bd=0, highlightthickness=0)
        self.backdrop.place(x=0, y=0, relwidth=1, relheight=1)
        self.body = tk.Frame(self, bg=fill)
        self.body.pack(fill="both", expand=True, padx=padding, pady=padding)
        self.last_size = None
        self.bind("<Configure>", self.draw)

    def draw(self, event=None):
        w, h = self.winfo_width(), self.winfo_height()
        if (w, h) == self.last_size:
            return
        self.last_size = (w, h)
        self.backdrop.delete("all")
        self.backdrop.create_polygon(rounded_points(0, 0, w, h, self.radius),
            fill=self.border, outline="", smooth=True, splinesteps=24)
        self.backdrop.create_polygon(rounded_points(1, 1, w-1, h-1, self.radius),
            fill=self.fill, outline="", smooth=True, splinesteps=24)


class DarkScrollbar(tk.Canvas):
    """Small themed scrollbar for canvases, avoiding the Windows white trough."""
    def __init__(self, parent, command, bg=PANEL, **kwargs):
        super().__init__(parent, width=9, bg=bg, bd=0, highlightthickness=0,
                         takefocus=0, **kwargs)
        self.command = command
        self.first, self.last = 0.0, 1.0
        self.thumb_top, self.thumb_height = 0, 0
        self.bind("<Configure>", self.draw)
        self.bind("<Button-1>", self.press)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<Enter>", lambda event: self.itemconfigure("thumb", fill="#465366"))
        self.bind("<Leave>", lambda event: self.itemconfigure("thumb", fill="#303947"))

    def set(self, first, last):
        self.first, self.last = float(first), float(last)
        self.draw()

    def draw(self, event=None):
        self.delete("all")
        height = max(1, self.winfo_height())
        if self.last - self.first >= 0.999:
            self.thumb_height, self.thumb_top = height, 0
            return
        self.thumb_height = max(28, int(height * (self.last - self.first)))
        self.thumb_top = int((height - self.thumb_height) * self.first / max(0.001, 1 - (self.last - self.first)))
        self.create_rectangle(2, self.thumb_top, 7, self.thumb_top + self.thumb_height,
                              fill="#303947", outline="", tags="thumb")

    def press(self, event):
        if self.thumb_top <= event.y <= self.thumb_top + self.thumb_height:
            self.drag_offset = event.y - self.thumb_top
        else:
            self.drag_offset = self.thumb_height // 2
            self.drag(event)

    def drag(self, event):
        span = max(1, self.winfo_height() - self.thumb_height)
        fraction = min(1.0, max(0.0, (event.y - self.drag_offset) / span))
        self.command("moveto", fraction)


class TrackerWindow:
    def __init__(self, root, start_collector=True):
        self.root = root
        root.title("LoadoutRoom")
        width = min(1480, max(1160, root.winfo_screenwidth() - 80))
        height = min(900, max(700, root.winfo_screenheight() - 100))
        root.geometry(str(width) + "x" + str(height))
        root.minsize(1160, 700)
        root.configure(bg=BG)
        icon = Path(__file__).parent / "assets/Logo.ico"
        if icon.is_file():
            try:
                root.iconbitmap(str(icon))
            except tk.TclError:
                pass
        self.events = queue.Queue()
        self.collector = Collector(self.events)
        self.headshots = HeadshotCollector(self.events)
        self.hs_results = {}
        self.hs_subject = None
        self.network_enabled = start_collector
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="Artwork")
        self.images, self.pending, self.waiting = {}, set(), {}
        self.snapshot = None
        self.selected = None
        self.sample = False
        self.closed = False
        self.render_job = None
        self.render_key = None
        self.team_filter = "All"
        self.update_busy = False
        self.available_release = None
        self.background_color = BG
        self.appearance_initialized = False
        self.search = tk.StringVar()
        self.weapon_filter = tk.StringVar(value="All weapons")
        self.always_top = tk.BooleanVar()
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Treeview", background=PANEL, foreground=FG, fieldbackground=PANEL,
                        borderwidth=0, rowheight=54, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", background=CARD, foreground=MUTED,
                        borderwidth=0, relief="flat", font=("Segoe UI Semibold", 9))
        style.map("Treeview", background=[("selected", "#202938")], foreground=[("selected", "white")])
        style.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=FG,
                        arrowcolor=FG, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", CARD)],
                  foreground=[("readonly", FG)], selectbackground=[("readonly", CARD)])
        style.configure("Vertical.TScrollbar", background=CARD, troughcolor=PANEL,
                        arrowcolor=MUTED, bordercolor=PANEL)
        self.build()
        self.apply_background(appearance.load_background(BG))
        self.search.trace_add("write", lambda *args: self.schedule_render())
        self.weapon_filter.trace_add("write", self.weapon_filter_changed)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(0, self.apply_window_style)
        root.after(100, self.process_events)
        if start_collector:
            self.collector.start()
            self.headshots.start()
            settings = updates.read_settings()
            if settings["feed"] and settings["check_on_start"]:
                root.after(2500, lambda: self.check_updates(quiet=True))

    def label(self, parent, text, size=10, color=FG, bold=False, **kw):
        if size <= 10:
            text = tracked_text(text)
        original = color
        if parent.cget("bg") == self.background_color and color in (FG, MUTED):
            color = appearance.text_colors(self.background_color)[0 if color == FG else 1]
        label = tk.Label(parent, text=text, fg=color, bg=parent.cget("bg"),
                         font=("Segoe UI Semibold" if bold else "Segoe UI", size), **kw)
        if parent.cget("bg") == self.background_color and original in (FG, MUTED):
            label._background_text_role = original
        return label

    def button(self, parent, title, action, accent=False):
        return tk.Button(parent, text=title, command=action, bg=CORAL if accent else CARD,
                         fg=BG if accent else FG, activebackground="#FF6875" if accent else "#273343",
                         activeforeground=BG if accent else FG, relief="flat", bd=0,
                         padx=20, pady=11, cursor="hand2", font=("Segoe UI Semibold", 10))

    def build(self):
        # Reserve the footer before the expanding loadout panel, including at
        # the minimum window size.
        foot = tk.Frame(self.root, bg=BG, padx=28, pady=8)
        foot.pack(side="bottom", fill="x")
        self.label(foot, "Unofficial VALORANT companion",
                   9, MUTED).pack(side="left")
        self.version_label = self.label(foot, "v" + updates.VERSION, 9, MUTED)
        self.version_label.pack(side="right", padx=(16, 0))
        self.updated = self.label(foot, "No live match received", 9, MUTED)
        self.updated.pack(side="right")
        workspace = tk.Frame(self.root, bg=BG)
        workspace.pack(fill="both", expand=True, padx=10, pady=(8, 0))
        rail = Surface(workspace, fill="#0D0F0E", border=LINE, padding=15, radius=16)
        rail.configure(width=202)
        rail.pack_propagate(False)
        rail.pack(side="left", fill="y", padx=(0, 12), pady=(0, 8))
        rail_body = rail.body
        brand = tk.Frame(rail_body, bg=rail_body.cget("bg"))
        brand.pack(fill="x", pady=(5, 20))
        self.label(brand, "LOADOUT", 15, FG, True).pack(anchor="w")
        self.label(brand, "ROOM  /  VALORANT", 8, CYAN, True).pack(anchor="w", pady=(2, 0))
        self.label(rail_body, "WORKSPACE", 8, MUTED, True).pack(anchor="w", pady=(0, 8))
        self.nav_items = {}
        for title, label in (("Home", "⌂  Home"), ("Match", "◉  Match roster"),
                             ("Armory", "▤  Armory")):
            button = tk.Button(rail_body, text=label, command=lambda key=title: self.navigate(key),
                anchor="w", bg="#292B29" if title == "Home" else rail_body.cget("bg"),
                fg=FG if title == "Home" else MUTED, activebackground="#242624",
                activeforeground=FG, relief="flat", bd=0, padx=11, pady=10,
                cursor="hand2", font=("Segoe UI Semibold", 10))
            button.pack(fill="x", pady=2)
            self.nav_items[title] = button
        tk.Frame(rail_body, bg=LINE, height=1).pack(fill="x", pady=(15, 12))
        self.label(rail_body, "APP", 8, MUTED, True).pack(anchor="w", pady=(0, 8))
        for title, label in (("Personalize", "⚙  Personalize"), ("Updates", "↻  Updates")):
            button = tk.Button(rail_body, text=label,
                command=lambda key=title: self.navigate(key), anchor="w",
                bg=rail_body.cget("bg"), fg=MUTED, activebackground="#242624",
                activeforeground=FG, relief="flat", bd=0, padx=11, pady=10,
                cursor="hand2", font=("Segoe UI", 10))
            button.pack(fill="x", pady=2)
            self.nav_items[title] = button
        rail_bottom = tk.Frame(rail_body, bg=rail_body.cget("bg"))
        rail_bottom.pack(side="bottom", fill="x", pady=(12, 2))
        self.label(rail_bottom, "CONNECTION", 8, MUTED, True).pack(anchor="w")
        self.rail_connection = self.label(rail_bottom, "●  WAITING", 9, CYAN, True, anchor="w")
        self.rail_connection.pack(anchor="w", pady=(5, 0))

        main_shell = tk.Frame(workspace, bg=BG)
        main_shell.pack(side="left", fill="both", expand=True, pady=(0, 8))
        self.page_canvas = tk.Canvas(main_shell, bg=BG, highlightthickness=0,
                                     yscrollincrement=32)
        self.page_scrollbar = DarkScrollbar(main_shell, command=self.page_canvas.yview, bg=BG)
        self.page_canvas.configure(yscrollcommand=self.page_scrollbar.set)
        self.page_canvas.pack(side="left", fill="both", expand=True)
        self.page_scrollbar.pack(side="right", fill="y")
        main = tk.Frame(self.page_canvas, bg=BG)
        self.page_window = self.page_canvas.create_window((0, 0), window=main, anchor="nw")
        main.bind("<Configure>", self.resize_page)
        self.page_canvas.bind("<Configure>", self.resize_page_viewport)
        head = tk.Frame(main, bg=BG, padx=12, pady=7)
        head.pack(fill="x")
        tk.Frame(main, bg=LINE, height=1).pack(fill="x", padx=12)
        logo = tk.Canvas(head, width=42, height=42, bg=BG, highlightthickness=0)
        logo.pack(side="left", padx=(0, 13))
        try:
            self.brand_image = ImageTk.PhotoImage(Image.open(Path(__file__).parent / "assets/brand.png").resize((42, 42), Image.Resampling.LANCZOS), master=self.root)
            logo.create_image(21, 21, image=self.brand_image)
        except (OSError, tk.TclError):
            logo.create_text(21, 21, text="LR", fill=CORAL, font=("Segoe UI", 18, "bold"))
        self.label(head, "Loadout", 25, bold=True).pack(side="left")
        self.label(head, "Room", 25, color=CYAN).pack(side="left")
        refresh_button = self.button(head, "Refresh match", self.refresh, True)
        refresh_button.configure(bg=CYAN, fg=BG, highlightthickness=1,
                                 highlightbackground="#24677A", activebackground="#A0F1FF", padx=18, pady=10)
        refresh_button.bind("<Enter>", lambda event: refresh_button.configure(bg="#91EEFF", highlightbackground="#4BC9E8"))
        refresh_button.bind("<Leave>", lambda event: refresh_button.configure(bg=CYAN, highlightbackground="#24677A"))
        refresh_button.pack(side="right", padx=(10, 0))
        self.update_button = self.button(head, "Updates", self.update_menu)
        self.update_button.pack(side="right", padx=(8, 0))
        self.customize_button = self.button(head, "Customize", self.customize_menu)
        self.customize_button.pack(side="right", padx=(8, 0))
        self.sample_button = self.button(head, "Show sample", self.toggle_sample)
        self.sample_button.pack(side="right")
        meta = tk.Frame(main, bg=BG, padx=12)
        meta.pack(fill="x")
        self.connection = self.label(meta, "Open VALORANT. Connecting automatically...", 10, MUTED, anchor="w")
        self.connection.pack(side="left", fill="x", expand=True)
        tk.Checkbutton(meta, text="Keep on top", variable=self.always_top, command=lambda:
            self.root.attributes("-topmost", self.always_top.get()), bg=BG, fg=MUTED,
            selectcolor=CARD, activebackground=BG, activeforeground=FG,
            font=("Segoe UI", 9)).pack(side="right")
        hero_surface = Surface(main, fill=PANEL, border=LINE, padding=18, radius=16)
        hero_surface.pack(fill="x", padx=12, pady=(9, 10))
        hero = hero_surface.body
        hero.columnconfigure(0, weight=1)
        welcome = self.label(hero, "WELCOME BACK", 9, MUTED, True, anchor="w")
        welcome.grid(row=0, column=0, sticky="w")
        self.hero_title = self.label(hero, "Waiting for VALORANT", 24, FG, True, anchor="w")
        self.hero_title.grid(row=1, column=0, sticky="w", pady=(3, 0))
        self.hero_detail = self.label(hero, "Open the game to sync your live match.", 10,
                                      MUTED, anchor="w")
        self.hero_detail.grid(row=2, column=0, sticky="w", pady=(4, 0))
        hero_metric = tk.Frame(hero, bg=PANEL)
        hero_metric.grid(row=0, column=1, rowspan=3, sticky="e", padx=(18, 8))
        self.hero_count = self.label(hero_metric, "—", 40, FG, True, anchor="e")
        self.hero_count.pack(anchor="e")
        self.label(hero_metric, "PLAYERS DETECTED", 8, MUTED, True, anchor="e").pack(anchor="e")
        self.hero_bar = tk.Canvas(hero, height=7, bg=PANEL, highlightthickness=0)
        self.hero_bar.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(14, 12))
        self.hero_bar.bind("<Configure>", self.draw_hero_bar)
        chips = tk.Frame(hero, bg=PANEL)
        chips.grid(row=4, column=0, columnspan=2, sticky="w")
        self.hero_state_chip = self.status_chip(chips, "●  CONNECTING", CYAN)
        self.hero_map_chip = self.status_chip(chips, "⌖  MAP  /  —", MUTED)
        self.hero_roster_chip = self.status_chip(chips, "☷  ROSTER  /  WAITING", MUTED)
        self.update_hero()

        top = tk.Frame(main, bg=BG)
        top.pack(fill="x", padx=12, pady=(0, 9))
        stats_panel = tk.Frame(top, bg=PANEL, width=230)
        stats_panel.pack(side="left", fill="y", padx=(0, 12))
        roster_panel = tk.Frame(top, bg=BG)
        roster_panel.pack(side="left", fill="both", expand=True)
        left = roster_panel
        self.inventory_panel = Surface(main, fill=PANEL, border=LINE, padding=14, radius=14)
        self.inventory_panel.pack(fill="both", expand=True, padx=12, pady=(0, 4))
        right = self.inventory_panel.body
        summaries = tk.Frame(stats_panel, bg=PANEL, pady=0)
        summaries.pack(fill="x")
        summaries.columnconfigure(0, weight=1)
        self.team_labels, self.team_bars = {}, {}
        for column, team, color in [(0, "Blue", BLUE), (1, "Red", RED)]:
            surface = Surface(summaries, fill="#111E2B" if team == "Blue" else "#21171D",
                              border="#263B4C" if team == "Blue" else "#43242B", padding=8, radius=8)
            surface.grid(row=column, column=0, sticky="nsew", pady=(0, 4))
            box = surface.body
            tk.Frame(box, bg=color, height=2).pack(fill="x", pady=(0, 6))
            headrow = tk.Frame(box, bg=box.cget("bg"))
            headrow.pack(fill="x")
            self.label(headrow, team.upper() + " TEAM", 8, color, True).pack(side="left")
            pill_bg = "#173044" if team == "Blue" else "#3B2028"
            coverage = tk.Label(headrow, text=tracked_text("WAITING"), bg=pill_bg, fg=color,
                                padx=6, pady=2, font=("Segoe UI Semibold", 7))
            coverage.pack(side="right")
            numbers = tk.Frame(box, bg=box.cget("bg"))
            numbers.pack(fill="x")
            rate = self.label(numbers, "N/A", 13, FG, True)
            rate.pack(side="left")
            self.team_labels[team] = (rate, coverage)
            bar = tk.Canvas(box, height=2, bg=box.cget("bg"), highlightthickness=0)
            bar.pack(side="bottom", fill="x", pady=(6, 0))
            self.team_bars[team] = (bar, color)
            bar.bind("<Configure>", lambda event, name=team: self.draw_team_bar(name))
        self.leader = self.label(summaries, "Team comparison appears when both teams have available stats.",
                                 9, MUTED, anchor="w", wraplength=225, justify="left")
        self.leader.grid(row=2, column=0, sticky="ew", pady=(3, 0))
        self.label(summaries, "Average player win rate this act in Competitive. Not a match-win prediction.",
                   8, MUTED, anchor="w", wraplength=260, justify="left").grid(row=3, column=0, sticky="ew", pady=(3, 4))
        self.roster_heading = self.label(left, "MATCH ROSTER", 10, color=CYAN, bold=True, anchor="w")
        self.roster_heading.pack(fill="x", pady=(0, 3))
        teams = tk.Frame(left, bg=PANEL)
        teams.pack(fill="x", pady=(0, 3))
        self.team_buttons = {}
        for name in ("All", "Blue", "Red"):
            button = self.button(teams, name, lambda name=name: self.filter_team(name))
            button.pack(side="left", expand=True, fill="x", padx=2)
            self.team_buttons[name] = button
        grid = tk.Frame(left, bg=PANEL)
        # Hidden data model retained for selection and accessibility tests.
        columns = ("team", "name", "agent", "level", "rank", "winRate", "games")
        self.tree = ttk.Treeview(grid, columns=columns, displaycolumns=("name", "winRate"), show="headings", selectmode="browse")
        for key, title, width in [("team", "TEAM", 48), ("name", "PLAYER", 150),
             ("agent", "AGENT", 74), ("level", "LEVEL", 48), ("rank", "RANK", 85),
             ("winRate", "WIN RATE", 74), ("games", "GAMES", 52)]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=40, anchor="w" if key in ("name", "agent", "rank") else "center")
        self.tree.column("name", width=190, minwidth=140)
        self.tree.column("winRate", width=65, minwidth=60, stretch=False)
        self.tree.tag_configure("Blue", foreground="#c8dfff", background="#151f30")
        self.tree.tag_configure("Red", foreground="#f1ced9", background="#211d2c")
        scroll = ttk.Scrollbar(grid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.player_buttons_frame = tk.Frame(left, bg=BG)
        self.player_buttons_frame.pack(fill="both", expand=True)
        self.player_buttons = {}
        for col in range(5):
            self.player_buttons_frame.columnconfigure(col, weight=1, uniform="players")
        self.tree.bind("<<TreeviewSelect>>", self.select_player)
        self.label(left, "N/A = unavailable or no games. Hidden names and levels stay hidden.",
                   9, MUTED, anchor="w", wraplength=255).pack(fill="x", pady=(12, 0))
        self.player_title = self.label(right, "All equipped skins", 25, bold=True, anchor="w")
        self.player_title.pack(fill="x")
        self.player_subtitle = self.label(right, "Select a player to inspect their weapons.", 10, MUTED, anchor="w")
        self.player_subtitle.pack(fill="x", pady=(5, 4))
        self.rank_badge = tk.Label(right, text=tracked_text("CURRENT RANK  /  WAITING"),
            bg="#102631", fg=CYAN, padx=9, pady=4, highlightthickness=1,
            highlightbackground="#214657", font=("Segoe UI Semibold", 8), anchor="w")
        self.rank_badge.pack(anchor="w", pady=(0, 5))
        self.peak_label = self.label(right, "PEAK RANK  /  Select a player", 10, CYAN, anchor="w")
        self.peak_label.pack(fill="x", pady=(0, 4))
        self.hs_label = self.label(right, "HS%: select a player", 9, MUTED, anchor="w")
        self.hs_label.pack(fill="x", pady=(0, 8))
        controls = tk.Frame(right, bg=PANEL)
        controls.pack(fill="x", pady=(0, 10))
        self.weapon_choices = ["All weapons"]
        self.weapon_button = tk.Button(controls, text="All weapons  ▾", command=self.open_weapon_menu,
            bg=CARD, fg=FG, activebackground="#202938", activeforeground=FG,
            relief="flat", bd=0, highlightthickness=1, highlightbackground=LINE,
            padx=12, pady=7, cursor="hand2", font=("Segoe UI Semibold", 9), anchor="w")
        self.weapon_button.pack(side="left", padx=(0, 8))
        search = tk.Entry(controls, textvariable=self.search, bg=CARD, fg=FG, insertbackground=FG,
                          relief="flat", highlightthickness=1, highlightbackground=LINE,
                          highlightcolor=BLUE, font=("Segoe UI", 10), width=16)
        search.pack(side="left", fill="x", expand=True, ipady=7)
        self.label(right, "THE ARMORY  /  EQUIPPED COLLECTION", 8, CYAN, anchor="w").pack(fill="x", pady=(0, 7))
        canvas_box = tk.Frame(right, bg=PANEL)
        canvas_box.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(canvas_box, bg=PANEL, highlightthickness=0, yscrollincrement=24)
        bar = DarkScrollbar(canvas_box, command=self.canvas.yview, bg=PANEL)
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.cards = tk.Frame(self.canvas, bg=PANEL)
        self.canvas_window = self.canvas.create_window((0, 0), window=self.cards, anchor="nw")
        self.cards.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self.resize_inventory)
        self.root.bind("<MouseWheel>", self.scroll_equipment, add="+")
        self.root.bind("<MouseWheel>", self.scroll_page, add="+")
        self.root.bind("<Prior>", lambda event: self.scroll_page_key(-1), add="+")
        self.root.bind("<Next>", lambda event: self.scroll_page_key(1), add="+")
        self.render_loadout()

    def status_chip(self, parent, text, color):
        chip = tk.Label(parent, text=tracked_text(text), bg=CARD, fg=color,
                        padx=10, pady=5, font=("Segoe UI Semibold", 8),
                        highlightthickness=1, highlightbackground=LINE)
        chip.pack(side="left", padx=(0, 7))
        return chip

    def navigate(self, section):
        for name, button in self.nav_items.items():
            active = name == section
            button.configure(bg="#292B29" if active else self.rail_connection.master.cget("bg"),
                             fg=FG if active else MUTED)
        if section == "Home":
            self.page_canvas.yview_moveto(0)
        elif section == "Match":
            self.filter_team("All")
            self.scroll_page_to(self.roster_heading)
            self.roster_heading.focus_set()
        elif section == "Armory":
            self.scroll_page_to(self.inventory_panel)
            self.weapon_button.focus_set()
        elif section == "Personalize":
            self.customize_menu()
        elif section == "Updates":
            self.update_menu()

    def draw_hero_bar(self, event=None):
        if not hasattr(self, "hero_bar"):
            return
        self.hero_bar.delete("all")
        width = max(1, self.hero_bar.winfo_width())
        colors = ("#FF4D35", "#F2286C", "#CC28B2", "#773BEA", "#354BFF", CYAN)
        segment = max(1, width // len(colors))
        for index, color in enumerate(colors):
            left = index * segment
            right = width if index == len(colors) - 1 else (index + 1) * segment
            self.hero_bar.create_rectangle(left, 1, right, 6, fill=color, outline="")

    def resize_page(self, event=None):
        self.page_canvas.configure(scrollregion=self.page_canvas.bbox("all"))

    def resize_page_viewport(self, event):
        self.page_canvas.itemconfigure(self.page_window, width=event.width)
        self.resize_page()

    def scroll_page_to(self, widget):
        self.root.update_idletasks()
        bounds = self.page_canvas.bbox("all")
        if not bounds:
            return
        total = max(1, bounds[3] - bounds[1] - self.page_canvas.winfo_height())
        top = widget.winfo_rooty() - self.page_canvas.winfo_rooty() + self.page_canvas.canvasy(0)
        self.page_canvas.yview_moveto(max(0.0, min(1.0, top / total)))

    def scroll_page(self, event):
        widget = event.widget
        while widget is not None:
            if widget == self.canvas:
                return
            widget = getattr(widget, "master", None)
        delta = -int(event.delta / 120)
        if delta == 0:
            delta = -1 if event.delta > 0 else 1
        self.page_canvas.yview_scroll(delta, "units")
        return "break"

    def scroll_page_key(self, direction):
        self.page_canvas.yview_scroll(direction * 8, "units")
        return "break"

    def update_hero(self, snapshot=None):
        players = (snapshot or {}).get("players", [])
        count = len(players)
        sample = bool((snapshot or {}).get("sample"))
        if sample:
            title, state, color = "Sample match overview", "●  SAMPLE PREVIEW", CYAN
        elif count:
            title, state, color = "Live match detected", "●  LIVE MATCH", CYAN
        else:
            title, state, color = "Waiting for VALORANT", "●  CONNECTING", MUTED
        detail = (snapshot or {}).get("state") or "Open the game to sync your live match."
        map_name = (snapshot or {}).get("map")
        if map_name:
            detail += "  ·  " + map_name
        self.hero_title.config(text=title)
        self.hero_detail.config(text=detail)
        self.hero_count.config(text=str(count) if count else "—")
        self.hero_state_chip.config(text=tracked_text(state), fg=color)
        self.hero_map_chip.config(text=tracked_text("⌖  MAP  /  " + (map_name or "—")))
        self.hero_roster_chip.config(text=tracked_text(
            "☷  ROSTER  /  " + (str(count) + " PLAYERS" if count else "WAITING")))

    def draw_team_bar(self, name):
        bar, color = self.team_bars[name]
        width = max(bar.winfo_width(), 1)
        bar.delete("all")
        bar.create_rectangle(0, 0, width, 2, fill=color, outline="")

    def weapon_filter_changed(self, *args):
        self.schedule_render()
        if hasattr(self, "weapon_button"):
            self.weapon_button.configure(text=self.weapon_filter.get() + "  ▾")

    def open_weapon_menu(self):
        current = getattr(self, "weapon_popup", None)
        if current is not None and current.winfo_exists():
            current.destroy()
            self.weapon_popup = None
            return
        popup = tk.Toplevel(self.root)
        self.weapon_popup = popup
        popup.overrideredirect(True)
        popup.configure(bg=LINE)
        popup.transient(self.root)
        choices = self.weapon_choices
        row_height = 31
        visible_rows = min(len(choices), 8)
        width = max(self.weapon_button.winfo_width(), 176)
        x = self.weapon_button.winfo_rootx()
        y = self.weapon_button.winfo_rooty() + self.weapon_button.winfo_height() + 4
        popup.geometry(f"{width}x{visible_rows * row_height + 2}+{x}+{y}")
        body = tk.Frame(popup, bg=CARD, padx=3, pady=3)
        body.pack(fill="both", expand=True, padx=1, pady=1)
        list_canvas = tk.Canvas(body, bg=CARD, highlightthickness=0, yscrollincrement=row_height)
        scroll = DarkScrollbar(body, command=list_canvas.yview, bg=CARD)
        list_canvas.configure(yscrollcommand=scroll.set)
        list_canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        options = tk.Frame(list_canvas, bg=CARD)
        options_id = list_canvas.create_window((0, 0), window=options, anchor="nw")
        options.bind("<Configure>", lambda event: list_canvas.configure(scrollregion=list_canvas.bbox("all")))
        list_canvas.bind("<Configure>", lambda event: list_canvas.itemconfigure(options_id, width=event.width))
        for choice in choices:
            button = tk.Button(options, text=choice, anchor="w",
                command=lambda value=choice: self.choose_weapon(value),
                bg="#202938" if choice == self.weapon_filter.get() else CARD,
                fg=FG, activebackground="#273343", activeforeground=FG,
                relief="flat", bd=0, padx=10, pady=5, cursor="hand2",
                font=("Segoe UI", 9))
            button.pack(fill="x")
        popup.bind("<Escape>", lambda event: popup.destroy())
        popup.bind("<FocusOut>", lambda event: popup.after_idle(self.close_weapon_menu_if_unfocused))
        popup.focus_set()

    def close_weapon_menu_if_unfocused(self):
        popup = getattr(self, "weapon_popup", None)
        if popup is None or not popup.winfo_exists():
            return
        focus = self.root.focus_get()
        if focus is None or focus.winfo_toplevel() != popup:
            popup.destroy()
            self.weapon_popup = None

    def choose_weapon(self, value):
        self.weapon_filter.set(value)
        popup = getattr(self, "weapon_popup", None)
        if popup is not None and popup.winfo_exists():
            popup.destroy()
        self.weapon_popup = None

    def apply_window_style(self):
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            enabled = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(enabled), 4)
        except (AttributeError, OSError):
            pass

    def apply_background(self, color):
        color = appearance.normalize_color(color)
        old = self.background_color
        foreground, muted = appearance.text_colors(color)
        def recolor(widget):
            options = widget.keys()
            if not self.appearance_initialized and "background" in options and widget.cget("background").lower() == BG.lower():
                widget._custom_background = True
            if getattr(widget, "_custom_background", False):
                if "foreground" in options:
                    original = getattr(widget, "_background_text_role", widget.cget("foreground"))
                    if original in (FG, MUTED):
                        widget._background_text_role = original
                        widget.configure(foreground=foreground if original == FG else muted)
                widget.configure(background=color)
            for option in ("activebackground", "highlightbackground"):
                flag = "_custom_" + option
                if not self.appearance_initialized and option in options and str(widget.cget(option)).lower() == BG.lower():
                    setattr(widget, flag, True)
                if getattr(widget, flag, False):
                    widget.configure(**{option: color})
            for child in widget.winfo_children():
                recolor(child)
        recolor(self.root)
        self.background_color = color
        self.appearance_initialized = True

    def customize_menu(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("LoadoutRoom - Customize")
        dialog.configure(bg=PANEL)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        box = tk.Frame(dialog, bg=PANEL, padx=24, pady=20)
        box.pack(fill="both", expand=True)
        self.label(box, "Customize background", 17, bold=True).pack(anchor="w")
        self.label(box, "Your color is saved automatically for next time.", 10, MUTED).pack(anchor="w", pady=(8, 16))
        current = self.label(box, self.background_color.upper(), 11)
        current.pack(anchor="w", pady=(0, 12))
        def save_color(color):
            try:
                appearance.save_background(color)
                self.apply_background(color)
                current.configure(text=self.background_color.upper())
            except (OSError, ValueError) as error:
                messagebox.showerror("Customize", "Could not save your color. " + str(error), parent=dialog)
        def choose():
            _, color = colorchooser.askcolor(color=self.background_color, title="LoadoutRoom background", parent=dialog)
            if color:
                save_color(color)
        self.button(box, "Choose color", choose, True).pack(side="left", padx=(0, 10))
        self.button(box, "Reset to default", lambda: save_color(BG)).pack(side="left")

    def set_update_indicator(self, release):
        self.available_release = release
        self.update_button.configure(text="Update available" if release else "Updates",
                                     bg=CORAL if release else CARD, fg=BG if release else FG)

    def update_menu(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("LoadoutRoom - Updates")
        dialog.configure(bg=PANEL)
        dialog.transient(self.root)
        dialog.resizable(False, False)
        box = tk.Frame(dialog, bg=PANEL, padx=24, pady=20)
        box.pack(fill="both", expand=True)
        self.label(box, "Updates · version " + updates.VERSION, 17, bold=True).pack(anchor="w")
        self.label(box, "Each installation requires your permission. Your previous copy is kept.",
                   10, MUTED, wraplength=440, justify="left").pack(anchor="w", pady=10)
        if self.available_release:
            release = self.available_release
            self.label(box, "Version " + release["version"] + " is available", 12, CORAL, True).pack(anchor="w", pady=(0, 8))
            def install():
                if self.update_busy:
                    return
                dialog.destroy()
                self.handle_update(("update_available", release, False))
            self.button(box, "Review and install update", install, True).pack(anchor="w", pady=(0, 12))
        settings = updates.read_settings()
        self.label(box, "Publisher update-feed URL (HTTPS)", 10).pack(anchor="w")
        address = tk.StringVar(value=settings["feed"])
        tk.Entry(box, textvariable=address, width=60, bg=CARD, fg=FG, insertbackground=FG).pack(fill="x", pady=8)
        automatic = tk.BooleanVar(value=settings["check_on_start"] if settings["feed"] else True)
        tk.Checkbutton(box, text="Check at startup; ask before installing", variable=automatic,
            bg=PANEL, fg=FG, selectcolor=CARD, activebackground=PANEL, activeforeground=FG).pack(anchor="w")
        def save_check():
            try:
                updates.save_settings(address.get().strip(), automatic.get())
            except (ValueError, OSError) as error:
                messagebox.showerror("Updates", str(error), parent=dialog)
                return
            dialog.destroy()
            self.check_updates()
        self.button(box, "Save and check", save_check, True).pack(anchor="e", pady=(15, 0))
        if not settings["feed"]:
            self.label(box, "Automatic updates are not connected yet. A publisher release feed is required.",
                       10, MUTED, wraplength=440, justify="left").pack(anchor="w", pady=10)

    def check_updates(self, quiet=False):
        if self.update_busy:
            return
        feed = updates.read_settings()["feed"]
        if not feed:
            return
        self.update_busy = True
        def worker():
            try:
                release = updates.check_update(feed)
                self.events.put(("update_available", release, quiet))
            except Exception:
                self.events.put(("update_error", "Could not check the publisher update feed. Your app is unchanged.", quiet))
        threading.Thread(target=worker, daemon=True, name="Update check").start()

    def handle_update(self, event):
        self.update_busy = False
        if event[0] == "update_error":
            if not event[2]:
                messagebox.showerror("Updates", event[1], parent=self.root)
        elif event[0] == "update_available":
            release, quiet = event[1], event[2]
            self.set_update_indicator(release)
            if not release:
                if not quiet:
                    messagebox.showinfo("Updates", "You have the latest published version (" + updates.VERSION + ").", parent=self.root)
                return
            if quiet:
                return
            text = "Version " + release["version"] + " is available.\n\n" + release.get("notes", "")[:2000]
            text += "\n\nDownload, install and restart now? Your previous copy will be kept."
            if not messagebox.askyesno("Update permission", text, parent=self.root):
                return
            self.update_busy = True
            self.connection.config(text="Downloading and verifying the approved update...")
            def worker():
                try:
                    exe = updates.install_release(release)
                    self.events.put(("update_ready", str(exe)))
                except Exception as error:
                    self.events.put(("update_error", "Update failed. Your existing app is unchanged. " + str(error), False))
            threading.Thread(target=worker, daemon=True, name="Update install").start()
        elif event[0] == "update_ready":
            import subprocess
            try:
                exe = Path(event[1])
                updates.activate_release(exe, subprocess.Popen)
            except (OSError, ValueError):
                messagebox.showerror("Updates", "The new version could not start. Your previous app is still open.", parent=self.root)
                return
            self.close()

    def refresh(self):
        if self.sample:
            self.toggle_sample()
        else:
            self.connection.config(text="Refreshing live data...")
            self.collector.refresh()

    def toggle_sample(self):
        self.sample = not self.sample
        if self.sample:
            self.collector.paused.set()
            self.sample_button.config(text="Return to live")
            self.apply_snapshot(sample_snapshot())
            self.connection.config(text="SAMPLE PREVIEW - example names, stats and equipment. No live data shown.", fg=CORAL)
        else:
            self.collector.paused.clear()
            self.sample_button.config(text="Show sample")
            self.snapshot, self.selected = None, None
            self.update_player_buttons([])
            self.tree.delete(*self.tree.get_children())
            self.connection.config(text="Returning to live match...", fg=appearance.text_colors(self.background_color)[1])
            for team in self.team_labels.values():
                team[0].config(text="N/A")
                team[1].config(text=tracked_text("WAITING"))
            for name in self.team_bars:
                self.draw_team_bar(name)
            self.leader.config(text="Waiting for both teams.", fg=MUTED)
            self.render_loadout()
            self.collector.refresh()

    def process_events(self):
        try:
            self.drain_events()
        finally:
            if not self.closed:
                self.root.after(100, self.process_events)

    def drain_events(self):
        if self.closed:
            return
        latest_snapshot = None
        deadline = time.perf_counter() + 0.006
        for _ in range(24):
            if time.perf_counter() >= deadline:
                break
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind.startswith("update_"):
                self.handle_update(event)
            elif kind == "headshots":
                self.hs_results[event[1]] = event[2]
                self.show_headshots()
            elif kind == "snapshot" and not self.sample:
                latest_snapshot = event[1]
            elif kind == "status" and not self.sample:
                self.connection.config(text=event[1], fg=appearance.text_colors(self.background_color)[1])
                self.rail_connection.config(text="●  SYNCING", fg=CYAN)
            elif kind == "image":
                url, data = event[1], event[2]
                self.pending.discard(url)
                try:
                    image = ImageTk.PhotoImage(data=data, master=self.root) if data else None
                except (tk.TclError, OSError, ValueError):
                    image = None
                self.images[url] = image
                while len(self.images) > 96:
                    self.images.pop(next(iter(self.images)))
                for widget in self.waiting.pop(url, []):
                    if widget.winfo_exists():
                        widget.configure(image=image or "", text="" if image else "Artwork unavailable")
                        widget.image = image
        if latest_snapshot is not None:
            self.apply_snapshot(latest_snapshot)

    def apply_snapshot(self, snapshot):
        self.snapshot = snapshot
        players = snapshot.get("players", [])
        self.update_hero(snapshot)
        self.rail_connection.config(text="●  SAMPLE" if snapshot.get("sample") else "●  LIVE",
                                    fg=CYAN)
        summary = team_summary(players)
        self.connection.config(text=snapshot.get("state", "") + (" | " + snapshot["map"] if snapshot.get("map") else ""),
                               fg=CORAL if snapshot.get("sample") else appearance.text_colors(self.background_color)[0])
        for name in ("Blue", "Red"):
            team = summary[name]
            self.team_labels[name][0].config(text=percent(team["average"]))
            status = (str(team["available"]) + "/" + str(team["total"]) + " READY") if team["available"] else "WAITING"
            self.team_labels[name][1].config(text=tracked_text(status))
            self.draw_team_bar(name)
        leader = summary["leader"]
        if snapshot.get("partial"):
            title, color = "Loading roster and stats - comparison is provisional.", MUTED
        elif leader is None:
            title, color = "Not enough data to compare both teams.", MUTED
        elif leader == "Tie":
            title, color = "Both teams have the same average player win rate.", FG
        else:
            gap = abs(summary["Blue"]["average"] - summary["Red"]["average"])
            title = leader + " has the higher average player win rate (+" + format(gap, ".1f") + " percentage points)."
            color = BLUE if leader == "Blue" else RED
            if any(summary[t]["available"] < summary[t]["total"] for t in ("Blue", "Red")):
                title += " Partial data."
        self.leader.config(text=title, fg=color)
        self.roster_heading.config(text=tracked_text("MATCH ROSTER  /  " + str(len(players)) + " PLAYERS"))
        visible = [p for p in players if self.team_filter == "All" or p.get("team") == self.team_filter]
        ids = {p["id"] for p in visible}
        for old in self.tree.get_children():
            if old not in ids:
                self.tree.delete(old)
        for p in visible:
            values=(p.get("team", ""), p.get("name", "") + "\n" + p.get("agent", "") + "  ·  Lv " + str(p.get("level") if p.get("level") is not None else "?"), p.get("agent", ""),
                        p.get("level") if p.get("level") is not None else "Hidden",
                        p.get("rank", "Unavailable"), percent(p.get("winRate")),
                        p.get("games") if p.get("games") is not None else "N/A")
            if self.tree.exists(p["id"]):
                if self.tree.item(p["id"], "values") != tuple(str(v) for v in values):
                    self.tree.item(p["id"], values=values, tags=(p.get("team", "Other"),))
            else:
                self.tree.insert("", "end", iid=p["id"], values=values, tags=(p.get("team", "Other"),))
        if not any(p["id"] == self.selected for p in players):
            self.selected = players[0]["id"] if players else None
        if self.selected in ids and self.tree.selection() != (self.selected,):
            self.tree.selection_set(self.selected)
        self.update_player_buttons(visible)
        self.render_loadout()
        self.updated.config(text=("Sample data" if snapshot.get("sample") else "Updated " +
            datetime.fromtimestamp(snapshot.get("time", 0)).strftime("%H:%M:%S")))

    def update_player_buttons(self, players):
        ids = {p["id"] for p in players}
        for subject in list(self.player_buttons):
            if subject not in ids:
                self.player_buttons.pop(subject).destroy()
        for index, player in enumerate(players):
            subject = player["id"]
            if subject not in self.player_buttons:
                self.player_buttons[subject] = tk.Button(self.player_buttons_frame,
                    command=lambda subject=subject: self.choose_player(subject),
                    relief="flat", bd=0, padx=5, pady=6, cursor="hand2",
                    font=("Segoe UI", 9), wraplength=140, justify="left")
            button = self.player_buttons[subject]
            text = (player.get("name", "") + "\n" + player.get("agent", "") + " · " +
                    percent(player.get("winRate")) + "\nRank " + player.get("rank", "Unavailable") +
                    "\nPeak " + player.get("peakRank", "Unavailable"))
            color = agent_color(player)
            team = player.get("team")
            selected_bg = "#123047" if team == "Blue" else "#3A2029" if team == "Red" else "#202938"
            button.configure(text=text, fg=color, bg=selected_bg if subject == self.selected else CARD,
                             activebackground=selected_bg, activeforeground=color)
            button.grid(row=index // 5, column=index % 5, sticky="nsew", padx=3, pady=3)

    def choose_player(self, subject):
        self.tree.selection_set(subject)
        self.select_player()

    def show_headshots(self):
        if self.sample:
            self.hs_label.config(text="HS%: sample preview — no history requests")
            return
        result = self.hs_results.get(self.selected)
        if result is None:
            self.hs_label.config(text="HS%: loading recent Competitive history..." if self.selected else "HS%: select a player")
        else:
            self.hs_label.config(text="HS%: " + percent(result.get("headshotRate")) + "  |  " + str(result.get("matches", 0)) + "/10 recent Competitive matches available (head hits / all hits)")
        if self.network_enabled and self.selected and self.hs_subject != self.selected:
            self.hs_subject = self.selected
            self.headshots.request(self.selected)

    def select_player(self, event=None):
        selected = self.tree.selection()
        if selected and selected[0] != self.selected:
            self.selected = selected[0]
            self.weapon_filter.set("All weapons")
            self.search.set("")
            self.update_player_buttons([p for p in self.snapshot.get("players", []) if self.team_filter == "All" or p.get("team") == self.team_filter])
            self.render_loadout()

    def image_label(self, card, url, standard=False):
        if self.sample:
            body_color = "#444b53" if standard else "#58BED0"
            metal_color = "#282e35" if standard else "#245B6C"
            edge_color = "#69727d" if standard else "#9BEFFF"
            preview = tk.Canvas(card, height=75, bg=card.cget("bg"), highlightthickness=0)
            preview.pack(fill="x", pady=(8, 10))
            preview.create_line(35, 32, 220, 32, fill=edge_color, width=6, capstyle="round")
            preview.create_polygon(48, 29, 80, 24, 125, 24, 145, 32, 128, 40, 76, 40,
                                   fill=body_color, outline="")
            preview.create_polygon(79, 37, 99, 37, 95, 55, 82, 55, fill=metal_color, outline="")
            preview.create_polygon(35, 28, 48, 29, 53, 42, 32, 48, fill=metal_color, outline="")
            preview.create_text(145, 66, text="SAMPLE EQUIPMENT", fill=MUTED,
                                 font=("Segoe UI", 7))
            return preview
        art_box = tk.Frame(card, height=100, bg=card.cget("bg"))
        art_box.pack(fill="x", pady=6)
        art_box.pack_propagate(False)
        label = self.label(art_box, "Loading artwork..." if allowed_art(url) else "Artwork unavailable", 9, MUTED)
        label.pack(fill="both", expand=True)
        if not allowed_art(url):
            return
        if url in self.images:
            image = self.images[url]
            label.config(image=image or "", text="" if image else "Artwork unavailable")
            label.image = image
        else:
            self.waiting.setdefault(url, []).append(label)
            if url not in self.pending:
                self.pending.add(url)
                future = self.pool.submit(fetch_art, url)
                future.add_done_callback(lambda f, target=url: self.events.put(("image", target, f.result())))
        return label

    def filter_team(self, name):
        self.team_filter = name
        for team, button in self.team_buttons.items():
            selected_bg = {"All": "#202938", "Blue": "#123047", "Red": "#3A2029"}.get(team, CARD)
            button.configure(bg=selected_bg if team == name else CARD)
        if self.snapshot:
            self.apply_snapshot(self.snapshot)

    def scroll_equipment(self, event):
        widget = event.widget
        while widget is not None:
            if widget == self.canvas:
                delta = -int(event.delta / 120)
                if delta == 0:
                    delta = -1 if event.delta > 0 else 1
                self.canvas.yview_scroll(delta, "units")
                return "break"
            widget = getattr(widget, "master", None)

    def resize_inventory(self, event):
        self.canvas.itemconfigure(self.canvas_window, width=event.width)
        self.canvas.itemconfigure(self.canvas_window, height=max(event.height, self.cards.winfo_reqheight()))
        self.schedule_render()

    def schedule_render(self):
        if not self.closed:
            if self.render_job is not None:
                self.root.after_cancel(self.render_job)
            self.render_job = self.root.after(120, self.render_loadout)

    def render_loadout(self):
        if self.render_job is not None:
            self.root.after_cancel(self.render_job)
            self.render_job = None
        if not hasattr(self, "cards"):
            return
        self.show_headshots()
        player = next((p for p in (self.snapshot or {}).get("players", []) if p["id"] == self.selected), None)
        columns = max(1, min(5, self.canvas.winfo_width() // 220))
        if player:
            self.rank_badge.config(text=tracked_text(("CURRENT RANK  /  " + str(player.get("rank", "Unavailable"))).upper()))
            self.peak_label.config(text="PEAK RANK  /  " + peak_label(player))
            self.player_title.config(text=player["name"], fg=agent_color(player))
            self.player_subtitle.config(text=player["agent"] + "  |  " + player["team"] + " team  |  Win rate " + percent(player.get("winRate")) + "  |  " + str(len(player.get("weapons", []))) + " weapons equipped" + "\nLevel " + str(player.get("level") if player.get("level") is not None else "Hidden") + "  |  RR " + str(player.get("rr") if player.get("rr") is not None else "N/A") + "  |  Games " + str(player.get("games") if player.get("games") is not None else "N/A"))
        equipment = [player["id"], player.get("weapons", [])] if player else None
        key = json.dumps([equipment, self.sample, self.search.get(), self.weapon_filter.get(), columns], sort_keys=True)
        if key == self.render_key:
            return
        self.render_key = key
        self.waiting.clear()
        for child in self.cards.winfo_children():
            child.destroy()
        player = next((p for p in (self.snapshot or {}).get("players", []) if p["id"] == self.selected), None)
        if not player:
            self.player_title.config(text="ALL EQUIPPED SKINS", fg=FG)
            self.player_subtitle.config(text="No player selected")
            self.rank_badge.config(text=tracked_text("CURRENT RANK  /  WAITING"))
            self.peak_label.config(text="PEAK RANK  /  Select a player")
            empty = tk.Frame(self.cards, bg=PANEL)
            empty.pack(fill="both", expand=True)
            empty_inner = tk.Frame(empty, bg=PANEL)
            empty_inner.place(relx=0.5, rely=0.5, anchor="center")
            radar = tk.Canvas(empty_inner, width=58, height=58, bg=PANEL,
                              highlightthickness=0)
            radar.pack(pady=(0, 12))
            radar.create_oval(8, 8, 50, 50, outline="#344253", width=1)
            radar.create_oval(18, 18, 40, 40, outline="#344253", width=1)
            radar.create_line(29, 5, 29, 53, fill="#344253", width=1)
            radar.create_line(5, 29, 53, 29, fill="#344253", width=1)
            radar.create_arc(8, 8, 50, 50, start=18, extent=72, style="arc",
                             outline=BLUE, width=2)
            radar.create_oval(34, 19, 39, 24, fill=CORAL, outline="")
            self.label(empty_inner, "YOUR MATCH, ALL IN ONE WINDOW", 8, FG, True,
                       justify="center").pack(pady=(0, 7))
            self.label(empty_inner, "Open VALORANT and join a match...", 11, FG,
                       justify="center").pack()
            self.label(empty_inner, "Names, stats, and loadouts will appear here automatically.",
                       9, MUTED, wraplength=420, justify="center").pack(pady=(4, 0))
            self.label(empty_inner, "Use Show sample to preview the overlay.", 9, MUTED,
                       justify="center").pack(pady=(9, 0))
            return
        self.player_title.config(text=player["name"], fg=agent_color(player))
        self.rank_badge.config(text=tracked_text(("CURRENT RANK  /  " + str(player.get("rank", "Unavailable"))).upper()))
        self.player_subtitle.config(text=player["agent"] + "  |  " + player["team"] + " team  |  Win rate " + percent(player.get("winRate")) + "  |  " + str(len(player.get("weapons", []))) + " weapons equipped" + "\nLevel " + str(player.get("level") if player.get("level") is not None else "Hidden") + "  |  RR " + str(player.get("rr") if player.get("rr") is not None else "N/A") + "  |  Games " + str(player.get("games") if player.get("games") is not None else "N/A"))
        weapons = player.get("weapons", [])
        choices = ["All weapons"] + sorted(set(w.get("weapon", "Unknown weapon") for w in weapons))
        self.weapon_choices = choices
        if self.weapon_filter.get() not in choices:
            self.weapon_filter.set("All weapons")
        search = self.search.get().strip().casefold()
        selected = [w for w in weapons if
                    (self.weapon_filter.get() == "All weapons" or w.get("weapon") == self.weapon_filter.get())
                    and search in (str(w.get("weapon", "")) + " " + str(w.get("skinDisplayName", ""))).casefold()]
        if not selected:
            self.label(self.cards, "No matching equipment, or loadout data is not available yet.",
                       11, MUTED, wraplength=320, justify="left").pack(anchor="w", pady=25)
        for col in range(5):
            self.cards.columnconfigure(col, weight=1 if col < columns else 0, uniform="equipment" if col < columns else "")
        for index, item in enumerate(selected):
            surface = Surface(self.cards, fill=CARD, border=LINE, padding=14, radius=10)
            surface.grid(row=index // columns, column=index % columns, sticky="nsew", pady=(0, 13), padx=(0, 10))
            card = surface.body
            tk.Frame(card, bg=CYAN, height=2).pack(fill="x", pady=(0, 10))
            self.label(card, str(item.get("weapon", "Unknown weapon")).upper(), 9, CYAN, True).pack(anchor="w")
            self.image_label(card, item.get("skinDisplayIcon"), standard=str(item.get("skinDisplayName", "")).casefold().startswith("standard "))
            self.label(card, item.get("skinDisplayName") or "Unknown skin", 12, bold=True,
                       wraplength=210, justify="left").pack(anchor="w", pady=(3, 0))
            if item.get("variantDisplayName"):
                self.label(card, item["variantDisplayName"], 9, MUTED, wraplength=310).pack(anchor="w")
            if item.get("metadataStatus") == "unknown_skin":
                self.label(card, "Unrecognized skin ID: " + str(item.get("skin") or "unavailable"),
                           8, MUTED, wraplength=310, justify="left").pack(anchor="w", pady=5)
            if item.get("buddy_displayIcon"):
                self.label(card, "Equipped gun buddy", 9, MUTED).pack(anchor="w", pady=(8, 0))
                self.image_label(card, item["buddy_displayIcon"])

    def close(self):
        self.closed = True
        self.collector.stop_event.set()
        self.headshots.stop_event.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def self_test():
    from src.catalog import merge_weapons, WARDEN_ID, WARDEN_SKINS, resolve_weapon
    payload = sample_snapshot()
    assert len(payload["players"]) == 10
    assert team_summary(payload["players"])["leader"] == "Blue"
    assert allowed_art("https://media.valorant-api.com/test.png")
    assert not allowed_art("http://example.com/image.png")
    for skin_id, name, image in WARDEN_SKINS:
        record = resolve_weapon(WARDEN_ID, {"Sockets": {
            "bcef87d6-209b-46c6-8b19-fbe40bd95abc": {"Item": {"ID": skin_id}}}}, merge_weapons([]))
        assert record["skinDisplayName"] == name
    # Validate Tk/Tcl and Pillow imports without a display or network requests.
    interpreter = tk.Tcl()
    assert interpreter.eval("info patchlevel")
    from PIL import features
    assert features.check("webp")
    image = Image.new("RGBA", (2, 2))
    data = io.BytesIO()
    image.save(data, "PNG")
    assert data.getvalue().startswith(b"\x89PNG")
    root = tk.Tk()
    root.withdraw()
    window = TrackerWindow(root, start_collector=False)
    window.toggle_sample()
    root.update_idletasks()
    assert len(window.tree.get_children()) == 10
    assert window.team_labels["Blue"][0].cget("text") != "N/A"
    assert "Blue has the higher" in window.leader.cget("text")
    window.tree.selection_set("sample-6")
    window.select_player()
    assert window.selected == "sample-6"
    assert window.player_title.cget("text") == "Example player 7"
    window.search.set("Warden")
    window.render_loadout()
    assert len(window.cards.winfo_children()) == 1
    assert not window.collector.is_alive()
    assert not window.pending
    window.close()
    print("PASS: native desktop imports, Tcl, PNG decoding, Warden skins, team averages, roster widgets, player selection, loadout search, offline sample mode")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        try:
            try:
                set_process_identity()
            except (AttributeError, OSError):
                pass
            root = tk.Tk()
            root.withdraw()
            try:
                set_window_identity(root, Path(__file__).parent)
            except OSError:
                pass
            app = TrackerWindow(root, start_collector="--demo" not in sys.argv)
            if "--demo" in sys.argv:
                app.toggle_sample()
            root.deiconify()
            root.mainloop()
        except Exception:
            import traceback
            try:
                (Path(__file__).parent.parent / "desktop-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
            except OSError:
                pass
            try:
                messagebox.showerror("LoadoutRoom", "The desktop interface could not start. Extract the entire ZIP to a new folder and try again.")
            except Exception:
                pass
            raise



