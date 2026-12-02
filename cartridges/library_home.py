"""Cartridge library: a carousel of 3D cartridges over the blurred cover of the
selected game, a shelf to jump between games, an "all games" grid with the
same backdrop, and a side panel with the selected game's details.

It replaces the grid and the sidebar of Cartridges but keeps what they did:
sources, search, sorting, hidden games, adding, importing, editing, hiding and
removing. Games are launched by Cartridges itself, on this computer.
"""

import logging
import math
import os
from time import time
from typing import Callable, Optional

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango

from cartridges import shared
from cartridges.cartridge_render import (HEIGHT_RATIO, Pose, cover_rect, draw_cartridge, point,
                                         rect, rgba, stops)
from cartridges.utils.relative_date import relative_date

EASE = Adw.Easing.EASE_OUT_CUBIC


# ---------------------------------------------------------------- datos ----

class Textures:
    """Cover textures by game, reloaded when the cover file changes."""

    def __init__(self) -> None:
        self.cache: dict[str, tuple[str, float, Optional[Gdk.Texture]]] = {}

    def get(self, game) -> Optional[Gdk.Texture]:
        path = game.get_cover_path()
        if path is None:
            return None
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return None
        cached = self.cache.get(game.game_id)
        if cached and cached[0] == str(path) and cached[1] == mtime:
            return cached[2]
        try:
            texture = Gdk.Texture.new_from_filename(str(path))
        except GLib.Error as error:
            logging.warning("Could not load the cover of %s: %s", game.name, error)
            texture = None
        self.cache[game.game_id] = (str(path), mtime, texture)
        return texture


TEXTURES = Textures()


def sort_name(game) -> str:
    return game.name.lower().removeprefix("the ")


def sort_games(games: list, mode: str) -> list:
    """The same orders as the Sort menu of Cartridges."""
    games = sorted(games, key=sort_name)
    if mode == "z-a":
        return games[::-1]
    if mode in ("newest", "oldest"):
        return sorted(games, key=lambda game: game.added or 0, reverse=mode == "newest")
    if mode == "last_played":
        return sorted(games, key=lambda game: game.last_played or 0, reverse=True)
    return games


def matches(game, text: str) -> bool:
    return not text or text in game.name.lower() or bool(game.developer and text in game.developer.lower())


def shown_games(hidden: bool) -> list:
    """Games of the library (or the hidden ones), before search and source."""
    return [game for game in shared.store
            if not (game.removed or game.blacklisted) and bool(game.hidden) == hidden]


def source_name(source_id: str) -> str:
    return shared.win.get_application().get_source_name(source_id)


def last_played_text(timestamp: int) -> str:
    if not timestamp:
        return _("Never played")
    days = int((time() - timestamp) // 86400)
    if days <= 0:
        return _("Played today")
    if days == 1:
        return _("Played yesterday")
    return _("Played {} days ago").format(days)


def meta_text(game) -> str:
    parts = [game.developer] if game.developer else []
    if game.base_source != "imported":
        parts.append(source_name(game.base_source))
    parts.append(last_played_text(game.last_played))
    return "   ·   ".join(parts)


def renderer_of(widget: Gtk.Widget) -> Optional[Gsk.Renderer]:
    native = widget.get_native()
    return native.get_renderer() if native is not None else None


def animate(widget: Gtk.Widget, start: float, end: float, ms: int,
            step: Callable[[float], None], done: Optional[Callable[[], None]] = None) -> Adw.Animation:
    animation = Adw.TimedAnimation.new(widget, start, end, ms, Adw.CallbackAnimationTarget.new(step))
    animation.set_easing(EASE)
    if done:
        animation.connect("done", lambda *_: done())
    animation.play()
    return animation


# --------------------------------------------------------------- fondo -----

class Backdrop(Gtk.Widget):
    """The selected cover, enlarged and blurred, with a crossfade.

    The blur is computed once per cover, small, and kept: re-blurring the
    whole window on every frame made the carousel stutter."""
    __gtype_name__ = "HomeLabBackdrop"

    SIZE = (320, 200)      # resolución del fondo desenfocado (se estira; es borroso igual)

    def __init__(self) -> None:
        super().__init__()
        self.current: Optional[Gdk.Texture] = None
        self.previous: Optional[Gdk.Texture] = None
        self.blurred: dict = {}
        self.waiting: set = set()
        self.mix = 1.0
        self.animation = None
        self.set_hexpand(True)
        self.set_vexpand(True)

    def set_texture(self, texture: Optional[Gdk.Texture]) -> None:
        if texture is self.current:
            return
        self.previous, self.current = self.current, texture
        if self.animation:
            self.animation.skip()
        self.mix = 0.0
        self.animation = animate(self, 0, 1, 650, self._step)

    def _step(self, value: float) -> None:
        self.mix = value
        self.queue_draw()

    def _blur(self, texture: Optional[Gdk.Texture]) -> Optional[Gdk.Texture]:
        """The blurred cover; if missing, it is rendered right after this frame."""
        if texture is None:
            return None
        cached = self.blurred.get(texture)
        if cached is None and texture not in self.waiting:
            self.waiting.add(texture)
            GLib.idle_add(self._render_blur, texture)
        return cached

    def _render_blur(self, texture: Gdk.Texture) -> bool:
        self.waiting.discard(texture)
        if self._make_blur(texture) is not None:
            self.queue_draw()
        return False

    def _make_blur(self, texture: Gdk.Texture) -> Optional[Gdk.Texture]:
        renderer = renderer_of(self)
        if renderer is None:
            return None
        width, height = self.SIZE
        pad = 18
        snap = Gtk.Snapshot()
        # Saturación algo más alta y brillo a la mitad.
        matrix = Graphene.Matrix()
        s, b = 1.35, 0.5
        lr, lg, lb = 0.2126 * (1 - s), 0.7152 * (1 - s), 0.0722 * (1 - s)
        matrix.init_from_float([(lr + s) * b, lr * b, lr * b, 0,
                                lg * b, (lg + s) * b, lg * b, 0,
                                lb * b, lb * b, (lb + s) * b, 0,
                                0, 0, 0, 1])
        offset = Graphene.Vec4()
        offset.init(0, 0, 0, 0)
        snap.push_color_matrix(matrix, offset)
        snap.push_blur(11)
        snap.append_scaled_texture(texture, Gsk.ScalingFilter.LINEAR,
                                   cover_rect(texture, -pad, -pad, width + 2 * pad, height + 2 * pad))
        snap.pop()
        snap.pop()
        node = snap.to_node()
        if node is None:
            return None
        result = renderer.render_texture(node, rect(0, 0, width, height))
        if len(self.blurred) > 32:
            self.blurred.pop(next(iter(self.blurred)))
        self.blurred[texture] = result
        return result

    def _layer(self, snapshot: Gtk.Snapshot, texture: Optional[Gdk.Texture], width: float, height: float) -> None:
        blurred = self._blur(texture)
        if blurred is not None:
            snapshot.append_scaled_texture(blurred, Gsk.ScalingFilter.LINEAR,
                                           cover_rect(blurred, 0, 0, width, height))

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        area = rect(0, 0, width, height)
        snapshot.append_color(rgba(.043, .051, .071), area)
        if self.previous is not None and self.mix < 1:
            self._layer(snapshot, self.previous, width, height)
        snapshot.push_opacity(self.mix)
        self._layer(snapshot, self.current, width, height)
        snapshot.pop()
        # Viñeta y oscurecido abajo, para que se lean el texto y el estante.
        center = point(width / 2, height * .38)
        snapshot.append_radial_gradient(area, center, width * .75, height * .85, 0, 1,
                                        stops((0.35, rgba(0, 0, 0, 0)), (1, rgba(.02, .027, .047, .8))))
        snapshot.append_linear_gradient(area, point(0, height * .62), point(0, height),
                                        stops((0, rgba(0, 0, 0, 0)), (1, rgba(.02, .027, .047, .85))))


# -------------------------------------------------------------- modelo -----

class Selection(GObject.Object):
    """Games and the selected one; `position` slides between indexes."""
    __gtype_name__ = "HomeLabSelection"
    __gsignals__ = {
        "moved": (GObject.SignalFlags.RUN_FIRST, None, ()),       # position cambió (animación)
        "selected": (GObject.SignalFlags.RUN_FIRST, None, ()),    # index cambió
        "activated": (GObject.SignalFlags.RUN_FIRST, None, ()),   # jugar el elegido
        "games-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, owner: Gtk.Widget) -> None:
        super().__init__()
        self.owner = owner
        self.games: list = []
        self.index = 0
        self.position = 0.0
        self.animation = None

    @property
    def game(self):
        return self.games[self.index] if self.games else None

    def set_games(self, games: list) -> None:
        current = self.game
        self.games = games
        if current in games:
            self.index = games.index(current)
        else:
            # Se ocultó o quitó el elegido: queda el que estaba al lado.
            self.index = max(0, min(self.index, len(games) - 1))
        self.position = float(self.index)
        self.emit("games-changed")
        self.emit("selected")
        self.emit("moved")

    def go(self, index: int) -> None:
        if not self.games:
            return
        index = max(0, min(len(self.games) - 1, index))
        if index == self.index:
            return
        self.index = index
        if self.animation:
            self.animation.pause()
        self.animation = animate(self.owner, self.position, float(index), 520, self._step)
        self.emit("selected")

    def _step(self, value: float) -> None:
        self.position = value
        self.emit("moved")


# ------------------------------------------------------------ carrusel -----

class CoverFlow(Gtk.Widget):
    """The 3D carousel. The selected cartridge faces you, slightly turned, and
    follows the pointer; the others turn aside, darken and leave the stage."""
    __gtype_name__ = "HomeLabCoverFlow"

    SPACING = 0.9      # separación entre cartuchos, en anchos de cartucho
    DEPTH = 0.75       # cuánto se alejan los de los costados, en anchos

    def __init__(self, selection: Selection) -> None:
        super().__init__()
        self.selection = selection
        self.parallax = (0.0, 0.0)
        self._parallax_target = (0.0, 0.0)
        self._parallax_tick = 0
        self._parallax_time = 0
        self.hits: list[tuple[int, Graphene.Rect]] = []
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(False)
        selection.connect("moved", lambda *_: self.queue_draw())

        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_parallax(0, 0))
        self.add_controller(motion)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.BOTH_AXES
                                               | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self._scrolled)
        self.add_controller(scroll)

    def do_measure(self, orientation, _for_size):
        return (200, 300, -1, -1) if orientation == Gtk.Orientation.VERTICAL else (300, 600, -1, -1)

    def _card_width(self) -> float:
        return max(80.0, min(self.get_height() * 0.84 / HEIGHT_RATIO, self.get_width() / 4.2))

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        games = self.selection.games
        if not games:
            return
        width = self._card_width()
        ox, oy = self.get_width() / 2, self.get_height() / 2
        position = self.selection.position
        poses = []
        for index, game in enumerate(games):
            d = index - position
            a = abs(d)
            if a > 2.6:
                continue
            near = min(a, 1.0)
            side = math.copysign(1, d) if d else 0
            px, py = self.parallax
            focus = 1 - near
            poses.append((a, index, game, Pose(
                origin_x=ox, origin_y=oy, width=width, perspective=width * 6,
                x=d * width * self.SPACING, z=-a * width * self.DEPTH,
                # Solo el del centro sigue al mouse.
                rot_y=-side * near * 40 - focus * 12 + focus * px * 22,
                rot_x=focus * 4 - focus * py * 12,
                scale=1 - near * 0.18,
                dim=min(0.96, near * 0.45 + max(0.0, a - 1.6) * 0.55))))
        self.hits = []
        for _a, index, game, pose in sorted(poses, key=lambda item: -item[0]):
            bounds = draw_cartridge(snapshot, pose, TEXTURES.get(game), game.name,
                                    self, self.get_scale_factor() * 1.25)
            self.hits.append((index, bounds))

    def _clicked(self, _gesture, _n, x: float, y: float) -> None:
        for index, bounds in reversed(self.hits):   # el de adelante primero
            if bounds.contains_point(point(x, y)):
                if index == self.selection.index:
                    self.selection.emit("activated")
                else:
                    self.selection.go(index)
                return

    def _motion(self, _controller, x: float, y: float) -> None:
        self._set_parallax(x / max(1, self.get_width()) - .5, y / max(1, self.get_height()) - .5)

    def _set_parallax(self, x: float, y: float) -> None:
        """Sets where the focused card should lean; it gets there smoothly
        (leaving the area used to snap it straight back)."""
        self._parallax_target = (x, y)
        if not self._parallax_tick:
            self._parallax_time = 0
            self._parallax_tick = self.add_tick_callback(self._ease_parallax)

    def _ease_parallax(self, _widget, clock) -> bool:
        now = clock.get_frame_time()
        dt = (now - self._parallax_time) / 1e6 if self._parallax_time else 1 / 60
        self._parallax_time = now
        keep = math.exp(-min(dt, 0.1) / 0.09)      # ~90 ms de constante de tiempo
        (x, y), (tx, ty) = self.parallax, self._parallax_target
        x, y = tx + (x - tx) * keep, ty + (y - ty) * keep
        done = abs(x - tx) < 1e-3 and abs(y - ty) < 1e-3
        self.parallax = (tx, ty) if done else (x, y)
        self.queue_draw()
        if done:
            self._parallax_tick = 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _scrolled(self, _controller, dx: float, dy: float) -> bool:
        step = dy or dx
        if step:
            self.selection.go(self.selection.index + (1 if step > 0 else -1))
        return True


class Shelf(Gtk.Widget):
    """A row of small cartridges facing you, to jump to any game. The selected
    one comes forward and straightens."""
    __gtype_name__ = "HomeLabShelf"

    CART = 46

    def __init__(self, selection: Selection) -> None:
        super().__init__()
        self.selection = selection
        self.hits: list[tuple[int, Graphene.Rect]] = []
        self.hover = -1
        self.raise_by: dict[int, float] = {}
        self.animations: dict[int, Adw.Animation] = {}
        self.set_hexpand(True)
        selection.connect("selected", lambda *_: self._retarget())
        selection.connect("games-changed", lambda *_: self._reset())
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self._set_hover(-1))
        self.add_controller(motion)

    def do_measure(self, orientation, _for_size):
        if orientation == Gtk.Orientation.VERTICAL:
            size = int(self.CART * HEIGHT_RATIO + 44)
            return (size, size, -1, -1)
        count = max(1, len(self.selection.games))
        size = count * (self.CART + 20)
        return (min(size, 200), size, -1, -1)

    def _target(self, index: int) -> float:
        if index == self.selection.index:
            return 1.0
        return 0.35 if index == self.hover else 0.0

    def _reset(self) -> None:
        self.raise_by = {index: self._target(index) for index in range(len(self.selection.games))}
        self.queue_resize()

    def _retarget(self) -> None:
        for index in range(len(self.selection.games)):
            target = self._target(index)
            start = self.raise_by.get(index, 0.0)
            if abs(start - target) < 1e-3:
                continue
            if index in self.animations:
                self.animations[index].pause()

            def step(value, index=index):
                self.raise_by[index] = value
                self.queue_draw()
            self.animations[index] = animate(self, start, target, 320, step)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        games = self.selection.games
        if not games:
            return
        gap = 20
        total = len(games) * self.CART + (len(games) - 1) * gap
        x0 = (self.get_width() - total) / 2
        base_y = self.get_height() - 18
        height = self.CART * HEIGHT_RATIO
        # Brillo suave en el piso.
        floor = rect(x0 - 40, base_y - 6, total + 80, 26)
        snapshot.append_radial_gradient(floor, point(x0 + total / 2, base_y + 6), total / 2 + 40, 13, 0, 1,
                                        stops((0, rgba(1, 1, 1, .08)), (1, rgba(1, 1, 1, 0))))
        self.hits = []
        for index, game in enumerate(games):
            lift = self.raise_by.get(index, 0.0)
            cx = x0 + index * (self.CART + gap) + self.CART / 2
            pose = Pose(origin_x=cx, origin_y=base_y - height / 2, width=self.CART, perspective=420,
                        y=-lift * 10, z=lift * 14, rot_y=-12 + lift * 6, rot_x=10 - lift * 4,
                        scale=1 + lift * 0.14, dim=0.4 * (1 - lift))
            self.hits.append((index, draw_cartridge(snapshot, pose, TEXTURES.get(game), game.name,
                                    self, self.get_scale_factor() * 1.25)))

    def _index_at(self, x: float, y: float) -> int:
        for index, bounds in self.hits:
            if bounds.contains_point(point(x, y)):
                return index
        return -1

    def _clicked(self, _gesture, _n, x: float, y: float) -> None:
        index = self._index_at(x, y)
        if index >= 0:
            self.selection.go(index)

    def _motion(self, _controller, x: float, y: float) -> None:
        self._set_hover(self._index_at(x, y))

    def _set_hover(self, index: int) -> None:
        if index != self.hover:
            self.hover = index
            self._retarget()


class CartridgeTile(Gtk.Widget):
    """One cartridge for the "all games" grid; it straightens and rises on hover."""
    __gtype_name__ = "HomeLabCartridgeTile"

    WIDTH = 96

    def __init__(self, game, on_hover: Callable, on_pick: Callable) -> None:
        super().__init__()
        self.game = game
        self.lift = 0.0
        self.animation = None
        self.set_cursor(Gdk.Cursor.new_from_name("pointer"))
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: (self._to(1.0), on_hover(game)))
        motion.connect("leave", lambda *_: self._to(0.0))
        self.add_controller(motion)
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: on_pick(game))
        self.add_controller(click)

    def do_measure(self, orientation, _for_size):
        size = int(self.WIDTH * 1.3) if orientation == Gtk.Orientation.HORIZONTAL else int(self.WIDTH * HEIGHT_RATIO + 26)
        return (size, size, -1, -1)

    def _to(self, target: float) -> None:
        if self.animation:
            self.animation.pause()

        def step(value):
            self.lift = value
            self.queue_draw()
        self.animation = animate(self, self.lift, target, 300, step)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        pose = Pose(origin_x=self.get_width() / 2, origin_y=self.get_height() / 2 + 6, width=self.WIDTH,
                    perspective=700, y=-self.lift * 8, rot_y=-14 * (1 - self.lift),
                    scale=1 + self.lift * 0.05, dim=0.0)
        draw_cartridge(snapshot, pose, TEXTURES.get(self.game), self.game.name,
                       self, self.get_scale_factor() * 1.25)



# --------------------------------------------------------- panel del juego

class GamePanel(Gtk.Box):
    """The selected game: its data and what can be done with it."""

    def __init__(self, on_edit: Callable, on_hide: Callable, on_remove: Callable) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14, width_request=300)
        self.add_css_class("home-panel")
        self.game = None
        self.title = Gtk.Label(xalign=0, wrap=True, css_classes=["title-3"])
        self.developer = Gtk.Label(xalign=0, wrap=True, css_classes=["home-meta"])
        self.append(self.title)
        self.append(self.developer)

        facts = Gtk.Grid(column_spacing=14, row_spacing=6, margin_top=4)
        self.facts = {}
        for row, (key, label) in enumerate((("source", _("Source")), ("added", _("Added")),
                                            ("played", _("Last played")))):
            facts.attach(Gtk.Label(label=label, xalign=0, css_classes=["home-meta"]), 0, row, 1, 1)
            value = Gtk.Label(xalign=0, wrap=True, hexpand=True)
            facts.attach(value, 1, row, 1, 1)
            self.facts[key] = value
        self.append(facts)

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10)
        edit = Gtk.Button(label=_("Edit"), css_classes=["home-ghost"])
        edit.connect("clicked", lambda *_: on_edit(self.game))
        self.hide_button = Gtk.Button(css_classes=["home-ghost"])
        self.hide_button.connect("clicked", lambda *_: on_hide(self.game))
        remove = Gtk.Button(label=_("Remove"), css_classes=["home-ghost", "home-danger"])
        remove.connect("clicked", lambda *_: on_remove(self.game))
        search_menu = Gio.Menu()
        for label, action in (("IGDB", "igdb_search"), ("SteamGridDB", "sgdb_search"),
                              ("ProtonDB", "protondb_search"), ("Lutris", "lutris_search"),
                              ("HowLongToBeat", "hltb_search")):
            search_menu.append(label, f"app.{action}")
        search = Gtk.MenuButton(label=_("Search on…"), menu_model=search_menu, css_classes=["home-ghost"])
        for widget in (edit, self.hide_button, search, remove):
            actions.append(widget)
        self.append(actions)

    def show(self, game) -> None:
        self.game = game
        if game is None:
            return
        self.title.set_label(game.name)
        self.developer.set_label(game.developer or "")
        self.developer.set_visible(bool(game.developer))
        self.facts["source"].set_label(source_name(game.base_source))
        self.facts["added"].set_label(relative_date(game.added) if game.added else "—")
        self.facts["played"].set_label(relative_date(game.last_played) if game.last_played else _("Never"))
        self.hide_button.set_label(_("Unhide") if game.hidden else _("Hide"))


# --------------------------------------------------------------- vista -----

class LibraryHome(Adw.Bin):
    """The whole library page."""

    def __init__(self, window) -> None:
        super().__init__()
        self.window = window
        self.add_css_class("home")
        self.selection = Selection(self)
        self.refresh_pending = False
        self.hidden = False
        self.source = "all"
        self.sources: list[str] = []
        self.page = "carousel"

        view = Adw.ToolbarView(extend_content_to_top_edge=True)
        header = Adw.HeaderBar(css_classes=["flat", "home-header"])
        brand = Gtk.Label(label="CARTUCHOS", css_classes=["home-brand"])
        header.pack_start(brand)
        self.source_list = Gtk.StringList()
        self.source_picker = Gtk.DropDown(model=self.source_list, css_classes=["flat", "home-source"],
                                          tooltip_text=_("Source"))
        self.source_picker.connect("notify::selected", self._source_picked)
        header.pack_start(self.source_picker)
        self.hidden_badge = Gtk.Button(label=_("Hidden Games"), css_classes=["flat", "home-link"],
                                       tooltip_text=_("Back to the library"), visible=False)
        self.hidden_badge.connect("clicked", lambda *_: self.toggle_hidden())
        header.pack_start(self.hidden_badge)
        header.set_title_widget(Gtk.Box())

        menu_model = Gio.Menu()
        library_section = Gio.Menu()
        sort_menu = Gio.Menu()
        for label, target in ((_("A-Z"), "a-z"), (_("Z-A"), "z-a"), (_("Newest"), "newest"),
                              (_("Oldest"), "oldest"), (_("Last Played"), "last_played")):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value("win.sort_by", GLib.Variant("s", target))
            sort_menu.append_item(item)
        library_section.append_submenu(_("Sort"), sort_menu)
        library_section.append(_("Show Hidden"), "win.show_hidden")
        app_section = Gio.Menu()
        app_section.append(_("Preferences"), "app.preferences")
        app_section.append(_("Keyboard Shortcuts"), "app.shortcuts")
        app_section.append(_("About Cartridges"), "app.about")
        menu_model.append_section(None, library_section)
        menu_model.append_section(None, app_section)
        self.menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text=_("Main Menu"),
                                   menu_model=menu_model)
        header.pack_end(self.menu)

        add_menu = Gio.Menu()
        add_section = Gio.Menu()
        add_section.append(_("Add Game"), "app.add_game")
        import_section = Gio.Menu()
        import_section.append(_("Import"), "app.import")
        add_menu.append_section(None, add_section)
        add_menu.append_section(None, import_section)
        header.pack_end(Gtk.MenuButton(icon_name="list-add-symbolic", tooltip_text=_("Add Games"),
                                       menu_model=add_menu))
        self.search_button = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text=_("Search"))
        header.pack_end(self.search_button)

        tabs = Gtk.Box(css_classes=["home-tabs"], spacing=18)
        self.tab_carousel = Gtk.ToggleButton(label=_("Carousel"), active=True, css_classes=["flat"])
        self.tab_all = Gtk.ToggleButton(label=_("All"), group=self.tab_carousel, css_classes=["flat"])
        self.tab_carousel.connect("toggled", lambda button: button.get_active() and self.show_page("carousel"))
        self.tab_all.connect("toggled", lambda button: button.get_active() and self.show_page("all"))
        tabs.append(self.tab_carousel)
        tabs.append(self.tab_all)
        header.pack_end(tabs)
        view.add_top_bar(header)

        # Buscar: como en Cartridges, empezar a escribir abre la búsqueda.
        self.search_entry = Gtk.SearchEntry(placeholder_text=_("Search"), width_chars=30)
        self.search_entry.connect("search-changed", lambda *_: self.schedule_refresh())
        self.search_entry.connect("activate", lambda *_: self.play.grab_focus())
        self.search_bar = Gtk.SearchBar(child=self.search_entry, css_classes=["home-search"],
                                        show_close_button=False)
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.bind_property("search-mode-enabled", self.search_button, "active",
                                      GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.search_bar.connect("notify::search-mode-enabled", self._search_mode)
        view.add_top_bar(self.search_bar)

        overlay = Gtk.Overlay()
        self.backdrop = Backdrop()
        overlay.set_child(self.backdrop)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=380)
        overlay.add_overlay(self.stack)

        # Carrusel: cartuchos, datos del elegido y estante.
        carousel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=52)
        self.coverflow = CoverFlow(self.selection)
        carousel.append(self.coverflow)
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER, margin_top=6)
        self.title = Gtk.Label(css_classes=["home-title"], ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
        self.meta = Gtk.Label(css_classes=["home-meta"], ellipsize=Pango.EllipsizeMode.END, max_width_chars=70)
        actions = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER, margin_top=4)
        self.play = Gtk.Button(label=_("Play"), css_classes=["home-play"])
        self.play.connect("clicked", lambda *_: self.launch())
        self.details_button = Gtk.ToggleButton(label=_("Details"), css_classes=["home-ghost"])
        self.details_button.connect("toggled", lambda button: self.panel.set_reveal_child(button.get_active()))
        actions.append(self.play)
        actions.append(self.details_button)
        for widget in (self.title, self.meta, actions):
            info.append(widget)
        carousel.append(info)
        self.shelf = Shelf(self.selection)
        self.shelf.set_margin_top(8)
        carousel.append(self.shelf)
        self.stack.add_named(carousel, "carousel")

        # Todos: la misma estética, en grilla.
        self.grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, valign=Gtk.Align.START,
                                halign=Gtk.Align.CENTER, column_spacing=6, row_spacing=10, max_children_per_line=8,
                                margin_top=64, margin_bottom=24, margin_start=24, margin_end=24,
                                css_classes=["home-grid"])
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(self.grid)
        self.stack.add_named(scroller, "all")

        # El juego elegido, desde la derecha.
        self.panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT, transition_duration=380,
                                  halign=Gtk.Align.END, valign=Gtk.Align.FILL)
        panel_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, css_classes=["home-panel-scroll"])
        self.details = GamePanel(self._edit, self._toggle_game_hidden, self._remove)
        panel_scroll.set_child(self.details)
        self.panel.set_child(panel_scroll)
        self.panel.connect("notify::reveal-child", self._panel_toggled)
        overlay.add_overlay(self.panel)

        self.empty = Adw.StatusPage(css_classes=["home-status"])
        self.stack.add_named(self.empty, "empty")

        view.set_content(overlay)
        self.set_child(view)

        self.selection.connect("selected", lambda *_: self._selected())
        self.selection.connect("activated", lambda *_: self.launch())
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

    # -- datos --
    def schedule_refresh(self) -> None:
        if not self.refresh_pending:
            self.refresh_pending = True
            GLib.idle_add(self.refresh)

    def refresh(self) -> bool:
        self.refresh_pending = False
        base = shown_games(self.hidden)
        self._update_sources(base)
        text = self.search_entry.get_text().lower()
        games = sort_games([game for game in base
                            if matches(game, text) and self.source in ("all", game.base_source)],
                           self.window.sort_state)
        if [g.game_id for g in games] != [g.game_id for g in self.selection.games]:
            self.selection.set_games(games)
            self._fill_grid()
        else:
            self.selection.games = games
            self.coverflow.queue_draw()
            self.shelf.queue_draw()
        self.refresh_info()
        if not games:
            self._show_empty(bool(base))
            self.panel.set_reveal_child(False)
            self.stack.set_visible_child_name("empty")
        elif self.stack.get_visible_child_name() == "empty":
            self.stack.set_visible_child_name(self.page)
        self.play.set_sensitive(bool(games))
        return False

    def _show_empty(self, filtered: bool) -> None:
        if filtered:
            icon, title, description = "system-search-symbolic", _("No Games Found"), _("Try a different search")
        elif self.hidden:
            icon, title, description = ("view-conceal-symbolic", _("No Hidden Games"),
                                        _("Games you hide will appear here"))
        else:
            icon, title, description = ("applications-games-symbolic", _("No Games"),
                                        _("Use the + button to add games"))
        self.empty.set_icon_name(icon)
        self.empty.set_title(title)
        self.empty.set_description(description)

    def _update_sources(self, games: list) -> None:
        """The source picker lists the sources that have games, the biggest first."""
        counts: dict[str, int] = {}
        for game in games:
            counts[game.base_source] = counts.get(game.base_source, 0) + 1
        sources = ["all"] + sorted(counts, key=lambda source: (-counts[source], source_name(source).lower()))
        if sources != self.sources:
            self.sources = sources
            selected = self.source if self.source in sources else "all"
            self.source = "all"   # mientras se rearma la lista, sin filtrar
            self.source_list.splice(0, self.source_list.get_n_items(), [source_name(s) for s in sources])
            self.source_picker.set_selected(sources.index(selected))
            self.source = selected
        self.source_picker.set_visible(len(sources) > 2 or self.source != "all")

    def _source_picked(self, *_args) -> None:
        index = self.source_picker.get_selected()
        if 0 <= index < len(self.sources) and self.sources[index] != self.source:
            self.source = self.sources[index]
            self.schedule_refresh()

    def _fill_grid(self) -> None:
        while child := self.grid.get_first_child():
            self.grid.remove(child)
        # Tantas columnas como juegos (hasta 8): así la fila queda centrada.
        self.grid.set_max_children_per_line(max(1, min(8, len(self.selection.games))))
        for game in self.selection.games:
            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            cell.append(CartridgeTile(game, self._grid_hover, self._grid_pick))
            cell.append(Gtk.Label(label=game.name, css_classes=["home-grid-name"], ellipsize=Pango.EllipsizeMode.END,
                                  max_width_chars=14))
            self.grid.append(cell)

    def refresh_info(self) -> None:
        game = self.selection.game
        if game is None:
            return
        self.title.set_label(game.name)
        self.meta.set_label(meta_text(game))
        if self.panel.get_reveal_child():
            self.details.show(game)

    def _selected(self) -> None:
        game = self.selection.game
        if game is None:
            self.backdrop.set_texture(None)
            return
        self.backdrop.set_texture(TEXTURES.get(game))
        self.refresh_info()
        self.details.show(game)
        self.window.active_game = game

    # -- páginas --
    def show_page(self, name: str) -> None:
        self.page = name
        if name == "all":
            self.panel.set_reveal_child(False)
        if self.selection.games:
            self.stack.set_visible_child_name(name)
        (self.tab_all if name == "all" else self.tab_carousel).set_active(True)
        if name == "carousel":
            game = self.selection.game
            if game:
                self.backdrop.set_texture(TEXTURES.get(game))

    def toggle_hidden(self) -> None:
        """Show the hidden games instead of the library, or go back."""
        self.hidden = not self.hidden
        self.hidden_badge.set_visible(self.hidden)
        self.source = "all"
        self.sources = []
        self.search_bar.set_search_mode(False)
        self.schedule_refresh()

    def toggle_search(self) -> None:
        self.search_bar.set_search_mode(not self.search_bar.get_search_mode())

    def search(self, text: str) -> None:
        self.search_bar.set_search_mode(True)
        self.search_entry.set_text(text)

    def _search_mode(self, *_args) -> None:
        if self.search_bar.get_search_mode():
            self.search_entry.grab_focus()
        else:
            self.search_entry.set_text("")
            self.play.grab_focus()

    def _grid_hover(self, game) -> None:
        self.backdrop.set_texture(TEXTURES.get(game))

    def _grid_pick(self, game) -> None:
        if game in self.selection.games:
            self.selection.go(self.selection.games.index(game))
        self.show_page("carousel")

    def _panel_toggled(self, *_args) -> None:
        shown = self.panel.get_reveal_child()
        if self.details_button.get_active() != shown:
            self.details_button.set_active(shown)
        if shown:
            self.details.show(self.selection.game)

    # -- acciones sobre el juego --
    def _edit(self, game) -> None:
        if game is None:
            return
        from cartridges.details_dialog import DetailsDialog  # pylint: disable=import-outside-toplevel
        DetailsDialog(game).present(self.window)

    def _toggle_game_hidden(self, game) -> None:
        if game is not None:
            game.toggle_hidden()

    def _remove(self, game) -> None:
        if game is not None:
            game.remove_game()

    def launch(self) -> None:
        game = self.selection.game
        if game is not None:
            game.launch()

    # -- teclado --
    def _key(self, _controller, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        focus = self.window.get_focus()
        if focus and focus.is_ancestor(self.search_bar):
            if keyval in (Gdk.KEY_Down, Gdk.KEY_Tab):
                self.play.grab_focus()
                return True
            return False   # Escape la cierra la propia barra
        if isinstance(focus, (Gtk.Text, Gtk.SpinButton)) or (focus and focus.is_ancestor(self.panel)):
            if keyval == Gdk.KEY_Escape:
                self.panel.set_reveal_child(False)
                self.play.grab_focus()
                return True
            return False
        if keyval == Gdk.KEY_Escape:
            if self.panel.get_reveal_child():
                self.panel.set_reveal_child(False)
            elif self.search_bar.get_search_mode():
                self.search_bar.set_search_mode(False)
            elif self.page == "all":
                self.show_page("carousel")
            elif self.hidden:
                self.toggle_hidden()
            else:
                return False
            return True
        if self.page != "carousel" or self.stack.get_visible_child_name() != "carousel":
            return False
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
            self.selection.go(self.selection.index - 1)
        elif keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
            self.selection.go(self.selection.index + 1)
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.launch()
        else:
            return False
        return True
