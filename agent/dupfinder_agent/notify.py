# SPDX-License-Identifier: Apache-2.0
"""Windows toast notifications (falls back to the console elsewhere)."""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

try:  # pragma: no cover - Windows only
    from winotify import Notification, audio
except Exception:  # noqa: BLE001
    Notification = None


def toast(title: str, message: str, url: str | None = None, button: str | None = None) -> None:
    print(f"[DupFinder] {title}: {message}" + (f"  ->  {url}" if url else ""))
    if Notification is None:
        return
    try:  # pragma: no cover
        n = Notification(app_id="DupFinder", title=title, msg=message, launch=url or "")
        n.set_audio(audio.Default, loop=False)
        if url and button:
            n.add_actions(label=button, launch=url)
        n.show()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not show notification: %s", exc)
