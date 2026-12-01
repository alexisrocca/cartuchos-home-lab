"""Home Lab library: a carousel of 3D cartridges over the blurred cover of the
selected game, a shelf to jump between games, an "all games" grid with the
same backdrop, the Home Lab status, the launch screen and per-game settings.

The games, their data and the defaults come from the store and the settings;
nothing here knows about specific games.
"""

import logging
import math
import os
import shlex
import socket
import subprocess
from threading import Thread
from time import time
from typing import Any, Callable, Optional

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango

from cartridges import shared
from cartridges.cartridge_render import (HEIGHT_RATIO, Pose, cover_rect, draw_cartridge, point,
                                         rect, rgba, stops)
from cartridges.home_lab_stages import STAGES
from cartridges.remote_stream import (AUDIO_CONFIGS, BITRATE_RANGE, CODECS, DISPLAY_MODES,
                                      FPS_RANGE, RESOLUTIONS, game_video, host_command)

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


def library_games() -> list:
    """Visible games, most recently played first."""
    games = [game for game in shared.store
             if not (game.removed or game.blacklisted or game.hidden)]
    return sorted(games, key=lambda game: (-(game.last_played or 0), game.name.lower()))


def last_played_text(timestamp: int) -> str:
    if not timestamp:
        return _("Never played")
    days = int((time() - timestamp) // 86400)
    if days <= 0:
        return _("Played today")
    if days == 1:
        return _("Played yesterday")
    return _("Played {} days ago").format(days)


def origin_text(game) -> str:
    kind, _sep, steam_id = (game.remote_selection or "").partition(":")
    if kind == "steam" and steam_id:
        return "Steam"
    return "Wolf" if game.remote_app else game.source.split("_")[0].capitalize()


def meta_text(game) -> str:
    parts = []
    if game.remote_app:
        video = game_video(game)
        fps = _("display FPS") if video["fps_auto"] else f"{video['fps']} FPS"
        parts.append(f"{video['resolution']}p · {fps}")
    parts += [origin_text(game), last_played_text(game.last_played)]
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
            self.index = 0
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


# ------------------------------------------------------ estado del Home Lab

class ServerStatus(Gtk.Box):
    """“Home Lab encendido / apagado · Despertar”, as text in the header."""

    def __init__(self) -> None:
        super().__init__(spacing=8, valign=Gtk.Align.CENTER)
        self.add_css_class("home-server")
        self.append(Gtk.Image.new_from_icon_name("network-server-symbolic"))
        self.append(Gtk.Label(label="Home Lab", css_classes=["dim-label"]))
        self.state = Gtk.Label()
        self.append(self.state)
        self.wake = Gtk.Button(label=_("Wake up"), css_classes=["flat", "home-link"])
        self.wake.connect("clicked", self._wake)
        self.append(self.wake)
        self.mode = ""
        self.waking_until = 0.0
        self._set("unknown")
        self.check()
        GLib.timeout_add_seconds(10, self._tick)

    def _set(self, mode: str) -> None:
        self.mode = mode
        text = {"on": _("on"), "off": _("off"), "waking": _("waking up…"), "unknown": "…"}[mode]
        self.state.set_label(text)
        for css in ("on", "off", "waking"):
            self.state.remove_css_class(css)
        self.state.add_css_class(mode)
        self.wake.set_visible(mode == "off")

    def _tick(self) -> bool:
        self.check()
        return True

    def check(self) -> None:
        host = shared.schema.get_string("remote-host").strip()
        port = shared.schema.get_int("remote-port")

        def work() -> None:
            try:
                socket.create_connection((host, port), timeout=1.5).close()
                up = True
            except OSError:
                up = False
            GLib.idle_add(self._checked, up)

        if host:
            Thread(target=work, daemon=True).start()

    def _checked(self, up: bool) -> None:
        if up:
            self._set("on")
        elif time() < self.waking_until:
            self._set("waking")
        else:
            self._set("off")

    def _wake(self, *_args) -> None:
        command = shared.schema.get_string("remote-wake-command").strip()
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = []
        if not argv:
            shared.win.toast_overlay.add_toast(Adw.Toast.new(_("Configure a wake command in Preferences.")))
            return
        argv[0] = os.path.expanduser(argv[0])
        self.waking_until = time() + 180
        self._set("waking")

        def work() -> None:
            command_argv, env = host_command(argv)
            subprocess.run(command_argv, env=env, capture_output=True, timeout=60, check=False)

        Thread(target=work, daemon=True).start()
        GLib.timeout_add_seconds(3, self._poll_waking)

    def _poll_waking(self) -> bool:
        self.check()
        return self.mode == "waking" and time() < self.waking_until

    def launching(self) -> None:
        if self.mode != "on":
            self.waking_until = time() + 180
            self._set("waking")
            GLib.timeout_add_seconds(3, self._poll_waking)


# ------------------------------------------------------- ajustes del juego

class GameSettings(Gtk.Box):
    """Per-game streaming settings, saved as soon as they change."""

    def __init__(self, on_edit: Callable) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12, width_request=300)
        self.add_css_class("home-panel")
        self.game = None
        self.loading = False
        self.title = Gtk.Label(xalign=0, wrap=True, css_classes=["title-3"])
        self.append(self.title)
        group = Adw.PreferencesGroup()
        self.resolution = Adw.ComboRow(title=_("Resolution"), model=Gtk.StringList.new(list(RESOLUTIONS)))
        self.codec = Adw.ComboRow(title=_("Video codec"), model=Gtk.StringList.new(list(CODECS)))
        self.fps_auto = Adw.SwitchRow(title=_("Match the display"),
                                      subtitle=_("Frames per second = refresh rate of this screen"))
        self.fps = Adw.SpinRow.new_with_range(*FPS_RANGE, 1)
        self.fps.set_title(_("Frames per second"))
        self.fps_auto.bind_property("active", self.fps, "sensitive",
                                    GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.INVERT_BOOLEAN)
        self.bitrate = Adw.SpinRow.new_with_range(*BITRATE_RANGE, 1000)
        self.bitrate.set_title(_("Bitrate (kbps)"))
        self.window_mode = Adw.ComboRow(title=_("Window"), model=Gtk.StringList.new(
            [_("Borderless"), _("Fullscreen"), _("Windowed")]))
        self.audio = Adw.ComboRow(title=_("Audio"), model=Gtk.StringList.new(
            [_("Client default"), _("Stereo"), _("5.1 surround"), _("7.1 surround")]))
        self.mouse = Adw.SwitchRow(title=_("Relative mouse"))
        self.vsync = Adw.SwitchRow(title=_("V-Sync"), subtitle=_("No tearing; adds a little latency"))
        self.frame_pacing = Adw.SwitchRow(title=_("Frame pacing"),
                                          subtitle=_("Evenly spaced frames; needs V-Sync"))
        self.vsync.bind_property("active", self.frame_pacing, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        for row in (self.resolution, self.codec, self.fps_auto, self.fps, self.bitrate, self.vsync,
                    self.frame_pacing, self.window_mode, self.audio, self.mouse):
            group.add(row)
        for row in (self.resolution, self.codec, self.window_mode, self.audio):
            row.connect("notify::selected", self._changed)
        for row in (self.fps, self.bitrate):
            row.connect("notify::value", self._changed)
        self.mouse.connect("notify::active", self._changed)
        self.fps_auto.connect("notify::active", self._changed)
        self.vsync.connect("notify::active", self._changed)
        self.frame_pacing.connect("notify::active", self._changed)
        self.app_row = Adw.ActionRow(title=_("Wolf app"))
        group.add(self.app_row)
        self.append(group)
        edit = Gtk.Button(label=_("Edit name, cover and more…"), css_classes=["flat"], halign=Gtk.Align.START)
        edit.connect("clicked", lambda *_: on_edit(self.game))
        self.append(edit)

    def show(self, game) -> None:
        self.game = game
        if game is None:
            return
        self.loading = True
        video = game_video(game)
        self.title.set_label(game.name)
        self.resolution.set_selected(RESOLUTIONS.index(video["resolution"]))
        self.codec.set_selected(CODECS.index(video["codec"]))
        self.fps_auto.set_active(video["fps_auto"])
        self.fps.set_value(video["fps"])
        self.bitrate.set_value(video["bitrate"])
        self.window_mode.set_selected(DISPLAY_MODES.index(video["display_mode"]))
        self.audio.set_selected(AUDIO_CONFIGS.index(video["audio"]))
        self.mouse.set_active(game.remote_relative_mouse)
        self.vsync.set_active(game.remote_vsync)
        self.frame_pacing.set_active(game.remote_frame_pacing)
        self.app_row.set_subtitle(game.remote_app or "—")
        self.loading = False

    def _changed(self, *_args) -> None:
        if self.loading or self.game is None:
            return
        game = self.game
        game.remote_resolution = RESOLUTIONS[self.resolution.get_selected()]
        game.remote_codec = CODECS[self.codec.get_selected()]
        game.remote_fps = 0 if self.fps_auto.get_active() else round(self.fps.get_value())
        game.remote_bitrate = round(self.bitrate.get_value())
        game.remote_display_mode = DISPLAY_MODES[self.window_mode.get_selected()]
        game.remote_audio = AUDIO_CONFIGS[self.audio.get_selected()]
        game.remote_relative_mouse = self.mouse.get_active()
        game.remote_vsync = self.vsync.get_active()
        game.remote_frame_pacing = self.frame_pacing.get_active()
        game.save()
        shared.win.home.refresh_info()


# ---------------------------------------------------------- lanzamiento ----

class LaunchScreen(Gtk.Box):
    """The cartridge turning slowly while the stages of the launch go by."""

    def __init__(self, on_cancel: Callable) -> None:
        super().__init__(spacing=36, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.add_css_class("home-launch")
        self.cart = SpinningCartridge()
        self.append(self.cart)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, valign=Gtk.Align.CENTER, width_request=300)
        self.title = Gtk.Label(xalign=0, wrap=True, css_classes=["title-2"])
        self.stage = Gtk.Label(xalign=0, wrap=True, css_classes=["heading"])
        self.detail = Gtk.Label(xalign=0, wrap=True, css_classes=["dim-label"])
        self.spinner = Adw.Spinner(halign=Gtk.Align.START, width_request=22, height_request=22)
        self.action = Gtk.Button(label=_("Cancel"), halign=Gtk.Align.START, css_classes=["pill"])
        self.action.connect("clicked", lambda *_: on_cancel())
        for widget in (self.title, self.spinner, self.stage, self.detail, self.action):
            column.append(widget)
        self.append(column)

    def start(self, game) -> None:
        self.cart.set_game(game)
        self.title.set_label(game.name)
        self.stage.set_label(_("Preparing…"))
        self.detail.set_label("")
        self.spinner.set_visible(True)
        self.action.set_label(_("Cancel"))
        self.stage.remove_css_class("error")

    def event(self, key: str, detail: str) -> None:
        if key in STAGES:
            title, description = STAGES[key]
            self.stage.set_label(title)
            self.detail.set_label(description)

    def failed(self, message: str) -> None:
        self.spinner.set_visible(False)
        self.stage.set_label(_("Could not open the game"))
        self.stage.add_css_class("error")
        self.detail.set_label(message)
        self.action.set_label(_("Close"))


class SpinningCartridge(Gtk.Widget):
    __gtype_name__ = "HomeLabSpinningCartridge"

    def __init__(self) -> None:
        super().__init__()
        self.game = None
        self.set_size_request(190, 300)
        self.tick = 0
        self.connect("map", lambda *_: self._start())
        self.connect("unmap", lambda *_: self._stop())

    def _start(self) -> None:
        if not self.tick:
            self.tick = self.add_tick_callback(self._tick)

    def _stop(self) -> None:
        if self.tick:
            self.remove_tick_callback(self.tick)
            self.tick = 0

    def set_game(self, game) -> None:
        self.game = game

    def _tick(self, _widget, _clock) -> bool:
        self.queue_draw()
        return True

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        if self.game is None:
            return
        t = GLib.get_monotonic_time() / 1e6
        pose = Pose(origin_x=self.get_width() / 2, origin_y=self.get_height() / 2, width=160, perspective=900,
                    rot_y=math.sin(t * 1.25) * 18 - 3, y=-3 - math.sin(t * 2.5) * 3)
        draw_cartridge(snapshot, pose, TEXTURES.get(self.game), self.game.name,
                       self, self.get_scale_factor() * 1.25)


# --------------------------------------------------------------- vista -----

class LibraryHome(Adw.Bin):
    """The whole library page."""

    def __init__(self, window) -> None:
        super().__init__()
        self.window = window
        self.add_css_class("home")
        self.selection = Selection(self)
        self.refresh_pending = False

        view = Adw.ToolbarView(extend_content_to_top_edge=True)
        header = Adw.HeaderBar(css_classes=["flat", "home-header"])
        brand = Gtk.Label(label="CARTUCHOS", css_classes=["home-brand"])
        header.pack_start(brand)
        self.server = ServerStatus()
        header.pack_start(self.server)
        header.set_title_widget(Gtk.Box())
        menu_model = Gio.Menu()
        games_section = Gio.Menu()
        games_section.append(_("Import from Home Lab"), "app.import_home_lab")
        games_section.append(_("Show Hidden"), "win.show_hidden")
        app_section = Gio.Menu()
        app_section.append(_("Preferences"), "app.preferences")
        app_section.append(_("Keyboard Shortcuts"), "app.shortcuts")
        app_section.append(_("About Cartridges"), "app.about")
        menu_model.append_section(None, games_section)
        menu_model.append_section(None, app_section)
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text=_("Main Menu"), menu_model=menu_model)
        header.pack_end(menu)
        tabs = Gtk.Box(css_classes=["home-tabs"], spacing=18)
        self.tab_carousel = Gtk.ToggleButton(label=_("Carousel"), active=True, css_classes=["flat"])
        self.tab_all = Gtk.ToggleButton(label=_("All"), group=self.tab_carousel, css_classes=["flat"])
        self.tab_carousel.connect("toggled", lambda button: button.get_active() and self.show_page("carousel"))
        self.tab_all.connect("toggled", lambda button: button.get_active() and self.show_page("all"))
        tabs.append(self.tab_carousel)
        tabs.append(self.tab_all)
        header.pack_end(tabs)
        view.add_top_bar(header)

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
        self.meta = Gtk.Label(css_classes=["home-meta"])
        actions = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER, margin_top=4)
        self.play = Gtk.Button(label=_("Play"), css_classes=["home-play"])
        self.play.connect("clicked", lambda *_: self.launch())
        self.settings_button = Gtk.ToggleButton(label=_("Settings"), css_classes=["home-ghost"])
        self.settings_button.connect("toggled", lambda button: self.panel.set_reveal_child(button.get_active()))
        actions.append(self.play)
        actions.append(self.settings_button)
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

        # Lanzamiento.
        self.launch_screen = LaunchScreen(self._cancel_or_close)
        self.stack.add_named(self.launch_screen, "launch")

        # Ajustes del juego, desde la derecha.
        self.panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT, transition_duration=380,
                                  halign=Gtk.Align.END, valign=Gtk.Align.FILL)
        panel_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, css_classes=["home-panel-scroll"])
        self.settings = GameSettings(self._edit)
        panel_scroll.set_child(self.settings)
        self.panel.set_child(panel_scroll)
        self.panel.connect("notify::reveal-child", self._panel_toggled)
        overlay.add_overlay(self.panel)

        self.empty = Adw.StatusPage(icon_name="network-server-symbolic", title=_("No games yet"),
                                    description=_("Use Import from Home Lab in the main menu."))
        self.stack.add_named(self.empty, "empty")

        view.set_content(overlay)
        self.set_child(view)

        self.selection.connect("selected", lambda *_: self._selected())
        self.selection.connect("activated", lambda *_: self.launch())
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.page = "carousel"
        self.launching_game = None

    # -- datos --
    def schedule_refresh(self) -> None:
        if not self.refresh_pending:
            self.refresh_pending = True
            GLib.idle_add(self.refresh)

    def refresh(self) -> bool:
        self.refresh_pending = False
        games = library_games()
        if [g.game_id for g in games] != [g.game_id for g in self.selection.games]:
            self.selection.set_games(games)
            self._fill_grid()
        else:
            self.selection.games = games
            self.coverflow.queue_draw()
            self.shelf.queue_draw()
        self.refresh_info()
        if not games and self.page != "launch":
            self.stack.set_visible_child_name("empty")
        elif self.stack.get_visible_child_name() == "empty":
            self.stack.set_visible_child_name(self.page)
        return False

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
            self.settings.show(game)

    def _selected(self) -> None:
        game = self.selection.game
        if game is None:
            return
        self.backdrop.set_texture(TEXTURES.get(game))
        self.refresh_info()
        self.settings.show(game)
        self.window.active_game = game

    # -- páginas --
    def show_page(self, name: str) -> None:
        self.page = name
        if name == "all":
            self.panel.set_reveal_child(False)
        self.stack.set_visible_child_name(name)
        (self.tab_all if name == "all" else self.tab_carousel).set_active(True)
        if name == "carousel":
            game = self.selection.game
            if game:
                self.backdrop.set_texture(TEXTURES.get(game))

    def _grid_hover(self, game) -> None:
        self.backdrop.set_texture(TEXTURES.get(game))

    def _grid_pick(self, game) -> None:
        if game in self.selection.games:
            self.selection.go(self.selection.games.index(game))
        self.show_page("carousel")

    def _panel_toggled(self, *_args) -> None:
        shown = self.panel.get_reveal_child()
        if self.settings_button.get_active() != shown:
            self.settings_button.set_active(shown)
        if shown:
            self.settings.show(self.selection.game)

    def _edit(self, game) -> None:
        if game is None:
            return
        from cartridges.details_dialog import DetailsDialog  # pylint: disable=import-outside-toplevel
        DetailsDialog(game).present(self.window)

    # -- jugar --
    def launch(self) -> None:
        game = self.selection.game
        if game is not None:
            game.launch()

    def launch_started(self, game) -> None:
        self.launching_game = game
        self.panel.set_reveal_child(False)
        self.launch_screen.start(game)
        self.backdrop.set_texture(TEXTURES.get(game))
        self.stack.set_visible_child_name("launch")
        self.server.launching()

    def launch_event(self, key: str, detail: str) -> None:
        if self.launching_game is None:
            return
        if key == "error":
            self.launch_screen.failed(detail)
        elif key == "video":
            self._close_launch()
        else:
            self.launch_screen.event(key, detail)

    def launch_finished(self, error: Optional[str]) -> None:
        if self.launching_game is None:
            return
        if error:
            self.launch_screen.failed(error)
        else:
            self._close_launch()

    def _close_launch(self) -> None:
        self.launching_game = None
        self.server.check()
        self.stack.set_visible_child_name(self.page)
        self.schedule_refresh()

    def _cancel_or_close(self) -> None:
        progress = self.window.remote_progress
        if progress.pending:
            progress.cancel()
        self._close_launch()

    # -- teclado --
    def _key(self, _controller, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        focus = self.window.get_focus()
        if isinstance(focus, (Gtk.Text, Gtk.SpinButton)) or (focus and focus.is_ancestor(self.panel)):
            if keyval == Gdk.KEY_Escape:
                self.panel.set_reveal_child(False)
                return True
            return False
        if keyval == Gdk.KEY_Escape:
            if self.stack.get_visible_child_name() == "launch":
                self._cancel_or_close()
            elif self.panel.get_reveal_child():
                self.panel.set_reveal_child(False)
            elif self.page == "all":
                self.show_page("carousel")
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
        elif keyval in (Gdk.KEY_e, Gdk.KEY_E):
            self.panel.set_reveal_child(not self.panel.get_reveal_child())
        else:
            return False
        return True
