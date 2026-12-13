import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

BOARDS = os.path.join(ROOT, "bench", "boards")
TARGETS = ["ecc83_pp", "pic_programmer", "multichannel_mixer_unrouted", "stickhub", "video", "coldfire",
           "feather"]


def board_path(name: str) -> str:
    return os.path.join(BOARDS, name, name + ".kicad_pcb")
