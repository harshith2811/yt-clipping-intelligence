"""Layout Geometry and Filtergraph Composers."""

from __future__ import annotations

import logging

logger = logging.getLogger("ytc.layouts.composer")


def build_talking_head_filter(
    crop_w: int,
    crop_h: int,
    crop_x: int,
    crop_y: int,
    out_w: int = 1080,
    out_h: int = 1920,
) -> str:
    """Standard talking-head vertical crop and scale filter."""
    return f"crop={crop_w}:{crop_h}:{crop_x}:{crop_y},scale={out_w}:{out_h}"


def build_split_screen_interview_filter(
    top_crop_x: int = 0,
    bottom_crop_x: int = 960,
    src_w: int = 1920,
    src_h: int = 1080,
    out_w: int = 1080,
    out_h: int = 1920,
) -> str:
    """Split screen for 2-person interview: top half and bottom half stacked."""
    half_h = out_h // 2
    # Each half takes a 1080x960 window from source
    sub_crop_w = min(int(round(src_h * (out_w / half_h))), src_w) // 2 * 2
    top_crop_x = max(0, min(top_crop_x, src_w - sub_crop_w))
    bottom_crop_x = max(0, min(bottom_crop_x, src_w - sub_crop_w))
    filter_graph = (
        f"[0:v]split=2[vtop_in][vbot_in];"
        f"[vtop_in]crop={sub_crop_w}:{src_h}:{top_crop_x}:0,scale={out_w}:{half_h}[top];"
        f"[vbot_in]crop={sub_crop_w}:{src_h}:{bottom_crop_x}:0,scale={out_w}:{half_h}[bot];"
        f"[top][bot]vstack=inputs=2[outv]"
    )
    return filter_graph


def build_reaction_pip_filter(
    pip_w: int = 360,
    pip_h: int = 640,
    margin: int = 40,
    out_w: int = 1080,
    out_h: int = 1920,
) -> str:
    """Reaction picture-in-picture layout: main content full 9:16 + PiP overlay."""
    pip_x = out_w - pip_w - margin
    pip_y = margin
    filter_graph = (
        f"[0:v]scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h}[base];"
        f"[1:v]scale={pip_w}:{pip_h}[pip];"
        f"[base][pip]overlay={pip_x}:{pip_y}[outv]"
    )
    return filter_graph
