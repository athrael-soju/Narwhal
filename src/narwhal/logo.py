"""Narwhal logo as terminal art."""

from __future__ import annotations

import itertools

from rich.text import Text

SMALL = (
    ("⠑⢦⡄", "ttt"),
    ("  ⠙⢿⢠⡄    ⢀⣀⣀", "  tttt    bbb"),
    ("    ⠘⠷⣿⣦⡰⠿⠛⠋⠙⠛⢷⣤", "    ttttbbbbbbbb"),
    ("      ⠘⠻⣿⣶⡆ ⣶⠄ ⠙⣷⣀", "      ttttt bb bbb"),
    ("   ⢠⣄   ⠈⡉⠁     ⢹⣿⣿⣄", "   bb   ttt     bbbb"),
    (" ⠰⣶⣿⣿   ⢀⡿    ⢰⡄⣼⡟⠉⠙", " bbbb   bb    bbbbbb"),
    ("  ⠈⠉⢷⣄⠐⠒⠋⠁  ⢀⣴⣿⣷⠟", "  bbbbbbbb  bbbbb"),
    ("     ⠉⠻⠶⣶⣶⣶⣿⣿⠿⠛⠁", "     bbbbbbbbbbb"),
)
LARGE = (
    ("⠙⢦⣄", "ttt"),
    ("  ⠙⢿⢰⣄", "  tttt"),
    ("    ⠘⢿⡼⣶⡀⡀     ⢀⣀⣀⣀⣀", "    tttttt     bbbbb"),
    ("       ⢿⡇⣿⣆⣄ ⣴⣿⠿⠛⠛⠛⠻⢿⣷⣤⡀", "       ttttt bbbbbbbbbbb"),
    ("        ⠁⠻⣿⣿⣷⣌⢀⡀     ⠈⠻⣿⣆", "        tttttttt     bbbb"),
    ("          ⠈⠘⣿⣿⣿⣿  ⣿⡷   ⠘⣿⣧⣄⡀", "          tttttt  bb   bbbbb"),
    ("     ⢀⡀     ⠈⡙⠋⠁        ⢹⣿⣿⣿⣦⡀", "     bb     tttt        bbbbbb"),
    ("  ⢀⣀⣀⣿⣿⡆     ⢸⣆         ⢸⣿⣿⣿⣿⣷", "  bbbbbb     bb         bbbbbb"),
    ("  ⠹⣿⣿⣿⣿⠇     ⣼⡟      ⢠⣷⡀⣸⣿⠇", "  bbbbbb     bb      bbbbbb"),
    ("    ⠉⠙⣷⣀ ⠠⠤⠴⠟⠋     ⢀⣰⣿⣿⣷⣿⠏", "    bbbb bbbbb     bbbbbbb"),
    ("      ⠈⠻⣷⣤⣀⣀   ⢀⣀⣤⣴⣿⣿⣿⣿⠟⠁", "      bbbbbb   bbbbbbbbbb"),
    ("         ⠉⠛⠿⢿⣿⣿⣿⣿⣿⡿⠿⠟⠋⠁", "         bbbbbbbbbbbbbb"),
)
STYLES = {"t": "bright_cyan", "b": "bright_white"}


def art(rows: tuple[tuple[str, str], ...] = LARGE) -> Text:
    """Logo as styled text for the terminal."""
    drawn = Text(no_wrap=True)
    for row, (characters, parts) in enumerate(rows):
        if row:
            drawn.append("\n")
        for part, run in itertools.groupby(zip(characters, parts, strict=True), lambda c: c[1]):
            drawn.append("".join(character for character, _ in run), STYLES.get(part, ""))
    return drawn
