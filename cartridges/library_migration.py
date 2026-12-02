"""Bring the Cartridges library along on the first run.

Cartuchos keeps its library in its own data folder. When that folder does not
exist yet, copy the games and covers of the original Cartridges (Flatpak or
native) so nothing has to be imported again. The original is never touched.
"""

import logging
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory

from cartridges import shared


def candidates() -> list[Path]:
    return [
        Path.home() / ".var" / "app" / "page.kramo.Cartridges" / "data" / "cartridges",
        shared.host_data_dir / "cartridges",
    ]


def migrate_library() -> None:
    if shared.PROFILE != "cartuchos" or shared.games_dir.exists():
        return
    target_dir = shared.games_dir.parent
    for source in candidates():
        if source.resolve() == target_dir.resolve() or not (source / "games").is_dir():
            continue
        try:
            shared.data_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=shared.data_dir) as temp:
                staged = Path(temp) / "library"
                copytree(source, staged)
                staged.rename(target_dir)
        except OSError as error:
            logging.warning("Could not copy the Cartridges library from %s: %s", source, error)
            continue
        logging.info("Copied the Cartridges library from %s", source)
        return
