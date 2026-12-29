# Copyright (C) 2026 Xiaomi Corporation
# This software may be used and distributed according to the terms of the Xiaomi Miloco License Agreement.

"""Early digital zoom + downscale for camera frames.

Applied at the earliest perception ingestion point — the decoded BGR frame
callback in :mod:`miloco.perception.collect.camera_adapter`.  The camera may be
configured to stream its main (high-resolution) channel so that a zoomed crop
retains real detail, but keeping full-resolution frames in the sync buffer for
several seconds would cost hundreds of MB per camera.  Cropping (optionally)
and downscaling here means everything downstream — sync window, gate, identity,
buffers, Omni encoding — only ever holds the small frame.

Zoom is a centre crop parameterised by a factor plus a normalised centre.  With
``zoom == 1.0`` the full frame is fitted into the Omni target box
``2*output_short_edge × output_short_edge`` (e.g. 1024×512), preserving the
aspect ratio and never exceeding the box.
"""

from __future__ import annotations

import cv2

ZOOM_MIN = 1.0
ZOOM_MAX = 16.0
DEFAULT_OUTPUT_SHORT_EDGE = 512


def parse_zoom_rect(raw) -> tuple[float, float, float, float] | None:
    """Parse a normalised ``(x, y, w, h)`` rect from config.

    Accepts a four-item sequence or a comma-separated string. Returns ``None``
    for empty or invalid values so callers can fall back to centre/zoom
    cropping. All values are fractions of the full frame in ``[0, 1]``.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return None
    if len(parts) != 4:
        return None
    try:
        x, y, w, h = (float(v) for v in parts)
    except (TypeError, ValueError):
        return None
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(max(w, 0.0), 1.0 - x)
    h = min(max(h, 0.0), 1.0 - y)
    if w <= 0.0 or h <= 0.0:
        return None
    return (x, y, w, h)


def apply_digital_zoom(
    frame,
    *,
    zoom: float = 1.0,
    center_x: float = 0.5,
    center_y: float = 0.5,
    output_short_edge: int = DEFAULT_OUTPUT_SHORT_EDGE,
    rect: tuple[float, float, float, float] | None = None,
):
    """Crop a zoom region and fit it into ``2*output_short_edge × output_short_edge``.

    Args:
        frame: BGR uint8 numpy array (H, W, 3).
        zoom: Digital zoom factor. Values < 1 are clamped to 1 (no crop);
            values above ``ZOOM_MAX`` are clamped.
        center_x: Normalised crop centre X in [0, 1].
        center_y: Normalised crop centre Y in [0, 1].
        output_short_edge: Height of the target box; its width is twice that.
            The crop's aspect ratio is preserved and it is scaled to fit inside
            the box (``2*output_short_edge × output_short_edge``) with at least
            one edge touching the box — never larger than the box.
        rect: Optional normalised ``(x, y, w, h)`` selection. When provided it
            takes precedence over ``zoom``/``center_x``/``center_y`` and may
            have an arbitrary aspect ratio (this is what the web box-select
            UI writes).

    Returns:
        A BGR uint8 array. The result is always contiguous and never a view
        onto the full-resolution source frame, so the large source array can
        be released as soon as the callback returns.
    """
    h, w = int(frame.shape[0]), int(frame.shape[1])
    if h <= 0 or w <= 0:
        return frame

    try:
        z = float(zoom)
    except (TypeError, ValueError):
        z = ZOOM_MIN
    z = min(max(z, ZOOM_MIN), ZOOM_MAX)

    if rect is not None:
        rx, ry, rw, rh = rect
        x0 = max(0, min(w - 1, int(round(rx * w))))
        y0 = max(0, min(h - 1, int(round(ry * h))))
        crop_w = max(1, min(w - x0, int(round(rw * w))))
        crop_h = max(1, min(h - y0, int(round(rh * h))))
        crop = frame[y0 : y0 + crop_h, x0 : x0 + crop_w]
    elif z > ZOOM_MIN:
        try:
            cx = min(max(float(center_x), 0.0), 1.0)
            cy = min(max(float(center_y), 0.0), 1.0)
        except (TypeError, ValueError):
            cx, cy = 0.5, 0.5
        crop_w = max(1, min(w, int(round(w / z))))
        crop_h = max(1, min(h, int(round(h / z))))
        x0 = int(round(cx * w - crop_w / 2.0))
        y0 = int(round(cy * h - crop_h / 2.0))
        x0 = max(0, min(w - crop_w, x0))
        y0 = max(0, min(h - crop_h, y0))
        crop = frame[y0 : y0 + crop_h, x0 : x0 + crop_w]
    else:
        crop = frame

    try:
        short_edge = int(output_short_edge)
    except (TypeError, ValueError):
        short_edge = DEFAULT_OUTPUT_SHORT_EDGE
    short_edge = max(1, short_edge)

    target_w = short_edge * 2
    target_h = short_edge
    crop_h, crop_w = int(crop.shape[0]), int(crop.shape[1])
    if crop_h > 0 and crop_w > 0:
        scale = min(target_w / float(crop_w), target_h / float(crop_h))
        if scale != 1.0:
            new_w = max(1, int(round(crop_w * scale)))
            new_h = max(1, int(round(crop_h * scale)))
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LANCZOS4
            return cv2.resize(crop, (new_w, new_h), interpolation=interp)

    # No resize. If this is a crop it is a view onto the full-resolution source;
    # copy it so the caller does not keep the big backing array alive.
    if crop is not frame:
        return crop.copy()
    return frame
