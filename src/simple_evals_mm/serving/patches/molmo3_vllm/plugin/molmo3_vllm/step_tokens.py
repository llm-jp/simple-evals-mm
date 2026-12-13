# SPDX-License-Identifier: Apache-2.0
"""One forward's token ids and positions, copied to the host once.

The grounding code reads a few scalars per request per step (the last token id and position, the
first position, whether the span holds image tokens). Read one at a time off the device that is a
sync each, several per request on every decode step; this copies the step's rows in one go.
"""
from bisect import bisect_left
from typing import Callable

import torch


class StepTokens:
    def __init__(
        self,
        input_ids: torch.Tensor,
        positions: torch.Tensor | None,
        spans: list[tuple[int, int]],
        is_image: Callable[[torch.Tensor], torch.Tensor],
    ):
        # Only the scheduled rows: under a cudagraph the runner pads `input_ids` past them.
        n = max((end for _, end in spans), default=0)
        self._device_ids = input_ids[:n]
        if positions is None:
            self.ids, self.positions = self._device_ids.cpu(), None
        else:
            both = torch.stack([self._device_ids, positions[:n].to(input_ids.dtype)]).cpu()
            self.ids, self.positions = both[0], both[1]
        #: Rows holding image tokens, ascending
        self.image_rows: list[int] = torch.nonzero(
            is_image(self.ids), as_tuple=True)[0].tolist()
        self._device_image_rows: torch.Tensor | None = None

    def token(self, row: int) -> int:
        return int(self.ids[row])

    def position(self, row: int) -> int:
        return int(self.positions[row])

    def _image_range(self, start: int, end: int) -> tuple[int, int]:
        return bisect_left(self.image_rows, start), bisect_left(self.image_rows, end)

    def has_image(self, start: int, end: int) -> bool:
        lo, hi = self._image_range(start, end)
        return hi > lo

    def min_image_position(self, start: int, end: int) -> int | None:
        """Smallest position among the span's image rows, or None if it has none."""
        lo, hi = self._image_range(start, end)
        if hi == lo or self.positions is None:
            return None
        return int(self.positions[self.image_rows[lo:hi]].min())

    def max_image_position(self, start: int, end: int) -> int | None:
        """Largest position among the span's image rows, or None if it has none."""
        lo, hi = self._image_range(start, end)
        if hi == lo or self.positions is None:
            return None
        return int(self.positions[self.image_rows[lo:hi]].max())

    def image_offsets(self, start: int, end: int) -> torch.Tensor:
        """The span's image rows as offsets from `start`, on the host."""
        lo, hi = self._image_range(start, end)
        return torch.tensor(self.image_rows[lo:hi], dtype=torch.long) - start

    def device_image_offsets(self, start: int, end: int) -> torch.Tensor:
        """The span's image rows as offsets from `start`, on the device, for indexing."""
        if self._device_image_rows is None:
            # Copied up from the host list: a host-to-device copy does not wait on the stream
            self._device_image_rows = torch.tensor(self.image_rows, dtype=torch.long).to(
                self._device_ids.device, non_blocking=True)
        lo, hi = self._image_range(start, end)
        return self._device_image_rows[lo:hi] - start
