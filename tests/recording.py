"""Test helper: an adapter that records everything written and answers from a dict."""

from __future__ import annotations

from pymeasure.adapters import Adapter


class RecordingAdapter(Adapter):
    def __init__(self, replies: dict[str, str] | None = None, **kwargs):
        super().__init__(**kwargs)
        self.replies = replies or {}
        self.written: list[str | bytes] = []
        self._pending = ""

    def _write(self, command, **kwargs):
        self.written.append(command)
        self._pending = self.replies.get(command, "")

    def _write_bytes(self, content, **kwargs):
        self.written.append(content)

    def _read(self, **kwargs):
        out, self._pending = self._pending, ""
        return out
