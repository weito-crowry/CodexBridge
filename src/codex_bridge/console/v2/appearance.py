from __future__ import annotations

from PySide6.QtGui import QColor

from ..appearance import AppearanceTheme


def _hex(color: QColor) -> str:
    return color.name(QColor.NameFormat.HexRgb)


def _blend(foreground: QColor, background: QColor, weight: float) -> QColor:
    return QColor(
        round(foreground.red() * weight + background.red() * (1 - weight)),
        round(foreground.green() * weight + background.green() * (1 - weight)),
        round(foreground.blue() * weight + background.blue() * (1 - weight)),
    )


def stylesheet_for_v2_theme(theme: AppearanceTheme) -> str:
    tokens = theme.tokens
    window = _hex(tokens.window)
    surface = _hex(tokens.surface)
    alternate = _hex(tokens.alternate_surface)
    text = _hex(tokens.text)
    muted = _hex(tokens.muted_text)
    disabled = _hex(tokens.disabled_text)
    border = _hex(tokens.border)
    link = _hex(tokens.link)
    selection = _hex(tokens.selection)
    selection_text = _hex(tokens.selection_text)
    user_surface = _hex(_blend(tokens.link, tokens.surface, 0.10))
    selected_surface = _hex(
        _blend(tokens.link, tokens.surface, 0.12 if theme.scheme == "light" else 0.22)
    )
    return f"""
        QWidget#consoleV2Shell {{ background-color: {window}; color: {text}; }}
        QWidget#consoleV2Shell QWidget#v2Header {{
            background-color: {surface}; border-bottom: 1px solid {border};
        }}
        QWidget#consoleV2Shell QLabel#v2Brand {{
            color: {text}; font-size: 15px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QLabel#v2BrandIcon {{
            color: {link}; font-size: 18px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QPushButton, QWidget#consoleV2Shell QToolButton {{
            border-radius: 6px; padding: 4px 8px;
        }}
        QWidget#consoleV2Shell QPushButton:focus, QWidget#consoleV2Shell QToolButton:focus,
        QWidget#consoleV2Shell QLineEdit:focus, QWidget#consoleV2Shell QComboBox:focus {{
            border-color: {link};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle,
        QWidget#consoleV2Shell QToolButton#v2SettingsButton {{
            min-width: 26px; padding: 3px 6px;
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode,
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode {{
            background-color: transparent; border: 0; border-radius: 12px;
            padding: 4px 12px;
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode:checked,
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode:checked {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QPushButton#v2NewAction {{
            background-color: {selection}; color: {selection_text};
            border-color: {selection}; font-weight: 600;
        }}
        QWidget#consoleV2Shell QPushButton#v2NewAction:hover {{
            background-color: {link}; border-color: {link};
        }}
        QWidget#consoleV2Shell QPushButton#v2NewAction:disabled {{
            background-color: {alternate}; color: {disabled}; border-color: {border};
        }}
        QWidget#consoleV2Shell QToolButton#v2ConnectionStatus,
        QWidget#consoleV2Shell QLabel#v2UsageStatus {{
            background-color: {alternate}; border: 1px solid {border};
            border-radius: 10px; padding: 3px 8px;
        }}
        QWidget#consoleV2Shell QToolButton#v2ConnectionStatus[runtimeStatus="ready"] {{
            color: {"#137333" if theme.scheme == "light" else "#81c995"};
        }}
        QWidget#consoleV2Shell QToolButton#v2ConnectionStatus[runtimeStatus="starting"] {{
            color: {muted};
        }}
        QWidget#consoleV2Shell QToolButton#v2ConnectionStatus[runtimeStatus="degraded"] {{
            color: {_hex(tokens.warning)};
        }}
        QWidget#consoleV2Shell QToolButton#v2ConnectionStatus[runtimeStatus="error"] {{
            color: {_hex(tokens.error)};
        }}
        QWidget#consoleV2Shell QWidget#v2ThreadNavigation {{
            background-color: {alternate};
        }}
        QWidget#consoleV2Shell QWidget#v2ThreadNavigation QLineEdit {{
            background-color: {surface}; border: 1px solid {border};
            border-radius: 8px; padding: 5px 8px;
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList {{
            background-color: {alternate}; border: 0; padding: 3px;
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item {{
            padding: 4px 6px; border-radius: 5px;
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item:selected {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QLabel#v2ThreadTitle {{
            color: {text}; font-size: 16px; font-weight: 650;
        }}
        QWidget#consoleV2Shell QLabel#v2ThreadStatus {{
            background-color: {alternate}; border: 1px solid {border};
            border-radius: 10px; color: {muted}; padding: 2px 8px;
        }}
        QWidget#consoleV2Shell QWidget#v2HistoryPane {{
            background-color: {surface}; border: 0;
        }}
        QWidget#consoleV2Shell QFrame#conversationUser {{
            background-color: {user_surface}; border: 1px solid {border}; border-radius: 9px;
        }}
        QWidget#consoleV2Shell QFrame#conversationAgent {{
            background-color: {surface}; border: 1px solid {border}; border-radius: 9px;
        }}
        QWidget#consoleV2Shell QFrame#conversationCommentary,
        QWidget#consoleV2Shell QFrame#conversationPlan {{
            background-color: {alternate}; border: 1px solid {border}; border-radius: 8px;
        }}
        QWidget#consoleV2Shell QFrame#conversationEvent {{
            background-color: {alternate}; border: 1px solid {border}; border-radius: 7px;
        }}
        QWidget#consoleV2Shell QLabel#conversationMessageKind,
        QWidget#consoleV2Shell QLabel#conversationEventTitle {{
            color: {text}; font-weight: 600;
        }}
        QWidget#consoleV2Shell QLabel#conversationMetadata,
        QWidget#consoleV2Shell QLabel#conversationEventMetadata {{ color: {muted}; }}
        QWidget#consoleV2Shell QPushButton#conversationDisclosure {{
            background-color: transparent; border: 0; color: {link};
        }}
        QWidget#consoleV2Shell QWidget#composerRoot[presentationMode="v2"] {{
            background-color: {alternate}; border: 1px solid {border}; border-radius: 10px;
        }}
        QWidget#consoleV2Shell QWidget#composerRoot[presentationMode="v2"] QComboBox {{
            border-radius: 6px; padding: 3px 6px;
        }}
        QWidget#consoleV2Shell QPushButton#composerSend {{
            background-color: {selection}; color: {selection_text}; border-color: {selection};
            border-radius: 7px; font-weight: 600;
        }}
        QWidget#consoleV2Shell QPushButton#composerStop {{
            background-color: {alternate}; color: {muted}; border-color: {border};
            border-radius: 7px;
        }}
        QWidget#consoleV2Shell QPushButton#composerSend:disabled,
        QWidget#consoleV2Shell QPushButton#composerStop:disabled {{
            background-color: {alternate}; color: {disabled}; border-color: {border};
        }}
        QWidget#consoleV2Shell QWidget#v2WorkflowNavigation,
        QWidget#consoleV2Shell QWidget#v2WorkflowWorkspace {{
            background-color: {surface};
        }}
        QWidget#consoleV2Shell QTreeWidget#v2WorkflowRunList::item:selected {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QWidget#v2WorkflowWorkspace QTabWidget::pane {{
            border: 1px solid {border}; border-radius: 7px; top: -1px;
        }}
        QWidget#consoleV2Shell QWidget#v2WorkflowWorkspace QTabBar::tab {{
            background-color: {alternate}; border: 1px solid {border};
            border-top-left-radius: 5px; border-top-right-radius: 5px; padding: 5px 10px;
        }}
        QWidget#consoleV2Shell QWidget#v2WorkflowWorkspace QTabBar::tab:selected {{
            background-color: {surface}; color: {text};
        }}
    """
