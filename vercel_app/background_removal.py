"""AI subject cutout processing for the homepage API."""
from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from scipy import ndimage

from vercel_app.workflow import WorkflowError, generate_view


MAX_UPLOAD_BYTES = 4_000_000
MAX_PIXELS = 20_000_000
SUPPORTED_TYPES = {"image/png", "image/jpeg", "image/webp"}


class BackgroundRemovalError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 422):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


def _normalize_source(data: bytes, declared_type: str | None) -> tuple[bytes, tuple[int, int]]:
    if not data:
        raise BackgroundRemovalError("EMPTY_FILE", "请选择一张需要抠图的图片")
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
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except BackgroundRemovalError:
        raise
    except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
        raise BackgroundRemovalError("INVALID_IMAGE", "无法安全解码这张图片", 415) from exc

    image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue(), image.size


def _output_size(width: int, height: int) -> str:
    ratio = width / max(height, 1)
    if ratio >= 1.2:
        return "1536x1024"
    if ratio <= 0.84:
        return "1024x1536"
    return "1024x1024"


def _remove_white_halo(image: Image.Image) -> Image.Image:
    """Conservatively replace white-contaminated edge RGB with nearby subject colour."""
    rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()
    rgb = rgba[:, :, :3].astype(np.float32)
    alpha = rgba[:, :, 3]
    opaque = alpha >= 250
    soft_edge = (alpha >= 8) & (alpha < 250)
    if not opaque.any() or not soft_edge.any():
        return image

    distance, nearest_indices = ndimage.distance_transform_edt(
        ~opaque, return_distances=True, return_indices=True,
    )
    nearest_rgb = rgb[nearest_indices[0], nearest_indices[1]]
    edge_light = rgb.mean(axis=2)
    subject_light = nearest_rgb.mean(axis=2)
    light_excess = edge_light - subject_light
    affected = soft_edge & (distance <= 4.0) & (edge_light >= 185) & (light_excess >= 18)
    if not affected.any():
        return image

    strength = np.clip((light_excess - 12.0) / 72.0, 0.0, 1.0)
    strength *= np.clip((250.0 - alpha) / 180.0, 0.2, 1.0)
    blend = strength[:, :, None]
    cleaned = rgb * (1.0 - blend) + nearest_rgb * blend
    rgb[affected] = cleaned[affected]
    rgba[:, :, :3] = np.clip(np.rint(rgb), 0, 255).astype(np.uint8)
    return Image.fromarray(rgba)


def _validate_cutout(data: bytes) -> tuple[bytes, dict]:
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            image = source.convert("RGBA")
    except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
        raise WorkflowError("CUTOUT_INVALID_RESPONSE", "图片接口没有返回有效的 PNG", 502) from exc

    alpha = image.getchannel("A")
    alpha_min, _ = alpha.getextrema()
    if alpha_min >= 250:
        raise WorkflowError(
            "CUTOUT_NOT_TRANSPARENT",
            "图片接口没有生成透明背景，请重新处理这张图片",
            502,
        )

    image = _remove_white_halo(image)
    alpha = image.getchannel("A")
    histogram = alpha.histogram()
    transparent_share = sum(histogram[:245]) / float(alpha.width * alpha.height)
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    while output.tell() > 3_800_000 and min(image.size) > 512:
        next_size = tuple(max(1, round(value * 0.85)) for value in image.size)
        image = image.resize(next_size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, "PNG", optimize=True)
    return output.getvalue(), {
        "width": image.width,
        "height": image.height,
        "transparent_share": round(transparent_share, 4),
        "engine": "ai-subject-cutout-v1",
    }


def remove_subject_background(data: bytes, declared_type: str | None, model: str,
                              quality: str = "medium") -> tuple[bytes, dict, dict]:
    """Identify the main subject in any scene and return a transparent PNG."""
    source, (width, height) = _normalize_source(data, declared_type)
    prompt = (
        "准确识别输入图片中最主要、最完整的前景主体，并制作高质量透明背景抠图。"
        "删除主体之外的全部背景、地面、墙面、环境、投影和背景人物；"
        "保留主体原有轮廓、姿态、比例、颜色、纹理、文字、标识和内部细节，"
        "细致保留头发、毛发、透明或半透明边缘以及镂空区域。"
        "必须彻底去除边缘残留的白边、灰边、原背景色污染和光晕；"
        "放在纯黑色背景上检查时，主体轮廓周围不得出现发白或发灰的描边。"
        "不要重绘、修饰、补造、移动、旋转或裁切主体，不要添加描边、阴影、底座、水印或文字。"
        "输出画布中只能有原主体，背景必须完全透明，输出 PNG。"
    )
    generated, usage = generate_view(
        [source], prompt, model, quality,
        size=_output_size(width, height),
        background="transparent",
    )
    png, metadata = _validate_cutout(generated)
    return png, metadata, usage
