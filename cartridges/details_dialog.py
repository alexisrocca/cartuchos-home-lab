# details_dialog.py
#
# Copyright 2022-2024 kramo
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

# pyright: reportAssignmentType=none

import shlex
from pathlib import Path
from sys import platform
from time import time
from typing import Any, Optional

from gi.repository import Adw, Gio, GLib, GObject, Gtk
from PIL import Image, UnidentifiedImageError

from cartridges import shared
from cartridges.errors.friendly_error import FriendlyError
from cartridges.game import Game
from cartridges.cover_picker import CoverPicker
from cartridges.game_cover import GameCover
from cartridges.remote_stream import (
    AUDIO_CONFIGS, BITRATE_RANGE, CODECS, DISPLAY_MODES, FPS_RANGE, RESOLUTIONS, game_video,
)
from cartridges.store.managers.cover_manager import CoverManager
from cartridges.store.managers.sgdb_manager import SgdbManager
from cartridges.utils.create_dialog import create_dialog
from cartridges.utils.save_cover import convert_cover, save_cover


@Gtk.Template(resource_path=shared.PREFIX + "/gtk/details-dialog.ui")
class DetailsDialog(Adw.Dialog):
    __gtype_name__ = "DetailsDialog"

    cover_overlay: Gtk.Overlay = Gtk.Template.Child()
    cover: Gtk.Picture = Gtk.Template.Child()
    cover_button_edit: Gtk.Button = Gtk.Template.Child()
    cover_button_search: Gtk.Button = Gtk.Template.Child()
    cover_button_delete_revealer: Gtk.Revealer = Gtk.Template.Child()
    cover_button_delete: Gtk.Button = Gtk.Template.Child()
    spinner: Adw.Spinner = Gtk.Template.Child()

    name: Adw.EntryRow = Gtk.Template.Child()
    developer: Adw.EntryRow = Gtk.Template.Child()
    executable: Adw.EntryRow = Gtk.Template.Child()

    exec_info_label: Gtk.Label = Gtk.Template.Child()
    exec_info_popover: Gtk.Popover = Gtk.Template.Child()
    file_chooser_button: Gtk.Button = Gtk.Template.Child()

    apply_button: Gtk.Button = Gtk.Template.Child()

    cover_changed: bool = False

    is_open: bool = False

    def __init__(self, game: Optional[Game] = None, **kwargs: Any):
        super().__init__(**kwargs)

        # Make it so only one dialog can be open at a time
        self.__class__.is_open = True
        self.connect("closed", lambda *_: self.set_is_open(False))

        self.game: Optional[Game] = game
        self.game_cover: GameCover = GameCover({self.cover})

        if self.game:
            self.set_title(_("Game Details"))
            self.name.set_text(self.game.name)
            if self.game.developer:
                self.developer.set_text(self.game.developer)
            self.executable.set_text(self.game.executable)
            self.apply_button.set_label(_("Apply"))

            self.game_cover.new_cover(self.game.get_cover_path())
            if self.game_cover.get_texture():
                self.cover_button_delete_revealer.set_reveal_child(True)
        else:
            self.set_title(_("Add New Game"))
            self.apply_button.set_label(_("Add"))

        # Juego en el Home Lab: la app de Wolf que lo abre y, si es de Steam, su
        # ID para esperar a que arranque antes de mostrar el video.
        self.remote_app = Adw.EntryRow(title=_("Wolf app (streams from the Home Lab)"))
        self.remote_steam_id = Adw.EntryRow(title=_("Optional Steam game ID"))
        self.remote_steam_id.set_input_purpose(Gtk.InputPurpose.DIGITS)
        self.remote_relative_mouse = Adw.SwitchRow(title=_("Use relative mouse for this game"))
        if game:
            self.remote_app.set_text(game.remote_app)
            kind, _sep, steam_id = game.remote_selection.partition(":")
            self.remote_steam_id.set_text(steam_id if kind == "steam" else "")
            self.remote_relative_mouse.set_active(game.remote_relative_mouse)
        group = self.executable.get_ancestor(Adw.PreferencesGroup)
        for row in (self.remote_app, self.remote_steam_id, self.remote_relative_mouse):
            group.add(row)

        # Transmisión de este juego: muestra lo que usaría (lo propio o el valor
        # por omisión) y al aplicar queda guardado en el juego.
        video = game_video(game)
        self.remote_resolution = Adw.ComboRow(
            title=_("Resolution"), model=Gtk.StringList.new(list(RESOLUTIONS)))
        self.remote_resolution.set_selected(RESOLUTIONS.index(video["resolution"]))
        self.remote_codec = Adw.ComboRow(
            title=_("Video codec"), model=Gtk.StringList.new(list(CODECS)))
        self.remote_codec.set_selected(CODECS.index(video["codec"]))
        self.remote_fps_auto = Adw.SwitchRow(title=_("Match the display"),
                                             subtitle=_("Frames per second = refresh rate of this screen"))
        self.remote_fps_auto.set_active(video["fps_auto"])
        self.remote_fps = Adw.SpinRow.new_with_range(*FPS_RANGE, 1)
        self.remote_fps.set_title(_("Frames per second"))
        self.remote_fps.set_value(video["fps"])
        self.remote_fps_auto.bind_property("active", self.remote_fps, "sensitive",
                                           GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.INVERT_BOOLEAN)
        self.remote_bitrate = Adw.SpinRow.new_with_range(*BITRATE_RANGE, 1000)
        self.remote_bitrate.set_title(_("Bitrate (kbps)"))
        self.remote_bitrate.set_value(video["bitrate"])
        self.remote_display_mode = Adw.ComboRow(
            title=_("Window"),
            model=Gtk.StringList.new([_("Borderless"), _("Fullscreen"), _("Windowed")]))
        self.remote_display_mode.set_selected(DISPLAY_MODES.index(video["display_mode"]))
        self.remote_audio = Adw.ComboRow(
            title=_("Audio"),
            model=Gtk.StringList.new([_("Client default"), _("Stereo"), _("5.1 surround"),
                                      _("7.1 surround")]))
        self.remote_audio.set_selected(AUDIO_CONFIGS.index(video["audio"]))
        self.remote_vsync = Adw.SwitchRow(title=_("V-Sync"), subtitle=_("No tearing; adds a little latency"))
        self.remote_vsync.set_active(video["vsync"])
        self.remote_frame_pacing = Adw.SwitchRow(title=_("Frame pacing"),
                                                 subtitle=_("Evenly spaced frames; needs V-Sync"))
        self.remote_frame_pacing.set_active(getattr(game, "remote_frame_pacing", True))
        self.remote_vsync.bind_property("active", self.remote_frame_pacing, "sensitive",
                                        GObject.BindingFlags.SYNC_CREATE)
        streaming = Adw.PreferencesGroup(title=_("Streaming"))
        for row in (self.remote_resolution, self.remote_codec, self.remote_fps_auto, self.remote_fps, self.remote_bitrate,
                    self.remote_vsync, self.remote_frame_pacing, self.remote_display_mode, self.remote_audio):
            streaming.add(row)
        group.get_ancestor(Adw.PreferencesPage).add(streaming)

        image_filter = Gtk.FileFilter(name=_("Images"))

        # .palm and .pdf are write-only
        for extension in set(Image.registered_extensions()) - {".palm", ".pdf"}:
            image_filter.add_suffix(extension[1:])

        image_filter.add_suffix("svg")  # Gdk.Texture supports .svg but PIL doesn't

        image_filters = Gio.ListStore.new(Gtk.FileFilter)
        image_filters.append(image_filter)

        exec_filter = Gtk.FileFilter(name=_("Executables"))
        exec_filter.add_mime_type("application/x-executable")

        exec_filters = Gio.ListStore.new(Gtk.FileFilter)
        exec_filters.append(exec_filter)

        self.image_file_dialog = Gtk.FileDialog()
        self.image_file_dialog.set_filters(image_filters)
        self.image_file_dialog.set_default_filter(image_filter)

        self.exec_file_dialog = Gtk.FileDialog()
        self.exec_file_dialog.set_filters(exec_filters)
        self.exec_file_dialog.set_default_filter(exec_filter)

        # Translate this string as you would translate "file"
        file_name = _("file.txt")
        # As in software
        exe_name = _("program")

        if platform == "win32":
            exe_name += ".exe"
            # Translate this string as you would translate "path to {}"
            exe_path = _("C:\\path\\to\\{}").format(exe_name)
            # Translate this string as you would translate "path to {}"
            file_path = _("C:\\path\\to\\{}").format(file_name)
            command = "start"
        else:
            # Translate this string as you would translate "path to {}"
            exe_path = _("/path/to/{}").format(exe_name)
            # Translate this string as you would translate "path to {}"
            file_path = _("/path/to/{}").format(file_name)
            command = "open" if platform == "darwin" else "xdg-open"

        # pylint: disable=line-too-long
        exec_info_text = _(
            'To launch the executable "{}", use the command:\n\n<tt>"{}"</tt>\n\nTo open the file "{}" with the default application, use:\n\n<tt>{} "{}"</tt>\n\nIf the path contains spaces, make sure to wrap it in double quotes!'
        ).format(exe_name, exe_path, file_name, command, file_path)

        self.exec_info_label.set_label(exec_info_text)

        self.exec_info_popover.update_property(
            (Gtk.AccessibleProperty.LABEL,),
            (
                exec_info_text.replace("<tt>", "").replace("</tt>", ""),
            ),  # Remove formatting, else the screen reader reads it
        )

        def set_exec_info_a11y_label(*_args: Any) -> None:
            self.set_focus(self.exec_info_popover)

        self.exec_info_popover.connect("show", set_exec_info_a11y_label)

        self.cover_button_delete.connect("clicked", self.delete_pixbuf)
        self.cover_button_edit.connect("clicked", self.choose_cover)
        self.cover_button_search.connect("clicked", self.search_cover)
        self.file_chooser_button.connect("clicked", self.choose_executable)
        self.apply_button.connect("clicked", self.apply_preferences)

        self.name.connect("entry-activated", self.focus_executable)
        self.developer.connect("entry-activated", self.focus_executable)
        self.executable.connect("entry-activated", self.apply_preferences)

        self.set_focus(self.name)

    def delete_pixbuf(self, *_args: Any) -> None:
        self.game_cover.new_cover()

        self.cover_button_delete_revealer.set_reveal_child(False)
        self.cover_changed = True

    def apply_preferences(self, *_args: Any) -> None:
        final_name = self.name.get_text()
        final_developer = self.developer.get_text()
        final_executable = self.executable.get_text()
        remote_app = self.remote_app.get_text().strip()
        steam_id = self.remote_steam_id.get_text().strip()
        if steam_id and not steam_id.isdigit():
            create_dialog(self, _("Couldn't Apply Preferences"), _("The Steam game ID must be a number."))
            return

        if not self.game:
            if final_name == "":
                create_dialog(
                    self, _("Couldn't Add Game"), _("Game title cannot be empty.")
                )
                return

            if not final_executable and not remote_app:
                create_dialog(
                    self, _("Couldn't Add Game"), _("Executable cannot be empty.")
                )
                return

            # Increment the number after the game id (eg. imported_1, imported_2)
            source_id = "imported"
            numbers = [0]
            game_id: str
            for game_id in shared.store.source_games.get(source_id, set()):
                prefix = "imported_"
                if not game_id.startswith(prefix):
                    continue
                numbers.append(int(game_id.replace(prefix, "", 1)))

            game_number = max(numbers) + 1

            self.game = Game(
                {
                    "game_id": f"imported_{game_number}",
                    "hidden": False,
                    "source": source_id,
                    "added": int(time()),
                }
            )

            if shared.win.sidebar.get_selected_row().get_child() not in (
                shared.win.all_games_row_box,
                shared.win.added_row_box,
            ):
                shared.win.sidebar.select_row(shared.win.added_row_box.get_parent())

        else:
            if final_name == "":
                create_dialog(
                    self,
                    _("Couldn't Apply Preferences"),
                    _("Game title cannot be empty."),
                )
                return

            if not final_executable and not remote_app:
                create_dialog(
                    self,
                    _("Couldn't Apply Preferences"),
                    _("Executable cannot be empty."),
                )
                return

        self.game.name = final_name
        self.game.developer = final_developer or None
        self.game.executable = final_executable
        self.game.remote_app = remote_app
        self.game.remote_selection = f"steam:{steam_id}" if steam_id else ""
        self.game.remote_status = ""
        self.game.remote_relative_mouse = self.remote_relative_mouse.get_active()
        self.game.remote_resolution = RESOLUTIONS[self.remote_resolution.get_selected()]
        self.game.remote_codec = CODECS[self.remote_codec.get_selected()]
        self.game.remote_fps = 0 if self.remote_fps_auto.get_active() else round(self.remote_fps.get_value())
        self.game.remote_bitrate = round(self.remote_bitrate.get_value())
        self.game.remote_display_mode = DISPLAY_MODES[self.remote_display_mode.get_selected()]
        self.game.remote_audio = AUDIO_CONFIGS[self.remote_audio.get_selected()]
        self.game.remote_vsync = self.remote_vsync.get_active()
        self.game.remote_frame_pacing = self.remote_frame_pacing.get_active()

        if self.game.game_id in shared.win.game_covers.keys():
            shared.win.game_covers[self.game.game_id].animation = None

        shared.win.game_covers[self.game.game_id] = self.game_cover

        if self.cover_changed:
            # Elegida a mano: el catálogo del Home Lab ya no la reemplaza.
            self.game.remote_cover_digest = "manual"
            save_cover(
                self.game.game_id,
                self.game_cover.path,
            )

        shared.store.add_game(self.game, {}, run_pipeline=False)
        self.game.save()
        self.game.update()

        # TODO: this is fucked up (less than before)
        # Get a cover from SGDB if none is present
        if not self.game_cover.get_texture():
            self.game.set_loading(1)
            sgdb_manager = shared.store.managers[SgdbManager]
            sgdb_manager.reset_cancellable()
            sgdb_manager.process_game(self.game, {}, self.update_cover_callback)

        self.game_cover.pictures.remove(self.cover)

        self.close()
        shared.win.show_details_page(self.game)

    def update_cover_callback(self, manager: SgdbManager) -> None:
        # Set the game as not loading
        self.game.set_loading(-1)
        self.game.update()

        # Handle errors that occured
        for error in manager.collect_errors():
            # On auth error, inform the user
            if isinstance(error, FriendlyError):
                create_dialog(
                    shared.win,
                    error.title,
                    error.subtitle,
                    "open_preferences",
                    _("Preferences"),
                ).connect("response", self.update_cover_error_response)

    def update_cover_error_response(self, _widget: Any, response: str) -> None:
        if response == "open_preferences":
            shared.win.get_application().on_preferences_action(page_name="sgdb")

    def focus_executable(self, *_args: Any) -> None:
        self.set_focus(self.executable)

    def toggle_loading(self) -> None:
        self.apply_button.set_sensitive(not self.apply_button.get_sensitive())
        self.spinner.set_visible(not self.spinner.get_visible())
        self.cover_overlay.set_opacity(not self.cover_overlay.get_opacity())

    def set_cover(self, _source: Any, result: Gio.Task, *_args: Any) -> None:
        try:
            path = self.image_file_dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        self.use_cover_file(path)

    def search_cover(self, *_args: Any) -> None:
        kind, _sep, steam_id = self.remote_selection_value().partition(":")
        CoverPicker(self.name.get_text().strip(), steam_id if kind == "steam" else "",
                    self.use_cover_file).present(self)

    def remote_selection_value(self) -> str:
        steam_id = self.remote_steam_id.get_text().strip()
        return f"steam:{steam_id}" if steam_id.isdigit() else ""

    def use_cover_file(self, path: str) -> None:
        """Show the image at path as the new cover (saved on Apply)."""

        def thread_func() -> None:
            new_path = None

            try:
                with Image.open(path) as image:
                    if getattr(image, "is_animated", False):
                        new_path = convert_cover(path)
            except UnidentifiedImageError:
                pass

            if not new_path:
                new_path = convert_cover(
                    pixbuf=shared.store.managers[CoverManager].composite_cover(
                        Path(path)
                    )
                )

            if new_path:
                self.game_cover.new_cover(new_path)
                self.cover_button_delete_revealer.set_reveal_child(True)
                self.cover_changed = True

            self.toggle_loading()

        self.toggle_loading()
        GLib.Thread.new(None, thread_func)

    def set_executable(self, _source: Any, result: Gio.Task, *_args: Any) -> None:
        try:
            path = self.exec_file_dialog.open_finish(result).get_path()
        except GLib.Error:
            return

        self.executable.set_text(shlex.quote(path))

    def choose_executable(self, *_args: Any) -> None:
        self.exec_file_dialog.open(self.get_root(), None, self.set_executable)

    def choose_cover(self, *_args: Any) -> None:
        self.image_file_dialog.open(self.get_root(), None, self.set_cover)

    def set_is_open(self, is_open: bool) -> None:
        self.__class__.is_open = is_open
