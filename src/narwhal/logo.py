"""The Narwhal logo as terminal art, for the views that head themselves with it.

Each row is its characters, and for each character whether it belongs to the tusk (t) or the
body (b). `SMALL` is 8 rows of quadrant blocks for a view short of room, such as `narwhal dev
watch`. `LARGE` is 12 rows of braille, eight dots to a character, drawn from
docs/assets/narwhal.png: it shows the tusk's stripes, the eye, the mouth, the tail and the
flipper.
"""

from __future__ import annotations

import itertools

from rich.text import Text

SMALL = (
    (" ▗▖", " tt"),
    ("  ▝▐▖▖      ▄▖", "  tttt      bb"),
    ("     ▀▐▌▄▟▛▀▀▀▜█▄", "     ttttbbbbbbbb"),
    ("       ▘▜█▄▖ █  ▀█▄▖", "       ttttt b  bbbb"),
    ("   ▗▄    ▗▖      ▐██▙", "   bb    bb      bbbb"),
    (" ▝███▌   ▟▌    ▗▖▟█▀▀▘", " bbbbb   bb    bbbbbbb"),
    ("    ▜▙▄▝▀▀   ▄▟██▛▘", "    bbbbbb   bbbbbb"),
    ("      ▀▀██████▛▀▘", "      bbbbbbbbbbb"),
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
    """The logo `rows` hold, the tusk in cyan and the body in white."""
    drawn = Text(no_wrap=True)
    for row, (characters, parts) in enumerate(rows):
        if row:
            drawn.append("\n")
        # One span per run of tusk or body, so each colour is set once.
        for part, run in itertools.groupby(zip(characters, parts, strict=True), lambda c: c[1]):
            drawn.append("".join(character for character, _ in run), STYLES.get(part, ""))
    return drawn


def width(rows: tuple[tuple[str, str], ...]) -> int:
    return max(len(characters) for characters, _ in rows)
