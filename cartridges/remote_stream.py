"""Wolf transport for remote games. All child processes take argv arrays."""
import hashlib
import os
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import monotonic
from urllib.parse import urlunsplit
from urllib.request import urlopen

from cartridges import shared

STAGE_MESSAGES = {
    "Preparing session": "prepare",
    "Starting RTSP handshake": "connect",
    "Waiting for game window before showing stream": "wait-game",
    "Steam is processing the game shaders": "shaders",
    "Launcher sign-in required": "sign-in",
}
SELECTION = re.compile(r"steam:[0-9]+")
CATALOG_GAME_ID = re.compile(r"[a-zA-Z0-9._:-]{1,128}")


@dataclass(frozen=True)
class StreamSettings:
    host: str
    client: str
    wake_command: str
    ssh_host: str
    readiness_check: str
    resolution: str
    fps: int
    bitrate: int
    codec: str
    app: str
    title: str
    app_id: str
    selection: str
    relative_mouse: bool
    display_mode: str = "borderless"
    audio: str = "default"
    vsync: bool = True
    frame_pacing: bool = True
    fps_from_display: bool = False
    catalog_id: str = ""
    catalog_game_id: str = ""
    port: int = 47989

    @classmethod
    def from_game(cls, game):
        string = shared.schema.get_string
        video = game_video(game)
        return cls(
            host=string("remote-host").strip(), client=string("remote-client").strip(),
            wake_command=string("remote-wake-command").strip(),
            ssh_host=string("remote-ssh-host").strip(),
            readiness_check=string("remote-readiness-check").strip(),
            resolution=video["resolution"], fps=video["fps"], bitrate=video["bitrate"],
            codec=video["codec"], display_mode=video["display_mode"], audio=video["audio"],
            vsync=video["vsync"], frame_pacing=video["frame_pacing"],
            fps_from_display=video["fps_auto"],
            app=game.remote_app, title=game.name,
            app_id="io.github.alexisrocca.CartuchosHomeLab.Game",
            selection=game.remote_selection, relative_mouse=game.remote_relative_mouse,
            catalog_id=getattr(game, "remote_catalog_id", ""),
            catalog_game_id=getattr(game, "remote_catalog_game_id", ""),
            port=shared.schema.get_int("remote-port"),
        )


RESOLUTIONS = ("720", "1080", "1440", "4K")
CODECS = ("auto", "H.264", "HEVC", "AV1")
DISPLAY_MODES = ("borderless", "fullscreen", "windowed")
AUDIO_CONFIGS = ("default", "stereo", "5.1-surround", "7.1-surround")
FPS_RANGE = (30, 240)
BITRATE_RANGE = (1000, 150000)


def screen_fps() -> int:
    """Refresh rate of the screen Cartuchos is on. Only a fallback: with
    "match the display" Hestia sets the real FPS from the screen its window
    opens on (HESTIA_FPS_FROM_DISPLAY), which is not always Cartuchos' one."""
    from gi.repository import Gdk  # pylint: disable=import-outside-toplevel
    display = Gdk.Display.get_default()
    monitor = None
    win = getattr(shared, "win", None)
    surface = win.get_surface() if win is not None else None
    if display is not None and surface is not None:
        monitor = display.get_monitor_at_surface(surface)
    if monitor is None and display is not None and display.get_monitors().get_n_items():
        monitor = display.get_monitors().get_item(0)
    rate = round(monitor.get_refresh_rate() / 1000) if monitor is not None else 0
    return min(FPS_RANGE[1], max(FPS_RANGE[0], rate)) if rate else 60


def game_video(game):
    """Resolución, códec, FPS y bitrate del juego; lo que no tenga propio sale
    del valor por omisión del esquema. FPS en 0 (o sin poner) es "igual a la
    pantalla": se resuelve en el momento, con la pantalla donde está Cartuchos."""
    schema = shared.schema
    resolution = getattr(game, "remote_resolution", "")
    codec = getattr(game, "remote_codec", "")
    fps = getattr(game, "remote_fps", 0)
    bitrate = getattr(game, "remote_bitrate", 0)
    display_mode = getattr(game, "remote_display_mode", "")
    audio = getattr(game, "remote_audio", "")
    return {
        "display_mode": display_mode if display_mode in DISPLAY_MODES else DISPLAY_MODES[0],
        "audio": audio if audio in AUDIO_CONFIGS else AUDIO_CONFIGS[0],
        "resolution": resolution if resolution in RESOLUTIONS else schema.get_string("remote-resolution"),
        "codec": codec if codec in CODECS else schema.get_string("remote-codec"),
        "fps": fps if type(fps) is int and FPS_RANGE[0] <= fps <= FPS_RANGE[1] else screen_fps(),
        "fps_auto": not (type(fps) is int and FPS_RANGE[0] <= fps <= FPS_RANGE[1]),
        "vsync": bool(getattr(game, "remote_vsync", True)),
        # Frame pacing necesita V-Sync (Moonlight lo ignora sin ella).
        "frame_pacing": bool(getattr(game, "remote_vsync", True)) and bool(getattr(game, "remote_frame_pacing", True)),
        "bitrate": bitrate if type(bitrate) is int and BITRATE_RANGE[0] <= bitrate <= BITRATE_RANGE[1]
        else schema.get_int("remote-bitrate"),
    }


def stream_authority(host, port):
    authority = f"[{host}]" if ":" in host else host
    return authority if port == 47989 else f"{authority}:{port}"


def catalog_key(destination, game_id):
    return hashlib.sha256(f"{destination}\0{game_id}".encode()).hexdigest()


def host_command(argv, environment=None):
    environment = environment or {}
    if Path("/.flatpak-info").is_file():
        return [
            "flatpak-spawn", "--host", "--watch-bus",
            *(f"--env={key}={value}" for key, value in environment.items()), *argv,
        ], None
    return argv, dict(os.environ, **environment)


class RemoteStream:
    def __init__(self, settings):
        self.settings = settings
        self.cancelled = Event()

    def cancel(self):
        self.cancelled.set()

    def ready(self):
        host = self.settings.host
        authority = f"[{host}]" if ":" in host else host
        url = urlunsplit(("http", f"{authority}:{self.settings.port}", "/serverinfo", "", ""))
        try:
            with urlopen(url, timeout=2) as response:
                return b"<currentgame>" in response.read(131072)
        except OSError:
            return False

    def execute(self, argv, *, input_text=None, timeout=10):
        command, environment = host_command(argv)
        try:
            return subprocess.run(command, env=environment, input=input_text,
                                  capture_output=True, text=True, timeout=timeout, check=True)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(error.stderr.strip() or f"Command failed: {argv[0]}") from error

    def wait_for_host(self, emit):
        if self.ready() or self.cancelled.is_set():
            return
        # Encender es cosa de un solo comando (home-lab-wake, con el enchufe
        # Tuya); Cartuchos solo espera a Wolf.
        config = self.settings
        if config.wake_command:
            try:
                command = shlex.split(config.wake_command)
            except ValueError as error:
                raise RuntimeError(_("The wake command has invalid quoting.")) from error
            if not command:
                raise RuntimeError(_("The wake command is empty."))
            command[0] = os.path.expanduser(command[0])
            emit("power-on")
            self.execute(command, timeout=30)
        else:
            raise RuntimeError(_("The Home Lab is offline. Check the server or configure wake-up."))
        emit("boot")
        deadline = monotonic() + 180
        while not self.cancelled.wait(1):
            if self.ready():
                return
            if monotonic() >= deadline:
                raise RuntimeError(_("The Home Lab did not become available in time."))

    def run(self, emit):
        config = self.settings
        if not config.host or not config.client:
            raise RuntimeError(_("Configure the Wolf host and client in Preferences → Home Lab."))
        if not re.fullmatch(r"[\w.:-]+", config.host):
            raise RuntimeError(_("Enter a hostname or IP address without a URL or port."))
        if config.selection and not SELECTION.fullmatch(config.selection):
            raise RuntimeError(_("The Steam game must be a number."))
        if config.catalog_game_id and (
            not CATALOG_GAME_ID.fullmatch(config.catalog_game_id)
            or config.catalog_id != catalog_key(config.ssh_host, config.catalog_game_id)
        ):
            raise RuntimeError(_("Import the game again from the configured Home Lab."))
        self.wait_for_host(emit)
        if not self.cancelled.is_set():
            self.stream(emit, config)

    def stream(self, emit, config):
        runtime = shared.data_dir / "hestia-sessions"
        runtime.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=runtime) as temp:
            marker = Path(temp) / "first-frame"
            environment = {
                "HESTIA_DIRECT_STREAM": "1", "HESTIA_FORCE_NORMAL": "1",
                "HESTIA_APP_ID": config.app_id, "HESTIA_WINDOW_TITLE": config.title,
                "HESTIA_LOADING_MARKER": str(marker),
            }
            if config.ssh_host:
                environment["HESTIA_SSH_HOST"] = config.ssh_host
            # "Igual a la pantalla": lo decide Hestia, que sabe en qué pantalla
            # abre la ventana (no siempre la de Cartuchos); --fps queda de respaldo.
            if config.fps_from_display:
                environment["HESTIA_FPS_FROM_DISPLAY"] = "1"
            # Juegos de Steam: el chequeo espera a que el juego arranque dentro
            # de la sesión de Wolf antes de mostrar el video.
            kind, _sep, steam_id = config.selection.partition(":")
            if kind == "steam" and steam_id.isdigit() and config.readiness_check:
                environment["HESTIA_GAME_READY_CHECK"] = os.path.expanduser(config.readiness_check)
                environment["HESTIA_GAME_TARGET"] = steam_id
            args = [
                os.path.expanduser(config.client), f"--{config.resolution}",
                "--fps", str(config.fps), "--bitrate", str(config.bitrate),
                "--video-codec", config.codec, "--no-hdr", "--display-mode", config.display_mode,
                "--quit-after", "--no-absolute-mouse" if config.relative_mouse else "--absolute-mouse",
            ]
            args.append("--vsync" if config.vsync else "--no-vsync")
            args.append("--frame-pacing" if config.frame_pacing else "--no-frame-pacing")
            if config.audio != "default":
                args.extend(["--audio-config", config.audio])
            args.extend(["stream", stream_authority(config.host, config.port), config.app])
            command, env = host_command(args, environment)
            emit("prepare")
            self.monitor(command, env, marker, emit)

    def monitor(self, command, environment, marker, emit):
        log_path = marker.with_name("hestia.log")
        with log_path.open("w") as writer, log_path.open(errors="replace") as reader:
            with subprocess.Popen(command, env=environment, stdout=writer, stderr=writer) as child:
                deadline = monotonic() + 180
                last_stage = None
                last_line = ""
                try:
                    while not self.cancelled.wait(0.1):
                        for line in reader:
                            last_line = line.strip() or last_line
                            for message, stage in STAGE_MESSAGES.items():
                                if message in line and stage != last_stage:
                                    emit(stage)
                                    last_stage = stage
                        if marker.is_file():
                            emit("video")
                            child.wait()
                            return
                        if child.poll() is not None or monotonic() >= deadline:
                            raise RuntimeError(last_line or _("The stream did not deliver a video frame."))
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
