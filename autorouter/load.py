"""Opening a board for the router, the bench and the command line.

``io.kicad_pcb.load_board`` is the raw reader: its obstacle for outline-font
and knocked-out copper text, and for text whose string it cannot work out
(another footprint's field, a pad's netclass, a value that holds a
variable), is an estimate, which KiCad's drawing on this computer can
exceed. ``load_checked`` adds the check against kicad-cli's own drawing of
that text (``text_check``) and marks the board
(``Board.text_checked``). The command line and the bench take boards from
here, and the router (M2) will refuse a board that is not marked
(``require_checked``).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from typing import Iterator, Optional

from . import kicad_cli
from .io.kicad_pcb import MIN_VERSION, board_version, read_board_file
from .model import Board
from .text_check import check_board_text


def load_checked(path: str, max_error: Optional[int] = None, shown_path: Optional[str] = None) -> Board:
    """Read a board (format >= MIN_VERSION) and check its copper text against
    kicad-cli's drawing of it. ``shown_path``: where the board is (or will
    be) for KiCad, if ``path`` is a copy of it; text showing the file's name
    or path is read and drawn for it. Raises KicadCliError where that needs
    kicad-cli and it is missing or fails."""
    board, root, text = read_board_file(path, max_error, shown_path)
    check_board_text(board, path, text, root)
    return board


def require_checked(board: Board) -> None:
    """Raise unless the board came through load_checked (or text_check)."""
    if not board.text_checked:
        raise ValueError(f"{board.path}: copper text not checked against KiCad's drawing of it; "
                         "load the board with autorouter.load.load_checked")


@contextlib.contextmanager
def open_board(path: str) -> Iterator[tuple[Board, str]]:
    """Yield (checked board, path to read the project and rules from).

    A board whose header says it is older than KiCad 10's format is upgraded
    on a copy in a temporary folder (with its project and rules files), which
    is removed afterwards. Anything else is read as it is.
    """
    version = board_version(path)
    if version is None or version >= MIN_VERSION:
        yield load_checked(path), path
        return
    with tempfile.TemporaryDirectory(prefix="autorouter-") as tmp:
        stem = os.path.splitext(os.path.basename(path))[0]
        copy = os.path.join(tmp, stem + ".kicad_pcb")
        shutil.copyfile(path, copy)
        for ext in (".kicad_pro", ".kicad_dru"):
            src = os.path.splitext(path)[0] + ext
            if os.path.exists(src):
                shutil.copyfile(src, os.path.join(tmp, stem + ext))
        kicad_cli.upgrade(copy)
        print(f"note: board format {version} upgraded to {board_version(copy)} on a temporary copy")
        yield load_checked(copy, shown_path=path), copy
