"""Concert Hall theme definition and theme cycling for Orchestune TUI."""

from __future__ import annotations

from typing import Any

CONCERT_HALL_THEME_NAME = "concert-hall"

AVAILABLE_THEMES: tuple[str, ...] = (
    CONCERT_HALL_THEME_NAME,
    "tokyo-night",
    "textual-dark",
    "textual-light",
)

CONCERT_HALL_COLORS: dict[str, str] = {
    "background": "#171412",
    "surface": "#1e1a17",
    "panel": "#25201c",
    "foreground": "#ebe4d8",
    "primary": "#d4af63",
    "secondary": "#73a9a6",
    "accent": "#d4af63",
    "warning": "#e09f5a",
    "error": "#d66d75",
    "success": "#8ca87a",
}


def build_concert_hall_theme() -> Any:
    """Build Textual's Theme object for the default Concert Hall palette."""
    from textual.theme import Theme

    return Theme(
        name=CONCERT_HALL_THEME_NAME,
        primary=CONCERT_HALL_COLORS["primary"],
        secondary=CONCERT_HALL_COLORS["secondary"],
        accent=CONCERT_HALL_COLORS["accent"],
        warning=CONCERT_HALL_COLORS["warning"],
        error=CONCERT_HALL_COLORS["error"],
        success=CONCERT_HALL_COLORS["success"],
        foreground=CONCERT_HALL_COLORS["foreground"],
        background=CONCERT_HALL_COLORS["background"],
        surface=CONCERT_HALL_COLORS["surface"],
        panel=CONCERT_HALL_COLORS["panel"],
        dark=True,
    )


def next_theme(current: str) -> str:
    """Return the next theme name in the rotation."""
    try:
        idx = AVAILABLE_THEMES.index(current)
    except ValueError:
        return AVAILABLE_THEMES[0]
    return AVAILABLE_THEMES[(idx + 1) % len(AVAILABLE_THEMES)]
