from __future__ import annotations

import signal
import sys
from collections.abc import Callable
from typing import Any

from ..config import ConsoleConfig


class ConsoleApplication:
    """Compose the existing V1 window and its single API client for GUI startup."""

    def __init__(
        self,
        config: ConsoleConfig,
        *,
        application_factory: Callable[[list[str]], Any],
        main_window_factory: Callable[..., Any],
        api_client_factory: Callable[[str, Any], Any],
        icon_factory: Callable[[], Any],
    ) -> None:
        self.application = application_factory([sys.argv[0]])
        self.application.setStyle("Fusion")
        self.application.setWindowIcon(icon_factory())
        self.api_client = api_client_factory(config.base_url, self.application)
        self.main_window = main_window_factory(
            config,
            api_client=self.api_client,
            enable_external_thread_monitor=False,
        )
        self.runtime_controller = getattr(self.main_window, "_runtime_controller", None)
        self.main_window.show()

    def run(self) -> int:
        previous_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, lambda *_args: self.main_window.request_sigint())
        try:
            return int(self.application.exec())
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
