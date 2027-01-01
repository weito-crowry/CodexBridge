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
    hover_surface = _hex(
        _blend(tokens.link, tokens.surface, 0.12 if theme.scheme == "light" else 0.22)
    )
    selected_surface = _hex(
        _blend(tokens.link, tokens.surface, 0.20 if theme.scheme == "light" else 0.34)
    )
    return f"""
        QWidget#consoleV2Shell {{ background-color: {window}; color: {text}; }}
        QWidget#consoleV2Shell QWidget#v2Header {{
            background-color: {surface}; border-bottom: 1px solid {border};
            min-height: 40px;
        }}
        QWidget#consoleV2Shell QLabel#v2Brand {{
            color: {text}; font-size: 22px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QLabel#v2Brand[compactHeader="true"] {{
            font-size: 18px;
        }}
        QWidget#consoleV2Shell QLabel#v2BrandIcon {{
            color: {link}; font-size: 22px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QPushButton, QWidget#consoleV2Shell QToolButton {{
            border-radius: 7px; padding: 5px 10px; min-height: 30px;
        }}
        QWidget#consoleV2Shell QPushButton[compactHeader="true"],
        QWidget#consoleV2Shell QToolButton[compactHeader="true"] {{
            padding: 2px 7px; min-height: 20px;
        }}
        QWidget#consoleV2Shell QLabel#v2UsageStatus[compactHeader="true"] {{
            padding: 0 6px;
        }}
        QWidget#consoleV2Shell QPushButton:focus, QWidget#consoleV2Shell QToolButton:focus,
        QWidget#consoleV2Shell QLineEdit:focus, QWidget#consoleV2Shell QComboBox:focus {{
            border-color: {link};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle,
        QWidget#consoleV2Shell QToolButton#v2SettingsButton {{
            min-width: 30px; padding: 3px 7px; color: {muted};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle {{
            background-color: {alternate}; color: {text}; border: 1px solid {border};
            font-size: 17px; font-weight: 600;
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle:hover {{
            background-color: {_hex(tokens.button_hover)}; color: {text};
            border-color: {link};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle:pressed,
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle:checked {{
            background-color: {selection}; color: {selection_text}; border-color: {selection};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle:checked:hover {{
            background-color: {link}; color: {selection_text}; border-color: {link};
        }}
        QWidget#consoleV2Shell QToolButton#v2NavigationToggle:disabled {{
            background-color: {alternate}; color: {disabled}; border-color: {border};
        }}
        QWidget#consoleV2Shell QPushButton#workflowDefinitionDetailsToggle,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionEditControlsToggle,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionNodeDetailsToggle,
        QWidget#consoleV2Shell QPushButton#workflowExecutionDetailsToggle,
        QWidget#consoleV2Shell QPushButton#v2WorkflowRunDetailsToggle {{
            background-color: {alternate}; color: {text}; border: 1px solid {border};
            padding: 3px 9px; min-height: 24px;
        }}
        QWidget#consoleV2Shell QPushButton#workflowDefinitionDetailsToggle:hover,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionEditControlsToggle:hover,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionNodeDetailsToggle:hover,
        QWidget#consoleV2Shell QPushButton#workflowExecutionDetailsToggle:hover,
        QWidget#consoleV2Shell QPushButton#v2WorkflowRunDetailsToggle:hover {{
            background-color: {_hex(tokens.button_hover)}; border-color: {link};
        }}
        QWidget#consoleV2Shell QPushButton#workflowDefinitionDetailsToggle:checked,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionEditControlsToggle:checked,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionNodeDetailsToggle:checked,
        QWidget#consoleV2Shell QPushButton#workflowExecutionDetailsToggle:checked,
        QWidget#consoleV2Shell QPushButton#v2WorkflowRunDetailsToggle:checked {{
            background-color: {selected_surface}; border-color: {link};
        }}
        QWidget#consoleV2Shell QPushButton#workflowDefinitionDetailsToggle:disabled,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionEditControlsToggle:disabled,
        QWidget#consoleV2Shell QPushButton#workflowDefinitionNodeDetailsToggle:disabled,
        QWidget#consoleV2Shell QPushButton#workflowExecutionDetailsToggle:disabled,
        QWidget#consoleV2Shell QPushButton#v2WorkflowRunDetailsToggle:disabled {{
            background-color: {alternate}; color: {disabled}; border-color: {border};
        }}
        QWidget#consoleV2Shell QLabel#workflowDefinitionSummary {{
            color: {text}; font-size: 18px; font-weight: 700; padding: 2px 4px;
        }}
        QWidget#consoleV2Shell QWidget#v2ModeGroup {{
            background-color: {alternate}; border: 1px solid {border};
            border-radius: 14px;
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode,
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode {{
            background-color: transparent; border: 0; border-radius: 11px;
            padding: 5px 18px; font-size: 14px; font-weight: 600;
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode:checked,
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode:checked {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode[compactHeader="true"],
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode[compactHeader="true"] {{
            padding: 2px 5px;
        }}
        QWidget#consoleV2Shell QPushButton#v2ThreadMode[narrowHeader="true"],
        QWidget#consoleV2Shell QPushButton#v2WorkflowMode[narrowHeader="true"] {{
            padding: 1px 3px; font-size: 11px;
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
        QWidget#consoleV2Shell QWidget#v2ThreadListPane {{
            background-color: {alternate};
        }}
        QWidget#consoleV2Shell QLabel#v2ThreadListTitle {{
            color: {text}; font-size: 16px; font-weight: 650;
        }}
        QWidget#consoleV2Shell QLineEdit#v2ThreadListFilter {{
            background-color: {surface}; border: 1px solid {border};
            border-radius: 11px; padding: 8px 12px; font-size: 14px;
        }}
        QWidget#consoleV2Shell QPushButton#nameUntitledThreadsButton,
        QWidget#consoleV2Shell QPushButton#v2ThreadListRefresh {{
            background-color: transparent; border: 0; color: {muted};
            font-size: 12px; padding: 4px 5px;
        }}
        QWidget#consoleV2Shell QPushButton#nameUntitledThreadsButton:hover,
        QWidget#consoleV2Shell QPushButton#v2ThreadListRefresh:hover {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList {{
            background-color: {alternate}; border: 0; padding: 0;
            show-decoration-selected: 0;
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item {{
            padding: 7px 9px;
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item:selected {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item:hover {{
            background-color: {hover_surface};
        }}
        QWidget#consoleV2Shell QTreeWidget#threadList::item:selected:hover {{
            background-color: {selected_surface}; color: {text};
        }}
        QWidget#consoleV2Shell QLabel#v2ThreadTitle {{
            color: {text}; font-size: 22px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QLabel#v2ThreadStatus {{
            background-color: {alternate}; border: 1px solid {border};
            border-radius: 11px; color: {muted}; padding: 4px 9px;
        }}
        QWidget#consoleV2Shell QLabel#v2HistoryStreamStatus {{
            color: {muted}; font-size: 11px;
        }}
        QWidget#consoleV2Shell QPushButton#v2ExecutionDetailsButton {{
            background-color: transparent; border: 0; color: {muted};
            font-size: 18px; padding: 0;
        }}
        QWidget#consoleV2Shell QWidget#v2HistoryPane {{
            background-color: {surface}; border: 0;
        }}
        QWidget#consoleV2Shell QScrollArea#v2HistoryScroll,
        QWidget#consoleV2Shell QWidget#v2HistoryViewport,
        QWidget#consoleV2Shell QWidget#v2HistoryContent {{
            background-color: {surface}; border: 0;
        }}
        QWidget#consoleV2Shell QPushButton#historyModeButton[presentationMode="v2"] {{
            background-color: transparent; border: 0; border-bottom: 2px solid transparent;
            border-radius: 0; color: {muted}; padding: 4px 8px; font-size: 12px;
        }}
        QWidget#consoleV2Shell QPushButton#historyModeButton[presentationMode="v2"]:checked {{
            color: {text}; border-bottom: 2px solid {link}; font-weight: 600;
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
        QWidget#consoleV2Shell QFrame#conversationUser[presentationMode="v2"],
        QWidget#consoleV2Shell QFrame#conversationAgent[presentationMode="v2"],
        QWidget#consoleV2Shell QFrame#conversationCommentary[presentationMode="v2"],
        QWidget#consoleV2Shell QFrame#conversationPlan[presentationMode="v2"] {{
            background-color: transparent; border: 0; border-radius: 0;
        }}
        QWidget#consoleV2Shell QFrame#conversationUserBubble {{
            background-color: {user_surface}; border: 0; border-radius: 13px;
        }}
        QWidget#consoleV2Shell QFrame#conversationUserMessageContainer {{
            background-color: transparent; border: 0;
        }}
        QWidget#consoleV2Shell QLabel#conversationRoleMarker {{
            color: {link}; font-size: 11px; font-weight: 700;
        }}
        QWidget#consoleV2Shell QLabel#conversationRoleMarker[messageRole="agent"] {{
            color: {muted};
        }}
        QWidget#consoleV2Shell QLabel#conversationMessageKind,
        QWidget#consoleV2Shell QLabel#conversationEventTitle {{
            color: {text}; font-weight: 600;
        }}
        QWidget#consoleV2Shell QLabel#conversationMessageKind {{
            color: {muted}; font-size: 12px;
        }}
        QWidget#consoleV2Shell QLabel#conversationTimestamp {{
            color: {muted}; font-size: 11px;
        }}
        QWidget#consoleV2Shell QPushButton#conversationCopyMessageButton {{
            background-color: transparent; border: 0; color: {muted};
            min-width: 24px; max-width: 28px; min-height: 24px; max-height: 28px;
            padding: 2px;
        }}
        QWidget#consoleV2Shell QLabel#conversationMetadata,
        QWidget#consoleV2Shell QLabel#conversationTurnMetadata,
        QWidget#consoleV2Shell QLabel#conversationTurnUsage,
        QWidget#consoleV2Shell QLabel#conversationEventMetadata {{ color: {muted}; }}
        QWidget#consoleV2Shell QPushButton#conversationDisclosure {{
            background-color: transparent; border: 0; color: {link};
        }}
        QWidget#consoleV2Shell QWidget#composerRoot[presentationMode="v2"] {{
            background-color: transparent; border: 0;
        }}
        QWidget#consoleV2Shell QWidget#composerSurface[presentationMode="v2"] {{
            background-color: {surface}; border: 1px solid {border}; border-radius: 14px;
        }}
        QWidget#consoleV2Shell QWidget#composerSurface[presentationMode="v2"] QPlainTextEdit {{
            background-color: transparent; border: 0; padding: 4px 3px;
            color: {text}; font-size: 14px;
        }}
        QWidget#consoleV2Shell QLabel#composerOptionSummary {{
            color: {muted}; font-size: 11px;
        }}
        QWidget#consoleV2Shell QToolButton#composerOptionsButton {{
            background-color: transparent; border: 0; color: {muted};
            font-size: 19px; padding: 0;
        }}
        QWidget#consoleV2Shell QToolButton#composerOptionsButton:checked,
        QWidget#consoleV2Shell QToolButton#composerOptionsButton:hover {{
            background-color: {alternate}; color: {text};
        }}
        QWidget#consoleV2Shell QWidget#composerControls QComboBox {{
            border-radius: 7px; padding: 4px 7px;
        }}
        QWidget#consoleV2Shell QPushButton#composerSend {{
            background-color: {selection}; color: {selection_text}; border-color: {selection};
            border-radius: 8px; font-weight: 600; min-width: 56px;
        }}
        QWidget#consoleV2Shell QPushButton#composerStop {{
            background-color: {alternate}; color: {muted}; border-color: {border};
            border-radius: 8px; min-width: 56px;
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
