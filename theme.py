"""Red and black colors, defined once for the whole UI."""

BG = "#0d0d0d"            # window background
SURFACE = "#1a1a1a"       # cards, panels, inputs
SURFACE_HI = "#242424"    # hover on dark buttons
BORDER = "#2e2e2e"        # dividers, card borders
TEXT = "#f2f2f2"          # body text
TEXT_MUTED = "#a0a0a0"    # secondary text
ACCENT = "#d32f2f"        # primary red
ACCENT_HOVER = "#ff4444"  # hover / active red
DANGER = "#ff6b6b"        # errors (always shown with a "!" mark)
OK = "#5fbf7a"            # "up to date" tick, used sparingly
DISABLED_TEXT = "#5a5a5a"

FONT = "Segoe UI"


def primary_button(**extra):
    return dict(fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=TEXT,
                text_color_disabled=DISABLED_TEXT, corner_radius=6, **extra)


def dark_button(**extra):
    return dict(fg_color=SURFACE_HI, hover_color=BORDER, text_color=TEXT, border_width=1,
                border_color=BORDER, text_color_disabled=DISABLED_TEXT, corner_radius=6, **extra)
