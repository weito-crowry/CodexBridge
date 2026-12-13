from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import QLabel

from .usage_presentation import UsagePresentation


class UsagePresentationViewBinding:
    """Projects the existing usage presentation onto the compact and detail labels."""

    def __init__(
        self,
        status_label: QLabel,
        detail_label: QLabel,
        theme: Callable[[], Any | None],
    ) -> None:
        self._status_label = status_label
        self._detail_label = detail_label
        self._theme = theme

    def render(self, presentation: UsagePresentation) -> None:
        status_label = self._status_label
        status_label.setText(presentation.status_text)
        status_label.setToolTip(presentation.tooltip)
        self._detail_label.setText(presentation.detail)
        font = status_label.font()
        font.setBold(presentation.level != "normal")
        font.setWeight(
            {
                "normal": QFont.Weight.Normal,
                "warning": QFont.Weight.DemiBold,
                "error": QFont.Weight.Bold,
            }[presentation.level]
        )
        status_label.setFont(font)
        palette = status_label.palette()
        theme = self._theme()
        if theme is None:
            role = {
                "normal": QPalette.ColorRole.Text,
                "warning": QPalette.ColorRole.Link,
                "error": QPalette.ColorRole.BrightText,
            }[presentation.level]
            status_color = palette.color(role)
        else:
            status_color = {
                "normal": theme.tokens.text,
                "warning": theme.tokens.warning,
                "error": theme.tokens.error,
            }[presentation.level]
        palette.setColor(QPalette.ColorRole.WindowText, status_color)
        status_label.setPalette(palette)
