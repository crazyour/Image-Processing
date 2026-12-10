"""Deterministic white-background removal for the homepage API."""
from __future__ import annotations

import io

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError


MAX_UPLOAD_BYTES = 4_000_000
MAX_PIXELS = 20_000_000
SUPPORTED_TYPES = {"image/png", "image/jpeg", "image/webp"}


class BackgroundRemovalError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 422):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


def _decode_image(data: bytes, declared_type: str | None) -> Image.Image:
    if not data:
        raise BackgroundRemovalError("EMPTY_FILE", "请选择一张白底图片")
    if len(data) > MAX_UPLOAD_BYTES:
        raise BackgroundRemovalError("UPLOAD_TOO_LARGE", "图片不能超过 4 MB", 413)
    if declared_type and declared_type not in SUPPORTED_TYPES:
        raise BackgroundRemovalError("UNSUPPORTED_FILE", "仅支持 PNG、JPEG 或 WebP 图片", 415)
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in {"PNG", "JPEG", "WEBP"} or getattr(source, "n_frames", 1) != 1:
                raise ValueError("unsupported image")
            if source.width < 32 or source.height < 32:
                raise BackgroundRemovalError("IMAGE_DIMENSIONS", "图片宽高至少为 32 像素")
            if source.width * source.height > MAX_PIXELS:
                raise BackgroundRemovalError("IMAGE_DIMENSIONS", "图片像素总数不能超过 2000 万")
            source.load()
            return ImageOps.exif_transpose(source).convert("RGBA")
    except BackgroundRemovalError:
        raise
    except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
        raise BackgroundRemovalError("INVALID_IMAGE", "无法安全解码这张图片", 415) from exc


def remove_white_background(data: bytes, declared_type: str | None) -> tuple[bytes, dict]:
    """Turn border-connected white pixels transparent while preserving enclosed white areas."""
    image = _decode_image(data, declared_type)
    image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    rgba = np.asarray(image, dtype=np.uint8).copy()
    rgb = rgba[:, :, :3].astype(np.float32)
    height, width = rgb.shape[:2]

    border = max(1, min(height, width) // 50)
    samples = np.concatenate((
        rgb[:border, :, :].reshape(-1, 3),
        rgb[-border:, :, :].reshape(-1, 3),
        rgb[:, :border, :].reshape(-1, 3),
        rgb[:, -border:, :].reshape(-1, 3),
    ))
    background = np.median(samples, axis=0)
    if float(background.min()) < 205 or float(background.max() - background.min()) > 45:
        raise BackgroundRemovalError(
            "WHITE_BACKGROUND_NOT_FOUND",
            "没有检测到白色背景，请上传主体四周为白色的图片",
        )

    distance = np.sqrt(np.mean(np.square(rgb - background), axis=2))
    brightness = rgb.mean(axis=2)
    candidate = ((distance <= 82) & (brightness >= 165)).astype(np.uint8)
    label_count, labels = cv2.connectedComponents(candidate, connectivity=8)
    if label_count <= 1:
        raise BackgroundRemovalError("WHITE_BACKGROUND_NOT_FOUND", "没有检测到可移除的白色背景")

    edge_labels = np.unique(np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1])))
    edge_labels = edge_labels[edge_labels != 0]
    background_region = np.isin(labels, edge_labels)

    alpha = np.full((height, width), 255.0, dtype=np.float32)
    # Soft coverage at anti-aliased edges prevents a hard cut and white halo.
    alpha[background_region] = np.clip(distance[background_region] / 72.0 * 255.0, 0, 255)
    alpha = np.minimum(alpha, rgba[:, :, 3].astype(np.float32))
    transparent_share = float(np.count_nonzero(alpha < 245)) / float(height * width)
    if transparent_share < 0.005:
        raise BackgroundRemovalError(
            "WHITE_BACKGROUND_NOT_FOUND",
            "白色背景面积太小，未生成透明图片",
        )

    coverage = alpha[:, :, None] / 255.0
    safe_coverage = np.maximum(coverage, 0.04)
    unmatted = (rgb - (1.0 - coverage) * background[None, None, :]) / safe_coverage
    unmatted = np.clip(unmatted, 0, 255)
    unmatted[coverage[:, :, 0] <= 0.01] = 0

    result = np.dstack((unmatted.astype(np.uint8), np.rint(alpha).astype(np.uint8)))
    result_image = Image.fromarray(result)
    output = io.BytesIO()
    result_image.save(output, "PNG", optimize=True)
    while output.tell() > 3_800_000 and min(result_image.size) > 512:
        next_size = tuple(max(1, round(value * 0.85)) for value in result_image.size)
        result_image = result_image.resize(next_size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        result_image.save(output, "PNG", optimize=True)
    return output.getvalue(), {
        "width": result_image.width,
        "height": result_image.height,
        "transparent_share": round(transparent_share, 4),
        "engine": "white-matte-v1",
    }
