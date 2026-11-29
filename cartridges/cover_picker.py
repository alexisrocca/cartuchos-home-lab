"""Cover picker: browse SteamGridDB (and Steam, for Steam games) and choose a
cover instead of taking the first automatic match."""

import logging
import tempfile
from threading import Thread
from typing import Any, Callable, Optional

import requests
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from cartridges import shared

API = "https://www.steamgriddb.com/api/v2/"
STEAM_COVER = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/library_600x900_2x.jpg"
STEAM_COVER_SMALL = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/library_600x900.jpg"


def run_async(work: Callable[[], Any], done: Callable[[Any, Optional[Exception]], None]) -> None:
    """Run work() in a thread and call done(result, error) on the main loop."""

    def target() -> None:
        try:
            result, error = work(), None
        except Exception as exc:  # pylint: disable=broad-exception-caught
            result, error = None, exc
        GLib.idle_add(done, result, error)

    Thread(target=target, daemon=True).start()


class CoverPicker(Adw.Dialog):
    """Lists SteamGridDB matches for a search and their 600x900 covers.
    Choosing one downloads it and calls on_chosen(path)."""

    def __init__(self, game_name: str, steam_id: str, on_chosen: Callable[[str], None]) -> None:
        super().__init__(title=_("Choose a Cover"), content_width=760, content_height=680)
        self.on_chosen = on_chosen
        self.steam_id = steam_id
        self.games: list[dict] = []
        self.generation = 0
        self.headers = {"Authorization": f"Bearer {shared.schema.get_string('sgdb-key')}"}

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=6, margin_bottom=12, margin_start=12, margin_end=12)

        search_row = Gtk.Box(spacing=6)
        self.search = Gtk.SearchEntry(text=game_name, hexpand=True,
                                      placeholder_text=_("Search SteamGridDB"))
        self.search.connect("activate", lambda *_: self.find_games())
        self.matches = Gtk.DropDown(model=Gtk.StringList(), hexpand=True)
        self.matches.connect("notify::selected", lambda *_: self.load_covers())
        search_row.append(self.search)
        search_row.append(self.matches)
        box.append(search_row)

        self.status = Gtk.Label(wrap=True, xalign=0, css_classes=["dim-label"])
        box.append(self.status)

        self.grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                min_children_per_line=3, max_children_per_line=6,
                                row_spacing=12, column_spacing=12, valign=Gtk.Align.START)
        self.grid.connect("child-activated", self.choose)
        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(self.grid)
        box.append(scroller)

        view.set_content(box)
        self.set_child(view)

        if not shared.schema.get_string("sgdb-key"):
            self.status.set_label(_("Add a SteamGridDB API key in Preferences → SteamGridDB "
                                    "to browse covers."))
        self.find_games(initial=True)

    # Searching --------------------------------------------------------------

    def find_games(self, initial: bool = False) -> None:
        query = self.search.get_text().strip()
        use_steam = initial and self.steam_id
        if not query and not use_steam:
            return
        self.status.set_label(_("Searching…"))

        def work() -> list[dict]:
            if use_steam:
                res = requests.get(f"{API}games/steam/{self.steam_id}", headers=self.headers, timeout=8)
                if res.ok:
                    return [res.json()["data"]]
            res = requests.get(f"{API}search/autocomplete/{requests.utils.quote(query)}",
                               headers=self.headers, timeout=8)
            res.raise_for_status()
            return res.json()["data"]

        def done(games: Optional[list[dict]], error: Optional[Exception]) -> None:
            if error:
                self.status.set_label(_("Could not search SteamGridDB: {}").format(error))
                if self.steam_id:
                    self.show_covers([])
                return
            self.games = games or []
            labels = []
            for game in self.games:
                year = GLib.DateTime.new_from_unix_utc(game["release_date"]).get_year() \
                    if game.get("release_date") else None
                labels.append(f"{game['name']} ({year})" if year else game["name"])
            self.matches.set_model(Gtk.StringList.new(labels))
            if not self.games:
                self.status.set_label(_("No games found. Try another name."))
                self.show_covers([])
            else:
                self.matches.set_selected(0)
                self.load_covers()

        run_async(work, done)

    def load_covers(self) -> None:
        index = self.matches.get_selected()
        if index == Gtk.INVALID_LIST_POSITION or index >= len(self.games):
            return
        game_id = self.games[index]["id"]
        self.generation += 1
        generation = self.generation
        self.status.set_label(_("Loading covers…"))
        animated = shared.schema.get_boolean("sgdb-animated")

        def work() -> list[dict]:
            types = "static,animated" if animated else "static"
            res = requests.get(f"{API}grids/game/{game_id}?dimensions=600x900&types={types}"
                               "&nsfw=false&humor=false", headers=self.headers, timeout=8)
            res.raise_for_status()
            return res.json()["data"]

        def done(grids: Optional[list[dict]], error: Optional[Exception]) -> None:
            if generation != self.generation:
                return
            if error:
                self.status.set_label(_("Could not load covers: {}").format(error))
                return
            self.show_covers(grids or [])

        run_async(work, done)

    # Showing ----------------------------------------------------------------

    def show_covers(self, grids: list[dict]) -> None:
        while child := self.grid.get_first_child():
            self.grid.remove(child)
        options = []
        if self.steam_id:
            options.append({"thumb": STEAM_COVER_SMALL.format(self.steam_id),
                            "url": STEAM_COVER.format(self.steam_id),
                            "fallback": STEAM_COVER_SMALL.format(self.steam_id),
                            "label": _("Steam (official)")})
        for grid in grids:
            options.append({"thumb": grid.get("thumb") or grid["url"], "url": grid["url"],
                            "label": grid.get("author", {}).get("name", "")})
        if not options:
            self.status.set_label(_("This game has no 600×900 covers on SteamGridDB."))
            return
        self.status.set_label(_("Click a cover to use it."))
        for option in options:
            picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, width_request=150,
                                  height_request=225, css_classes=["card"])
            caption = Gtk.Label(label=option["label"], ellipsize=Pango.EllipsizeMode.END, max_width_chars=18,
                                css_classes=["caption", "dim-label"])
            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            cell.append(picture)
            cell.append(caption)
            child = Gtk.FlowBoxChild(child=cell, tooltip_text=option["label"])
            child.option = option  # type: ignore[attr-defined]
            self.grid.append(child)
            self.load_thumb(picture, option["thumb"], self.generation)

    def load_thumb(self, picture: Gtk.Picture, url: str, generation: int) -> None:
        def work() -> Gdk.Texture:
            res = requests.get(url, timeout=10)
            res.raise_for_status()
            return Gdk.Texture.new_from_bytes(GLib.Bytes.new(res.content))

        def done(texture: Optional[Gdk.Texture], error: Optional[Exception]) -> None:
            if generation == self.generation and texture is not None:
                picture.set_paintable(texture)
            elif error:
                logging.debug("Cover thumbnail failed: %s", error)

        run_async(work, done)

    # Choosing ---------------------------------------------------------------

    def choose(self, _box: Gtk.FlowBox, child: Gtk.FlowBoxChild) -> None:
        option = child.option  # type: ignore[attr-defined]
        self.status.set_label(_("Downloading…"))
        self.grid.set_sensitive(False)

        def work() -> str:
            res = requests.get(option["url"], timeout=20)
            if not res.ok and option.get("fallback"):
                res = requests.get(option["fallback"], timeout=20)
            res.raise_for_status()
            suffix = "." + option["url"].rsplit(".", 1)[-1].split("?")[0][:4]
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as file:
                file.write(res.content)
                return file.name

        def done(path: Optional[str], error: Optional[Exception]) -> None:
            self.grid.set_sensitive(True)
            if error or not path:
                self.status.set_label(_("Could not download the cover: {}").format(error))
                return
            self.on_chosen(path)
            self.close()

        run_async(work, done)
