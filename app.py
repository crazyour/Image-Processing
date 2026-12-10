"""Standalone FastAPI entrypoint for Vercel."""
from __future__ import annotations

import base64
import copy
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid
import io
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
import cv2
import numpy as np
import vtracer
from PIL import Image, ImageOps, UnidentifiedImageError
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from vercel_app.store import (
    PublicBlobStore,
    SessionConflict,
    SessionNotFound,
    StoreError,
    create_session,
    delete_view_folder,
    get_view_folder,
    load_color_draft,
    list_deliverables as list_deliverable_records,
    get_background_removal,
    get_background_removals,
    list_background_removals,
    list_local_sessions,
    list_view_folders,
    load_local_preferences,
    load_session,
    local_blob_path,
    local_library_available,
    rotate_local_session_token,
    save_deliverable,
    save_background_removal,
    save_local_preferences,
    save_session,
    save_color_draft,
    save_color_scheme,
    save_view_folder,
    storage_status,
    update_local_session_library,
    update_color_draft,
)
from vercel_app.background_removal import (
    BackgroundRemovalError,
    MAX_UPLOAD_BYTES as MAX_BACKGROUND_REMOVAL_UPLOAD_BYTES,
    remove_subject_background,
)
from vercel_app.auth import (
    FEATURES,
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    AuthError,
    authenticate,
    change_own_password,
    create_user,
    current_user,
    delete_user,
    has_feature,
    list_users,
    revoke_session,
    setup_required,
    update_user,
)
from vercel_app.photography import (
    PhotographyError,
    create_folder as create_photography_folder,
    delete_folder as delete_photography_folder,
    get_media as get_photography_media,
    list_folders as list_photography_folders,
    list_folders_for_admin,
    list_media as list_photography_media,
    require_folder_access,
    save_media as save_photography_media,
    update_folder as update_photography_folder,
)
from vercel_app.connectivity import (
    ConnectivityError,
    analyze_connectivity,
    create_repair_mask,
)
from vercel_app.material_blob import PrivateMaterialBlobStore
from vercel_app.multiview import current_review, local_view_checks, review_signature, review_views
from vercel_app.view_mask import (
    MAX_MASK_DATA_URL, validate_view_mask, prepare_masked_view, composite_view_edit, masked_view_prompt,
)
from vercel_app.mesh_quality import CHECKER_VERSION, MAX_CHECK_BYTES, incomplete_report, process_stl
from vercel_app.mesh_smoothing import SMOOTHER_VERSION, MAX_SMOOTH_BYTES, process_smoothing
from vercel_app.similarity_api import router as similarity_search_router
from vercel_app.usage import (
    UsageLimitError,
    get_usage_limits,
    record_usage,
    release_usage_reservation,
    reserve_usage,
    reset_usage_limits,
    set_usage_limits,
    usage_report,
)
from vercel_app.workflow import (
    AI_GENERATED_VIEWS,
    GENERATED_VIEWS,
    HUNYUAN_VIEW_TYPES,
    VIEW_NAMES,
    WorkflowError,
    analyze_images,
    analyze_coloring,
    effective_prompt,
    fetch_bytes,
    generate_image,
    generate_view,
    model_suffix,
    normalize_image,
    query_hunyuan,
    query_meshy,
    query_meshy_balance,
    submit_hunyuan,
    submit_meshy,
    view_prompt,
)


ROOT = Path(__file__).resolve().parent
ORIGINAL_FRONTEND = ROOT / "frontend_dist"
IMAGE3D_FRONTEND = ROOT / "image3d_frontend"
TEXT2IMAGE_FRONTEND = ROOT / "text2image_frontend"
AUTH_FRONTEND = ROOT / "auth_frontend"
SIMILARITY_SEARCH_FRONTEND = ROOT / "similarity_search_frontend"
PHOTOGRAPHY_FRONTEND = ROOT / "photography_frontend"
WORKBENCH_TOOLS = {
    "creative", "photo-craft", "products", "color-finish", "visual",
    "svg", "dxf", "files", "delivery",
}
WORKBENCH_TOOL_FEATURES = {
    "creative": "creative_studio",
    "photo-craft": "photo_craft",
    "products": "product_center",
    "color-finish": "color_finish",
    "visual": "visual_studio",
    "svg": "svg_studio",
    "dxf": "dxf_studio",
    "files": "file_center",
    "delivery": "delivery_center",
}
WORKBENCH_FEATURES = frozenset(WORKBENCH_TOOL_FEATURES.values())
TASK_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
IMAGE_QUALITIES = {"low", "medium", "high", "xhigh", "max", "auto"}
VALID_STATES = {
    "REFERENCES_READY", "ANALYZING_REFERENCES", "PROMPT_REVIEW", "DESCRIPTION_CONFIRMED",
    "GENERATING_VIEWS", "REVIEWING_VIEWS", "VIEWS_REVIEW", "VIEWS_CONFIRMED", "CONFIRMED",
    "GENERATING_ASSEMBLY", "ASSEMBLY_REVIEW", "ASSEMBLY_CONFIRMED",
    "SUBMITTING_3D", "GENERATING_3D", "SUCCEEDED", "FAILED",
}
TEXT_IMAGE_STATES = {"QUEUED", "GENERATING", "PARTIAL", "SUCCEEDED"}
ANIMAL_CUTOUT_STATES = {
    "READY", "GENERATING", "CANDIDATES_READY", "REPAIR_REQUIRED", "REVIEW_REQUIRED", "SUCCEEDED", "FAILED",
}
TRANSIENT_STATE_TIMEOUTS = {
    "ANALYZING_REFERENCES": 150,
    "GENERATING_VIEWS": 330,
    "REVIEWING_VIEWS": 150,
    "SUBMITTING_3D": 150,
}

MIN_IMAGE3D_REFERENCE_IMAGES = 2
MAX_REFERENCE_IMAGES = 6
MAX_REFERENCE_UPLOAD_BYTES = 4_000_000
MAX_AUTOMATIC_CUTOUT_REPAIRS = 2
CUTOUT_GENERATION_MODEL = "gpt-image-2.5-flare"
CUTOUT_GENERATION_QUALITY = "medium"
CUTOUT_REPAIR_MODEL = "gpt-image-2.5-sunburst"
CUTOUT_REPAIR_QUALITY = "high"
CUTOUT_IMAGE_SIZE = "1024x1024"
TEXT_IMAGE_MODEL = "gpt-image-2.5-flare"
TEXT_IMAGE_QUALITY = "medium"
TEXT_IMAGE_SIZE = "1024x1024"
IMAGE3D_VISION_MODEL = "gpt-6-luna"
IMAGE3D_VIEW_MODEL = "gpt-image-2.5-flare"
IMAGE3D_VIEW_QUALITY = "medium"
IMAGE3D_MATERIAL_MODEL = "gpt-image-2.5-flare"
IMAGE3D_MATERIAL_QUALITY = "medium"
IMAGE3D_MODEL = "hy-3d-3.1"
MESHY_IMAGE3D_MODEL = "meshy-7.1"
SUBJECT_CUTOUT_MODEL = os.getenv("BACKGROUND_REMOVAL_MODEL", "gpt-image-2.5-flare").strip() or "gpt-image-2.5-flare"
SUBJECT_CUTOUT_QUALITY = os.getenv("BACKGROUND_REMOVAL_QUALITY", "medium").strip() or "medium"
MAX_DELIVERABLE_UPLOAD_BYTES = 4_000_000
MAX_PHOTOGRAPHY_UPLOAD_BYTES = 200_000_000
MAX_PHOTOGRAPHY_CHUNK_BYTES = 3_500_000
PHOTOGRAPHY_IMAGE_MAX_EDGE = 2560
PHOTOGRAPHY_VIDEO_MAX_WIDTH = 1920
PHOTOGRAPHY_VIDEO_MAX_HEIGHT = 1080
PHOTOGRAPHY_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
PHOTOGRAPHY_VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
DELIVERABLE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".bmp",
    ".svg", ".ai", ".psd", ".pdf", ".dxf", ".dwg", ".stl", ".obj", ".glb",
    ".gltf", ".fbx", ".step", ".stp", ".iges", ".igs", ".3mf", ".zip",
    ".7z", ".rar", ".txt", ".csv", ".json", ".doc", ".docx", ".xls", ".xlsx",
}
DELIVERABLE_TASKS = {
    "text-image": "文生图",
    "animal-cutout": "照片转镂空剪影",
    "image-3d": "图生 3D",
    "design-engineering": "设计与工程文件",
    "other": "其他成果",
}

app = FastAPI(title="图片生成 3D", version="1.0.0")
app.include_router(similarity_search_router)

PUBLIC_PATHS = {"/login", "/api/health", "/api/auth/status", "/api/auth/login", "/api/login"}
PUBLIC_PREFIXES = ("/assets/", "/branding/", "/auth-static/")


def _account_user(request: Request | None) -> dict | None:
    """Current signed-in account used to attribute provider usage."""
    if request is None:
        return None
    return getattr(request.state, "user", None)


def _metered_provider_call(user: dict | None, feature: str, model: str,
                           action: str, provider_call):
    """Reserve budget, run one paid call, then settle it with provider usage."""
    reservation_id = reserve_usage(user, feature, model, action)
    try:
        result, usage = provider_call()
    except Exception:
        release_usage_reservation(reservation_id)
        raise
    record_usage(user, feature, model, usage, action, reservation_id)
    return result, usage


def _required_feature(path: str) -> str | None:
    if path.startswith("/api/text-image"):
        return "text_or_visual"
    if path.startswith("/api/animal-cutout"):
        return "animal_cutout"
    if (path.startswith("/api/sessions") or path.startswith("/api/view-library")
            or path.startswith("/api/meshy") or path == "/image-to-3d"):
        return "image_to_3d"
    if path == "/text-to-image":
        return "text_or_cutout"
    if path == "/tools/visual":
        return "visual_studio"
    if path.startswith("/api/material-search") or path == "/similarity-search":
        return "similarity_search"
    if path.startswith("/api/deliverables") or path == "/file-upload":
        return "asset_library"
    if path.startswith("/api/photography") or path == "/photography-center":
        return "photography_center"
    if path.startswith("/api/local-library"):
        return "generation_library"
    if path.startswith("/tools/"):
        return WORKBENCH_TOOL_FEATURES.get(path.removeprefix("/tools/"))
    workspace_prefixes = (
        "/api/assets", "/api/jobs", "/api/masters", "/api/reviews", "/api/budget",
        "/api/learning", "/api/schedules", "/api/recipes", "/api/connections",
        "/api/ai-connections",
    )
    if path == "/api/me" or path.startswith(workspace_prefixes):
        return "workbench_any"
    return None


@app.middleware("http")
async def account_access(request: Request, call_next):
    path = request.url.path
    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
        return await call_next(request)

    user = current_user(request.cookies.get(SESSION_COOKIE))
    request.state.user = user
    if not user:
        if path.startswith("/api/"):
            return JSONResponse({"code": "UNAUTHENTICATED", "message": "请先登录"}, status_code=401)
        return RedirectResponse(f"/login?next={path}", status_code=303)

    if path.startswith("/api/admin") or path == "/admin":
        if user["role"] != "admin":
            if path.startswith("/api/"):
                return JSONResponse({"code": "FORBIDDEN", "message": "需要管理员权限"}, status_code=403)
            return RedirectResponse("/?denied=1", status_code=303)

    feature = _required_feature(path)
    allowed = feature is None
    if feature == "text_or_cutout":
        allowed = has_feature(user, "text_to_image") or has_feature(user, "animal_cutout")
    elif feature == "text_or_visual":
        allowed = has_feature(user, "text_to_image") or has_feature(user, "visual_studio")
    elif feature == "generation_library":
        allowed = any(has_feature(user, item) for item in (
            "text_to_image", "animal_cutout", "image_to_3d", "visual_studio",
        ))
    elif feature == "workbench_any":
        allowed = any(has_feature(user, item) for item in WORKBENCH_FEATURES)
    elif feature:
        allowed = has_feature(user, feature)
    if not allowed:
        if path.startswith("/api/"):
            return JSONResponse(
                {"code": "FEATURE_FORBIDDEN", "message": "管理员尚未为此账号开通该功能"},
                status_code=403,
            )
        return RedirectResponse("/?denied=1", status_code=303)
    return await call_next(request)


class PromptUpdate(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)
    view_mode: Literal["faithful", "print_sculpture"] | None = None


class BackgroundRemovalDownloadRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=30)


class ViewGenerationRequest(BaseModel):
    views: list[str] | None = None
    single_step: bool = False


class ViewRefinementRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)
    mask_data_url: str | None = Field(default=None, max_length=MAX_MASK_DATA_URL)
    source_revision: int | None = Field(default=None, ge=1)
    source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ModelViewSelection(BaseModel):
    excluded_views: list[str] = Field(max_length=7)


class TextureEditRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)


class ViewFolderCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    session_id: str = Field(min_length=1, max_length=128)


class ColorDraftSaveRequest(BaseModel):
    name: str | None = Field(default=None, max_length=40)


class ColorFrontRequest(BaseModel):
    previous_name: str | None = Field(default=None, max_length=40)
    previous_palette: list[str] = Field(default_factory=list, max_length=20)


class Generate3DRequest(BaseModel):
    model_provider: Literal["hunyuan", "meshy"] = "meshy"
    quality: Literal["normal", "good"] = "good"
    result_format: Literal["STL"] = "STL"
    image_enhancement: bool = False


class SmoothSTLRequest(BaseModel):
    strength: Literal["gentle", "standard"] = "gentle"
    subdivide: bool = False


class TextImageTaskRequest(BaseModel):
    prompts: list[str] = Field(min_length=1, max_length=5)
    use_preferences: bool = True
    purpose: Literal["general", "visual_studio"] = "general"


class LibraryTaskUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    favorite: bool | None = None
    archived: bool | None = None


class LocalPreferencesUpdate(BaseModel):
    enabled: bool = False
    prompt: str = Field(default="", max_length=4000)


class AnimalCutoutRepairRequest(BaseModel):
    automatic: bool = False


class CutoutCandidateSelectRequest(BaseModel):
    candidate_index: int = Field(ge=0, le=4)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=150)


class UserCreateRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=150)
    role: Literal["member", "admin"] = "member"
    features: list[str] = Field(default_factory=list)


class UserUpdateRequest(BaseModel):
    username: str | None = Field(default=None, min_length=3, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=100)
    password: str | None = Field(default=None, min_length=1, max_length=150)
    role: Literal["member", "admin"] | None = None
    active: bool | None = None
    features: list[str] | None = None


class UsageLimitsUpdateRequest(BaseModel):
    daily_limit_usd: float | None = Field(default=None, ge=0, le=1_000_000)
    weekly_limit_usd: float | None = Field(default=None, ge=0, le=1_000_000)
    monthly_limit_usd: float | None = Field(default=None, ge=0, le=1_000_000)


class UsageLimitResetRequest(BaseModel):
    period: Literal["day", "week", "month", "all"]


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=150)
    new_password: str = Field(min_length=1, max_length=150)


class PhotographyFolderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    member_ids: list[str] = Field(default_factory=list, max_length=500)


class PhotographyUploadCompleteRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    custom_filename: str = Field(default="", max_length=100)
    chunk_count: int = Field(ge=1, le=100)


def _require_local_library_access(header: str | None, request: Request) -> None:
    client_host = request.client.host if request.client else ""
    if (
        header != "1"
        or not local_library_available()
        or client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}
    ):
        raise HTTPException(status_code=404, detail="本地作品库不可用")


def _active_preference_prompt(use_preferences: bool = True) -> str:
    if not use_preferences:
        return ""
    preferences = load_local_preferences()
    if not preferences.get("enabled"):
        return ""
    return str(preferences.get("prompt") or "").strip()


def _apply_personal_preferences(prompt: str, preference_prompt: str) -> str:
    prompt = prompt.strip()
    preference_prompt = preference_prompt.strip()
    if not preference_prompt:
        return prompt
    if not prompt:
        return f"个人长期偏好（本次已启用）：\n{preference_prompt}"
    return f"{prompt}\n\n个人长期偏好（本次已启用）：\n{preference_prompt}"


def _first_url(*values) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            url = value.get("url") or value.get("preview_url")
            if isinstance(url, str) and url:
                return url
        if isinstance(value, list):
            found = _first_url(*value)
            if found:
                return found
    return None


def _asset_urls(value) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for item in value.values():
            found.update(_asset_urls(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_asset_urls(item))
    elif isinstance(value, str) and (
        value.startswith("/local-blobs/") or value.startswith("https://")
    ):
        found.add(value)
    return found


def _library_summary(record: dict) -> dict:
    state = record["state"]
    workflow = state.get("workflow") or "image-to-3d"
    library_workflow = (
        "visual-studio"
        if workflow == "text-to-image" and state.get("purpose") == "visual_studio"
        else workflow
    )
    library = state.get("library") or {}
    if workflow == "text-to-image":
        items = state.get("items") or []
        prompt = next((str(item.get("prompt") or "") for item in items if item.get("prompt")), "")
        preview_url = _first_url(
            [item for item in items if item.get("status") == "SUCCEEDED"],
            items,
            state.get("reference_images"),
        )
        default_title = prompt[:60] or (
            "视觉工作室任务" if library_workflow == "visual-studio" else "文生图任务"
        )
    elif workflow == "animal-photo-cutout":
        prompt = str(state.get("prompt") or "")
        preview_url = _first_url(
            state.get("result"), state.get("candidates"), state.get("source"),
        )
        default_title = "照片转镂空剪影"
    else:
        prompt = str(state.get("input_notes") or state.get("user_prompt") or "")
        preview_url = _first_url(
            state.get("assembly_plan"),
            (state.get("views") or {}).get("front"),
            state.get("reference_images"),
            state.get("reference_image"),
        )
        default_title = prompt[:60] or "图生 3D 任务"
    return {
        "id": record["id"],
        "workflow": library_workflow,
        "status": state.get("status", "UNKNOWN"),
        "title": str(library.get("title") or default_title)[:120],
        "favorite": bool(library.get("favorite")),
        "archived": bool(library.get("archived")),
        "prompt": prompt[:500],
        "preview_url": preview_url,
        "asset_count": len(_asset_urls(state)),
        "created_at": state.get("created_at") or record.get("created_at"),
        "updated_at": state.get("updated_at") or record.get("updated_at"),
        "preference_applied": bool(state.get("preference_prompt")),
    }


@app.exception_handler(WorkflowError)
def workflow_error(_, exc: WorkflowError):
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)


@app.exception_handler(UsageLimitError)
def usage_limit_error(_, exc: UsageLimitError):
    return JSONResponse({
        "code": exc.code,
        "message": exc.message,
        "period": exc.period,
        "used_usd": exc.used_usd,
        "limit_usd": exc.limit_usd,
        "remaining_usd": exc.remaining_usd,
        "estimated_usd": exc.estimated_usd,
        "resets_at": exc.resets_at,
    }, status_code=exc.status)


@app.exception_handler(SessionNotFound)
def session_not_found(_, exc: SessionNotFound):
    return JSONResponse({"code": "NOT_FOUND", "message": str(exc)}, status_code=404)


@app.exception_handler(SessionConflict)
def session_conflict(_, exc: SessionConflict):
    return JSONResponse({"code": "SESSION_CONFLICT", "message": str(exc)}, status_code=409)


@app.exception_handler(StoreError)
def store_error(_, exc: StoreError):
    return JSONResponse({"code": "STORAGE_ERROR", "message": str(exc)}, status_code=503)


@app.exception_handler(AuthError)
def auth_error(_, exc: AuthError):
    if exc.__cause__ is not None:
        logging.getLogger("lingjie.app").error(
            "Authentication failure %s", exc.code, exc_info=exc.__cause__,
        )
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)


@app.exception_handler(PhotographyError)
def photography_error(_, exc: PhotographyError):
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)


@app.exception_handler(BackgroundRemovalError)
def background_removal_error(_, exc: BackgroundRemovalError):
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)


@app.exception_handler(StarletteHTTPException)
def http_error(_, exc: StarletteHTTPException):
    """Keep every API failure compatible with clients expecting code/message JSON."""
    status_codes = {
        400: "BAD_REQUEST",
        401: "UNAUTHENTICATED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        409: "CONFLICT",
        413: "PAYLOAD_TOO_LARGE",
        422: "INVALID_INPUT",
        429: "RATE_LIMITED",
        500: "INTERNAL_ERROR",
        502: "UPSTREAM_ERROR",
        503: "SERVICE_UNAVAILABLE",
    }
    detail = exc.detail if isinstance(exc.detail, str) else "请求未完成"
    return JSONResponse(
        {"code": status_codes.get(exc.status_code, f"HTTP_{exc.status_code}"), "message": detail},
        status_code=exc.status_code,
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
def validation_error(_, exc: RequestValidationError):
    messages = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error.get("loc", ())[1:])
        detail = str(error.get("msg", "输入内容无效"))
        messages.append(f"{field}：{detail}" if field else detail)
    return JSONResponse(
        {"code": "INVALID_INPUT", "message": "；".join(messages)[:500]},
        status_code=422,
    )


def _require_token(token: str | None) -> str:
    if not token or len(token) < 32:
        raise SessionNotFound("缺少有效的会话访问令牌")
    return token


def _load(session_id: str, token: str | None) -> tuple[dict, int]:
    state, version = load_session(session_id, _require_token(token))
    if state.get("status") not in VALID_STATES:
        raise WorkflowError("INVALID_SESSION", "会话状态无效", 500)
    if state["status"] in {"GENERATING_ASSEMBLY", "ASSEMBLY_REVIEW", "ASSEMBLY_CONFIRMED"}:
        state["status"] = "VIEWS_CONFIRMED"
        state["last_error"] = None
        version = _save(state, version)
    timeout = TRANSIENT_STATE_TIMEOUTS.get(state["status"])
    updated_at = int(state.get("updated_at") or state.get("created_at") or 0)
    if timeout and updated_at and int(time.time()) - updated_at > timeout:
        previous_status = state["status"]
        if previous_status == "ANALYZING_REFERENCES":
            state["status"] = "REFERENCES_READY"
            state["last_error"] = {
                "code": "REFERENCE_ANALYSIS_TIMEOUT",
                "message": "参考图分析等待超时，已解除锁定，可重新分析。",
            }
        elif previous_status == "REVIEWING_VIEWS":
            state["status"] = "VIEWS_CONFIRMED" if state.get("confirmed_snapshot") else "VIEWS_REVIEW"
            state["last_error"] = {
                "code": "VIEW_REVIEW_TIMEOUT",
                "message": "视角检查超时，图片已保留；可继续确认并生成 3D，也可只重试检查。",
            }
        elif previous_status == "GENERATING_VIEWS":
            state["status"] = (
                "VIEWS_REVIEW" if state.get("views") else "DESCRIPTION_CONFIRMED"
            )
            state["last_error"] = {
                "code": "VIEW_GENERATION_TIMEOUT",
                "message": "多视图生成等待超时，已解除锁定；已完成的视图会保留，可重试未完成视图。",
            }
        else:
            state["status"] = "VIEWS_CONFIRMED"
            state["last_error"] = {
                "code": "MODEL_SUBMIT_TIMEOUT",
                "message": "3D 任务提交结果未能确认，已解除锁定。重新提交前请先核对所选模型平台的任务，避免重复计费。",
            }
        version = _save(state, version)
    return state, version


def _session_model_provider(state: dict) -> str:
    return state.get("model_provider") or "meshy"


def _session_view_types(state: dict) -> tuple[str, ...]:
    return HUNYUAN_VIEW_TYPES if _session_model_provider(state) == "hunyuan" else AI_GENERATED_VIEWS


def _views_current(state: dict, selected_views=None) -> bool:
    views = state.get("views", {})
    return all(
        view in views and bool(views[view].get("url"))
        and views[view].get("prompt_revision") == state.get("prompt_revision")
        and (state.get("view_source") == "uploaded"
             or views[view].get("view_mode", "faithful") == state.get("view_mode", "faithful"))
        for view in (_session_view_types(state) if selected_views is None else selected_views)
    )


def _selected_model_views(state: dict) -> list[str]:
    excluded = state.get("excluded_3d_views") or []
    return [view for view in _session_view_types(state) if view not in excluded]


def _model_views_ready(state: dict) -> bool:
    selected = _selected_model_views(state)
    return bool(selected) and _views_current(state, selected)


def _require_model_views(state: dict) -> None:
    if not _model_views_ready(state):
        raise WorkflowError("VIEWS_NOT_READY", "请至少保留一张视图，并补全所选视图的当前版本；不使用的视角可点击排除", 409)


def _views_approved(state: dict) -> bool:
    # Compatibility field: eligibility to continue, not an AI quality verdict.
    # Review findings stay visible but no longer veto the user's confirmation.
    return _views_current(state)


def _require_view_approval(state: dict) -> None:
    if not _views_approved(state):
        raise WorkflowError("VIEWS_NOT_READY", "请先补全当前描述和造型模式对应的正、左、右、背四视图", 409)


def _response(state: dict, *, token: str | None = None) -> dict:
    task = copy.deepcopy(state.get("model_task") or state.get("hunyuan_task"))
    result = {
        "session_id": state["session_id"],
        "status": state["status"],
        "analysis": state.get("analysis"),
        "reference_images": state.get("reference_images") or (
            [state["reference_image"]] if state.get("reference_image") else []
        ),
        "texture_edits": state.get("texture_edits", []),
        "active_texture_image": state.get("active_texture_image"),
        "user_prompt": state.get("user_prompt", ""),
        "effective_prompt": state.get("effective_prompt", ""),
        "prompt_revision": state.get("prompt_revision", 1),
        "views_stale": not _views_current(state),
        "views": state.get("views", {}),
        "view_types": list(_session_view_types(state)),
        "model_provider": state.get("model_provider"),
        "view_review": current_review(state),
        "views_approved": _views_approved(state),
        "excluded_3d_views": state.get("excluded_3d_views", []),
        "model_views_ready": _model_views_ready(state),
        "confirmed_at": (state.get("confirmed_snapshot") or {}).get("confirmed_at"),
        "description_confirmed_at": state.get("description_confirmed_at"),
        "assembly_plan": state.get("assembly_plan"),
        "model_task": task,
        "hunyuan_task": task if state.get("hunyuan_task") else None,
        "last_error": None if (state.get("last_error") or {}).get("code") == "VIEW_QUALITY_FAILED"
            else state.get("last_error"),
        "created_at": state.get("created_at"),
        "updated_at": state.get("updated_at"),
        "view_source": state.get("view_source", "generated"),
        "view_mode": state.get("view_mode", "faithful"),
        "preference_prompt": state.get("preference_prompt", ""),
    }
    if token:
        result["access_token"] = token
    return result


def _effective_image3d_references(state: dict) -> list[dict]:
    references = list(state.get("reference_images") or [])
    if references:
        return references[:MAX_REFERENCE_IMAGES]
    return [state["reference_image"]] if state.get("reference_image") else []


def _remember_view_issues(state: dict) -> None:
    """Keep actionable feedback when a serial step invalidates the batch review."""
    review = current_review(state)
    if review is None:
        return
    for view, item in state.get("views", {}).items():
        issues = review.get("views", {}).get(view, {}).get("issues", [])
        if issues:
            item["retry_issues"] = issues
        else:
            item.pop("retry_issues", None)


def _prior_generated_views(state: dict, target: str) -> list[str]:
    """Only earlier, current, non-rejected generated views may guide a new angle."""
    prior = []
    view_types = _session_view_types(state)
    for view in view_types[:view_types.index(target)]:
        item = state.get("views", {}).get(view, {})
        if (item.get("generated") and item.get("url")
                and item.get("prompt_revision") == state.get("prompt_revision")
                and item.get("view_mode", "faithful") == state.get("view_mode", "faithful")
                and not item.get("retry_issues")):
            prior.append(view)
    return prior


def _save(state: dict, version: int) -> int:
    state["updated_at"] = int(time.time())
    return save_session(state["session_id"], state, version)


def _text_image_status(items: list[dict]) -> str:
    statuses = {item.get("status") for item in items}
    if statuses == {"SUCCEEDED"}:
        return "SUCCEEDED"
    if "GENERATING" in statuses:
        return "GENERATING"
    if "FAILED" in statuses:
        return "PARTIAL"
    return "QUEUED"


def _text_image_reference_groups(state: dict) -> tuple[list[dict], list[dict]]:
    if "product_reference_images" in state:
        return state.get("product_reference_images") or [], state.get("example_reference_images") or []
    legacy = state.get("reference_images") or (
        [state["reference_image"]] if state.get("reference_image") else []
    )
    return legacy, []


def _text_image_edit_prompt(prompt: str, product_count: int, example_count: int) -> str:
    groups = []
    if product_count:
        groups.append(
            f"前 {product_count} 张是产品图片：以这些图片确定需要生成的产品主体、结构、材质、颜色和细节。"
        )
    if example_count:
        start = product_count + 1
        end = product_count + example_count
        groups.append(
            f"第 {start} 至 {end} 张是生成样例图片：只参考产品的摆放位置、构图、视角、比例、"
            "场景和整体视觉效果；不要把样例中的其他产品当成目标产品，也不要改变产品图片中的主体身份。"
        )
    return "\n".join([
        "输入图片已按用途分组，请严格区分两组图片。",
        *groups,
        f"用户生成要求：\n{prompt}",
    ])


def _text_image_response(state: dict, *, token: str | None = None) -> dict:
    product_references, example_references = _text_image_reference_groups(state)
    references = product_references + example_references
    result = {
        "task_id": state["session_id"],
        "status": state["status"],
        "items": state["items"],
        "reference_image": references[0] if references else None,
        "reference_images": references,
        "product_reference_images": product_references,
        "example_reference_images": example_references,
        "created_at": state["created_at"],
        "updated_at": state["updated_at"],
        "preference_prompt": state.get("preference_prompt", ""),
        "purpose": state.get("purpose", "general"),
    }
    if token:
        result["access_token"] = token
    return result


def _svg_path(points: np.ndarray) -> str:
    coordinates = points.reshape(-1, 2)
    if len(coordinates) < 3:
        return ""
    commands = [f"M{int(coordinates[0][0])} {int(coordinates[0][1])}"]
    commands.extend(f"L{int(x)} {int(y)}" for x, y in coordinates[1:])
    commands.append("Z")
    return "".join(commands)


def _pixel_cell_contours(mask: np.ndarray) -> list[list[tuple[int, int]]]:
    """Trace closed pixel-cell contours without joining detached islands."""
    foreground = np.asarray(mask, dtype=bool)
    padded = np.pad(foreground, 1, constant_values=False)
    boundaries = (
        foreground & ~padded[:-2, 1:-1],
        foreground & ~padded[1:-1, 2:],
        foreground & ~padded[2:, 1:-1],
        foreground & ~padded[1:-1, :-2],
    )
    outgoing: dict[tuple[int, int], list[tuple[tuple[int, int], int]]] = {}
    for direction, boundary in enumerate(boundaries):
        rows, columns = np.nonzero(boundary)
        for row, column in zip(rows.tolist(), columns.tolist()):
            starts = (
                (column, row),
                (column + 1, row),
                (column + 1, row + 1),
                (column, row + 1),
            )
            ends = (
                (column + 1, row),
                (column + 1, row + 1),
                (column, row + 1),
                (column, row),
            )
            outgoing.setdefault(starts[direction], []).append((ends[direction], direction))

    contours = []
    turn_priority = {1: 0, 0: 1, 3: 2, 2: 3}
    while outgoing:
        start = next(iter(outgoing))
        end, direction = outgoing[start].pop()
        if not outgoing[start]:
            del outgoing[start]
        points = [start, end]
        while end != start:
            options = outgoing.get(end)
            if not options:
                raise ValueError("pixel-cell contour is not closed")
            option_index = min(
                range(len(options)),
                key=lambda index: turn_priority[(options[index][1] - direction) % 4],
            )
            following, direction = options.pop(option_index)
            if not options:
                del outgoing[end]
            end = following
            points.append(end)

        corners = []
        ring = points[:-1]
        for index, point in enumerate(ring):
            previous = ring[index - 1]
            following = ring[(index + 1) % len(ring)]
            if ((point[0] - previous[0]) * (following[1] - point[1])
                    == (point[1] - previous[1]) * (following[0] - point[0])):
                continue
            corners.append(point)
        if len(corners) >= 3:
            contours.append(corners)
    return contours


def _pixel_cell_paths(mask: np.ndarray) -> list[str]:
    """Trace exact pixel-cell outlines so adjacent masks share every boundary."""
    return [
        f"M{corners[0][0]} {corners[0][1]}"
        + "".join(f"L{x} {y}" for x, y in corners[1:])
        + "Z"
        for corners in _pixel_cell_contours(mask)
    ]


def _organic_pixel_cell_paths(mask: np.ndarray) -> list[str]:
    """Turn closed cell contours into softly rounded irregular loops."""
    paths = []
    for corners in _pixel_cell_contours(mask):
        polygon = np.asarray(corners, dtype=np.float32).reshape(-1, 1, 2)
        perimeter = float(cv2.arcLength(polygon, True))
        simplified = cv2.approxPolyDP(
            polygon, max(0.9, min(2.2, perimeter * 0.0025)), True,
        ).reshape(-1, 2)
        if len(simplified) < 3:
            continue
        def coordinate(value: float) -> str:
            rounded = round(float(value), 2)
            return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"

        previous = np.roll(simplified, 1, axis=0)
        following = np.roll(simplified, -1, axis=0)
        incoming = previous - simplified
        outgoing = following - simplified
        incoming_lengths = np.linalg.norm(incoming, axis=1)
        outgoing_lengths = np.linalg.norm(outgoing, axis=1)
        radii = np.minimum(
            2.5, np.minimum(incoming_lengths * 0.35, outgoing_lengths * 0.35),
        )
        entries = simplified + incoming * (radii / incoming_lengths)[:, None]
        exits = simplified + outgoing * (radii / outgoing_lengths)[:, None]
        commands = [f"M{coordinate(entries[0, 0])} {coordinate(entries[0, 1])}"]
        for index, control in enumerate(simplified):
            commands.append(
                f"Q{coordinate(control[0])} {coordinate(control[1])} "
                f"{coordinate(exits[index, 0])} {coordinate(exits[index, 1])}"
            )
            next_index = (index + 1) % len(simplified)
            commands.append(
                f"L{coordinate(entries[next_index, 0])} "
                f"{coordinate(entries[next_index, 1])}"
            )
        commands.append("Z")
        paths.append("".join(commands))
    return paths


COLOR_SVG_TRACE_VERSION = "high-fidelity-half-regions-v9"
COLOR_SVG_MAX_COLORS = 256
COLOR_SVG_SEAM_STROKE_WIDTH = 2.2


def _merge_small_color_regions(
    color_indexes: np.ndarray,
    palette: list[int],
    alpha: np.ndarray,
    *,
    min_region_area: int | None = None,
) -> np.ndarray:
    """Merge tiny connected fragments into similar adjacent organic regions.

    The threshold is an area, not a fixed cell size. Boundaries therefore keep
    following the subject instead of becoming a square pixel grid.
    """
    merged = np.asarray(color_indexes, dtype=np.uint8).copy()
    visible = np.asarray(alpha, dtype=np.uint8) >= 16
    if not np.any(visible):
        return merged
    if min_region_area is None:
        # Keep the apparent blob size stable across output resolutions. This
        # remains an area threshold, never a square grid: every merged region
        # follows its organic boundary and may be strongly irregular.
        # v7 reduces the v6 merge scale by another factor of three. The full
        # 256-colour palette keeps the smaller closed blobs visually distinct.
        min_region_area = max(11, int(np.count_nonzero(visible) / 14400))
    palette_rgb = np.asarray(palette, dtype=np.int16).reshape(-1, 3)
    # Edge contact (rather than diagonal point contact) guarantees that every
    # merge produces one genuinely continuous filled region.
    kernel = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))

    for _ in range(8):
        region_ids = np.full(merged.shape, -1, dtype=np.int32)
        region_colors: list[int] = []
        region_areas: list[int] = []
        region_boxes: list[tuple[int, int, int, int]] = []
        for color_index in np.unique(merged[visible]).tolist():
            source = ((merged == color_index) & visible).astype(np.uint8)
            component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
                source, connectivity=4,
            )
            for component_index in range(1, component_count):
                region_id = len(region_colors)
                region_ids[labels == component_index] = region_id
                x, y, width, height, area = stats[component_index].tolist()
                region_colors.append(color_index)
                region_areas.append(int(area))
                region_boxes.append((x, y, width, height))

        colors_array = np.asarray(region_colors, dtype=np.uint8)
        areas_array = np.asarray(region_areas, dtype=np.int64)
        targets = np.arange(len(region_colors), dtype=np.int32)
        height, width = merged.shape
        for region_id in np.argsort(areas_array).tolist():
            area = int(areas_array[region_id])
            if area >= min_region_area:
                continue
            x, y, box_width, box_height = region_boxes[region_id]
            left, top = max(0, x - 1), max(0, y - 1)
            right = min(width, x + box_width + 1)
            bottom = min(height, y + box_height + 1)
            crop = region_ids[top:bottom, left:right]
            component = crop == region_id
            border = cv2.dilate(component.astype(np.uint8), kernel).astype(bool)
            neighbour_ids = crop[border & ~component & (crop >= 0)]
            if not neighbour_ids.size:
                continue
            candidates, contact = np.unique(neighbour_ids, return_counts=True)
            eligible = (
                (areas_array[candidates] > area)
                | ((areas_array[candidates] == area) & (candidates < region_id))
            )
            candidates, contact = candidates[eligible], contact[eligible]
            if not candidates.size:
                continue
            source_rgb = palette_rgb[colors_array[region_id]].astype(np.int32)
            differences = palette_rgb[colors_array[candidates]].astype(np.int32) - source_rgb
            distances = np.sum(differences ** 2, axis=1, dtype=np.int64)
            candidate_boxes = np.asarray(
                [region_boxes[int(candidate)] for candidate in candidates],
                dtype=np.float64,
            )
            union_left = np.minimum(float(x), candidate_boxes[:, 0])
            union_top = np.minimum(float(y), candidate_boxes[:, 1])
            union_right = np.maximum(
                float(x + box_width), candidate_boxes[:, 0] + candidate_boxes[:, 2],
            )
            union_bottom = np.maximum(
                float(y + box_height), candidate_boxes[:, 1] + candidate_boxes[:, 3],
            )
            union_width = np.maximum(1.0, union_right - union_left)
            union_height = np.maximum(1.0, union_bottom - union_top)
            aspect = np.maximum(
                union_width / union_height, union_height / union_width,
            )
            combined_area = area + areas_array[candidates].astype(np.float64)
            empty_ratio = 1.0 - np.minimum(
                1.0, combined_area / (union_width * union_height),
            )
            colour_penalty = distances.astype(np.float64) / (3.0 * 255.0 ** 2)
            contact_bonus = contact.astype(np.float64) / max(1.0, np.sqrt(area))
            # Prefer a compact union first, then a long shared edge and a close
            # colour. This prevents small fragments from forming thin ribbons.
            score = aspect + empty_ratio + colour_penalty * 0.45 - contact_bonus * 0.18
            targets[region_id] = candidates[int(np.argmin(score))]

        changed_regions = np.flatnonzero(targets != np.arange(len(targets)))
        if not changed_regions.size:
            break
        for region_id in changed_regions.tolist():
            target = int(targets[region_id])
            while targets[target] != target:
                target = int(targets[target])
            targets[region_id] = target
        merged[visible] = colors_array[targets[region_ids[visible]]]
    return merged


def _image_svg(image: bytes, size: str) -> bytes:
    """Trace the original pixels into high-fidelity, editable spline regions."""
    try:
        with Image.open(io.BytesIO(image)) as source:
            source.load()
            original_width, original_height = source.size
            traced = source.convert("RGBA")
    except (OSError, ValueError):
        try:
            width_text, height_text = size.lower().split("x", 1)
            original_width, original_height = int(width_text), int(height_text)
        except (AttributeError, TypeError, ValueError):
            original_width = original_height = 1024
        traced = Image.new("RGBA", (original_width, original_height), "white")

    traced.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    width, height = traced.size
    encoded = io.BytesIO()
    traced.save(encoded, "PNG")
    config = vtracer.Config(
        clustering="color-cluster",
        hierarchical="cutout",
        mode="spline",
        filter_speckle=1,
        color_precision=8,
        layer_difference=5,
        corner_threshold=90,
        length_threshold=2.0,
        max_iterations=10,
        splice_threshold=45,
        path_precision=2,
        optimize=1,
    )
    try:
        raw_svg = config.convert_bytes(encoded.getvalue())
        root = ET.fromstring(raw_svg)
    except Exception as exc:
        raise WorkflowError(
            "TEXT_IMAGE_SVG_TRACE_FAILED",
            "SVG 高保真矢量追踪失败，请重新生成或下载 PNG 原图",
            502,
        ) from exc

    namespace = "http://www.w3.org/2000/svg"
    root.set("version", "1.1")
    root.set("width", f"{original_width}px")
    root.set("height", f"{original_height}px")
    root.set("viewBox", f"0 0 {width} {height}")
    root.set("preserveAspectRatio", "xMidYMid meet")
    paths = list(root.iter(f"{{{namespace}}}path"))
    for path_index, path in enumerate(paths):
        fill = path.get("fill", "#000000")
        path.set("id", f"region-{path_index}")
        path.set("class", "vector-region")
        path.set("data-source-color", fill.lower())
        path.attrib.pop("stroke", None)
        path.attrib.pop("stroke-width", None)

    title = ET.Element(f"{{{namespace}}}title")
    title.text = "High-fidelity vector trace of the generated image"
    description = ET.Element(f"{{{namespace}}}desc")
    description.text = (
        "Original colours and edge-aware spline regions are preserved without an embedded raster."
    )
    style = ET.Element(f"{{{namespace}}}style")
    style.text = (
        ".vector-region{cursor:crosshair;pointer-events:visiblePainted;"
        "shape-rendering:geometricPrecision}"
        ".vector-region:hover{stroke:#00d9ff;stroke-width:1;"
        "vector-effect:non-scaling-stroke}"
    )
    root.insert(0, style)
    root.insert(0, description)
    root.insert(0, title)
    ET.register_namespace("", namespace)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _image_outer_mask(traced: Image.Image) -> np.ndarray:
    """Build a subject mask while retaining meaningful detached pieces.

    Text-to-image results often contain a composition whose small leaves, buds,
    or ornaments do not touch the main subject.  Those are still part of the
    requested *outer* outline.  Filter connected components by area instead of
    collapsing the mask to the single largest component; the latter silently
    dropped valid detached outlines.
    """
    rgba = np.asarray(traced.convert("RGBA"), dtype=np.uint8)
    alpha = rgba[:, :, 3]
    alpha_ratio = float(np.mean(alpha >= 16))
    if alpha_ratio < 0.995:
        foreground = np.where(alpha >= 16, 255, 0).astype(np.uint8)
    else:
        rgb = rgba[:, :, :3]
        height, width = rgb.shape[:2]
        border = max(1, min(height, width) // 40)
        samples = np.concatenate([
            rgb[:border].reshape(-1, 3), rgb[-border:].reshape(-1, 3),
            rgb[:, :border].reshape(-1, 3), rgb[:, -border:].reshape(-1, 3),
        ])
        background = np.median(samples.astype(np.float32), axis=0)
        distance = np.sqrt(np.mean((rgb.astype(np.float32) - background) ** 2, axis=2))
        distance_u8 = np.clip(distance, 0, 255).astype(np.uint8)
        threshold, _ = cv2.threshold(distance_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        foreground = np.where(distance_u8 > max(8, threshold), 255, 0).astype(np.uint8)
    kernel_size = max(3, (min(foreground.shape) // 180) * 2 + 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
    foreground = cv2.morphologyEx(foreground, cv2.MORPH_CLOSE, kernel, iterations=2)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(foreground, connectivity=8)
    if count <= 1:
        return np.zeros(foreground.shape, dtype=np.uint8)

    component_areas = stats[1:, cv2.CC_STAT_AREA]
    largest_area = int(component_areas.max())
    image_area = int(foreground.shape[0] * foreground.shape[1])
    # Keep detached parts large enough to be intentional (for example a flower
    # bud), while rejecting isolated antialiasing pixels and background texture.
    minimum_area = max(
        4,
        int(round(image_area * 0.0002)),
        int(round(largest_area * 0.0025)),
    )
    kept_labels = 1 + np.flatnonzero(component_areas >= minimum_area)
    return np.where(np.isin(labels, kept_labels), 255, 0).astype(np.uint8)


def _smooth_image_outer_contour(contour: np.ndarray, supersample: int) -> np.ndarray:
    """Smooth raster stair steps without moving or rounding intentional corners."""
    points = contour.reshape(-1, 2).astype(np.float64) / supersample
    if len(points) < 8:
        return points

    sigma = 1.1
    radius = 4
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    weights = np.exp(-(offsets ** 2) / (2.0 * sigma ** 2))
    weights /= weights.sum()
    candidate = sum(
        weight * np.roll(points, int(offset), axis=0)
        for offset, weight in zip(offsets, weights)
    )

    corner_span = max(3, round(supersample * 1.5))
    incoming = np.roll(points, corner_span, axis=0) - points
    outgoing = np.roll(points, -corner_span, axis=0) - points
    lengths = np.linalg.norm(incoming, axis=1) * np.linalg.norm(outgoing, axis=1)
    cosine = np.divide(
        np.sum(incoming * outgoing, axis=1),
        lengths,
        out=np.full(len(points), -1.0),
        where=lengths > 1e-9,
    )
    angles = np.degrees(np.arccos(np.clip(cosine, -1.0, 1.0)))
    smooth_weight = np.clip((angles - 100.0) / 35.0, 0.0, 1.0)
    displacement = (candidate - points) * smooth_weight[:, None]
    distance = np.linalg.norm(displacement, axis=1)
    displacement *= np.minimum(1.0, 0.35 / np.maximum(distance, 1e-9))[:, None]
    smoothed = points + displacement

    perimeter = cv2.arcLength(smoothed.astype(np.float32).reshape(-1, 1, 2), True)
    epsilon = max(0.10, perimeter * 0.0001)
    simplified = cv2.approxPolyDP(
        smoothed.astype(np.float32).reshape(-1, 1, 2), epsilon, True,
    ).reshape(-1, 2)
    while len(simplified) > 4000:
        epsilon *= 1.35
        simplified = cv2.approxPolyDP(
            smoothed.astype(np.float32).reshape(-1, 1, 2), epsilon, True,
        ).reshape(-1, 2)
    return simplified.astype(np.float64)


def _image_dxf(image: bytes) -> bytes:
    """Trace only meaningful external subject outlines, never internal detail."""
    with Image.open(io.BytesIO(image)) as source:
        source.load()
        traced = source.convert("RGBA")
    traced.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    width, height = traced.size
    scale = 100.0 / max(width, height)
    entities: list[str] = []
    next_handle = 0x100

    def new_handle() -> str:
        nonlocal next_handle
        handle = f"{next_handle:X}"
        next_handle += 1
        return handle

    mask = _image_outer_mask(traced)
    supersample = 4
    antialiased = cv2.resize(
        cv2.GaussianBlur(mask, (0, 0), 0.45),
        None,
        fx=supersample,
        fy=supersample,
        interpolation=cv2.INTER_CUBIC,
    )
    traced_mask = np.where(antialiased >= 128, 255, 0).astype(np.uint8)
    contours, _ = cv2.findContours(traced_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        if cv2.contourArea(contour) / (supersample ** 2) < 1:
            continue
        points = _smooth_image_outer_contour(contour, supersample)
        if len(points) >= 3:
            vertices = "".join(
                f"0\nVERTEX\n5\n{new_handle()}\n8\nOUTLINE\n"
                f"10\n{x * scale:.4f}\n20\n{(height - y) * scale:.4f}\n30\n0.0000\n70\n0\n"
                for x, y in points
            )
            entities.append(
                f"0\nPOLYLINE\n5\n{new_handle()}\n8\nOUTLINE\n66\n1\n"
                "10\n0.0000\n20\n0.0000\n30\n0.0000\n70\n1\n"
                f"{vertices}"
                f"0\nSEQEND\n5\n{new_handle()}\n8\nOUTLINE\n"
            )
    if not entities:
        raise WorkflowError("TEXT_IMAGE_DXF_EMPTY", "当前图片没有可导出的最外层轮廓", 409)
    document = (
        "0\nSECTION\n2\nHEADER\n"
        "9\n$ACADVER\n1\nAC1009\n"
        "9\n$MEASUREMENT\n70\n1\n"
        f"9\n$HANDSEED\n5\n{next_handle:X}\n"
        "0\nENDSEC\n"
        "0\nSECTION\n2\nTABLES\n"
        "0\nTABLE\n2\nLTYPE\n70\n1\n"
        "0\nLTYPE\n2\nCONTINUOUS\n70\n64\n3\nSolid line\n72\n65\n73\n0\n40\n0.0\n"
        "0\nENDTAB\n"
        "0\nTABLE\n2\nLAYER\n70\n1\n"
        "0\nLAYER\n2\nOUTLINE\n70\n0\n62\n7\n6\nCONTINUOUS\n"
        "0\nENDTAB\n0\nENDSEC\n"
        "0\nSECTION\n2\nBLOCKS\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n"
        + "".join(entities)
        + "0\nENDSEC\n0\nEOF\n"
    )
    return document.replace("\n", "\r\n").encode("ascii")


def _load_text_image_task(task_id: str, token: str | None) -> tuple[dict, int]:
    state, version = load_session(task_id, _require_token(token))
    if state.get("workflow") != "text-to-image" or state.get("status") not in TEXT_IMAGE_STATES:
        raise SessionNotFound("文生图任务不存在")
    now = int(time.time())
    changed = False
    for item in state.get("items", []):
        started_at = int(item.get("started_at") or 0)
        if item.get("status") == "GENERATING" and started_at and now - started_at > 330:
            item["status"] = "FAILED"
            item["error"] = {
                "code": "IMAGE_GENERATION_TIMEOUT",
                "message": "本张图片生成等待超时，已解除锁定，可以单独重试。",
            }
            changed = True
    if changed:
        state["status"] = _text_image_status(state["items"])
        version = _save(state, version)
    return state, version


def _animal_cutout_response(state: dict, *, token: str | None = None) -> dict:
    connectivity = state.get("connectivity")
    current_result = state.get("result")
    original_result = state.get("original_result")
    repairs = [
        {key: value for key, value in item.items() if key not in {"model", "quality"}}
        for item in state.get("repair_history", [])
    ]
    response = {
        "task_id": state["session_id"],
        "status": state["status"],
        "prompt": state["prompt"],
        "source_url": state["source"]["url"],
        "generation_count": state.get("generation_count", 1),
        "candidates": state.get("candidates", []),
        "selected_candidate_index": state.get("selected_candidate_index"),
        "result": current_result,
        "connectivity": connectivity,
        "repair_attempts": state.get("repair_attempts", 0),
        "automatic_repair_attempts": state.get("automatic_repair_attempts", 0),
        "max_automatic_repair_attempts": MAX_AUTOMATIC_CUTOUT_REPAIRS,
        "operation": state.get("operation"),
        "can_manual_repair": bool(
            current_result and connectivity and not connectivity.get("passed")
            and connectivity.get("island_count", 0) > 0
            and state.get("status") not in {"GENERATING", "FAILED"}
        ),
        "can_restore_original": bool(
            original_result and current_result
            and original_result.get("url") != current_result.get("url")
            and state.get("status") != "GENERATING"
        ),
        "process_details": {
            "generation_prompt": state.get("prompt", ""),
            "repair_prompt_template": ANIMAL_CUTOUT_REPAIR_PROMPT,
            "original_result": original_result,
            "repairs": repairs,
        },
        "last_error": state.get("last_error"),
        "created_at": state["created_at"],
        "updated_at": state["updated_at"],
        "preference_prompt": state.get("preference_prompt", ""),
    }
    if token:
        response["access_token"] = token
    return response


def _load_animal_cutout_task(task_id: str, token: str | None) -> tuple[dict, int]:
    state, version = load_session(task_id, _require_token(token))
    if state.get("workflow") != "animal-photo-cutout" or state.get("status") not in ANIMAL_CUTOUT_STATES:
        raise SessionNotFound("照片转镂空剪影任务不存在")
    started_at = int(state.get("started_at") or 0)
    if state["status"] == "GENERATING" and started_at and int(time.time()) - started_at > 330:
        operation = state.get("operation")
        repairing = operation == "repair" and state.get("result")
        selecting = operation == "select" and state.get("candidates")
        state["status"] = (
            "REVIEW_REQUIRED" if repairing else
            "CANDIDATES_READY" if selecting else
            "FAILED"
        )
        state["last_error"] = ({
            "code": "ANIMAL_REPAIR_TIMEOUT",
            "message": "AI 修复等待超时，已保留当前结果，可手动再次修复。",
        } if repairing else {
            "code": "CUTOUT_SELECTION_TIMEOUT",
            "message": "候选图连通性检测超时，已保留候选图，可重新选择。",
        } if selecting else {
            "code": "ANIMAL_CUTOUT_TIMEOUT",
            "message": "镂空剪影候选生成等待超时，已解除锁定，可以重试。",
        })
        state["operation"] = None
        version = _save(state, version)
    return state, version


ANIMAL_CUTOUT_PROMPT = """
核心目标
把照片转换为可用于激光切割 / CNC 制图的单片平面黑白镂空剪影设计。

主体要求
- 识别并保留照片中的主要视觉主体；主体可以是人物、动物、植物、器物、车辆、建筑、风景或它们的组合。
- 删除用户未要求保留的背景杂物、界面、文字和水印；若主体本身是风景或场景，则保留最有辨识力的地形、建筑、植物和空间层次。
- 保持原照片中主体的准确数量、外轮廓、比例、姿态、朝向、相互位置，以及 1–5 个最有辨识力的结构或纹理分区。
- 不得把主体替换成另一种人物、动物、物体、建筑或场景。

画面要求
- 构图清楚、主体突出，尽量保持原照片的视角和构图关系。
- 纯白背景。
- 纯黑表示保留材料，纯白表示去除区域。
- 只能使用硬边纯黑和纯白。
- 不使用灰度、彩色、阴影、渐变、照片纹理、立体效果、装饰性边框、文字、水印或尺寸线。

结构硬约束（最高优先级）
- 所有黑色保留材料必须整体连通，形成一个连续稳定的单片结构。
- 不得出现任何悬空黑色孤岛。
- 所有内部黑色线条、纹理块、五官、零件、枝叶、建筑或风景层次，必须通过清晰且足够宽的连接点连接到主体。
- 不得出现：
  - 断开的黑线
  - 被白色完全包围的小黑块
  - 极细细颈或单像素连接
  - 轮廓、纹理、五官、枝叶、零件或景物中的漂浮黑块
  - 切割后会脱落的细小局部细节
- 若某处细节无法自然连回主体，则宁可简化、合并或删除，也不要保留为独立黑块。

风格要求
- 连接方式尽量顺着主体的自然轮廓、结构走势、纹理方向或景物层次。
- 不要使用生硬横杆、机械式桥接，也不要大面积涂黑粗暴吞掉细节。
- 整体轮廓和内部负形简洁清楚，适合后续人工检查与矢量化。
- 外轮廓和孔洞边界应连续、平滑，不得出现像素台阶、锯齿、重复小折线或抖动边缘。

输出要求
- 只输出一张完整设计图。
- 不输出原图对比、产品效果图、多方案拼贴或说明文字。
- 本图仅为视觉候选，不代表已通过实际加工验证。
""".strip()


ANIMAL_CUTOUT_REPAIR_PROMPT = """
图片1是必须保留的当前纯黑白镂空图，透明蒙版是唯一允许修改的局部。请在每个透明区域内，让断开的黑色部分跨过白色断缝，并顺着当前主体的轮廓、结构、纹理或景物层次自然连接到附近主体；无法自然连接就删除该孤岛，不能只重新描绘原图。
输出一张硬边纯黑白镂空图；蒙版外保持图片1不变，只修改蒙版内的连接，最终不得含灰度、颜色、标记或文字。
""".strip()


def _inspect_and_store_cutout(task_id: str, image: bytes, stem: str) -> dict:
    try:
        report, diagnostic = analyze_connectivity(image)
    except ConnectivityError as exc:
        raise WorkflowError("CONNECTIVITY_CHECK_FAILED", str(exc), 422) from exc
    report["diagnostic_url"] = PublicBlobStore().put(
        f"animal-cutout/{task_id}/{stem}-diagnostic.png", diagnostic, "image/png",
    )
    return report


def _cutout_repair_prompt(connectivity: dict) -> str:
    disconnected = int(connectivity.get("disconnected_island_count", 0))
    fragile = int(connectivity.get("fragile_connection_count", 0))
    issue_summary = f"本图有 {disconnected} 个断开孤岛"
    if fragile:
        issue_summary += f"和 {fragile} 处薄弱连接"
    return f"{issue_summary}。{ANIMAL_CUTOUT_REPAIR_PROMPT}"


def _cutout_result(image: bytes, url: str, usage: dict, connectivity: dict,
                   *, revision: int) -> dict:
    return {
        "url": url,
        "sha256": hashlib.sha256(image).hexdigest(),
        "size_bytes": len(image),
        "usage": usage,
        "revision": revision,
        "connectivity": connectivity,
    }


def _cutout_status(connectivity: dict, automatic_attempts: int) -> str:
    if connectivity.get("passed"):
        return "SUCCEEDED"
    if (
        connectivity.get("island_count", 0) > 0
        and automatic_attempts < MAX_AUTOMATIC_CUTOUT_REPAIRS
    ):
        return "REPAIR_REQUIRED"
    return "REVIEW_REQUIRED"


def _model_settings(vision_model: str, image_model: str,
                    image_quality: str, hunyuan_model: str) -> dict[str, str]:
    models = {
        "vision_model": vision_model.strip(),
        "image_model": image_model.strip(),
        "image_quality": image_quality.strip(),
        "hunyuan_model": hunyuan_model.strip(),
    }
    if any(not MODEL_NAME.fullmatch(models[name]) for name in ("vision_model", "image_model", "hunyuan_model")):
        raise WorkflowError("INVALID_MODEL", "模型名称格式无效", 422)
    if models["image_quality"] not in IMAGE_QUALITIES:
        raise WorkflowError("INVALID_IMAGE_QUALITY", "图片质量设置无效", 422)
    return models


def _session_model_settings(state: dict) -> dict[str, str]:
    models = state.get("model_settings")
    if not isinstance(models, dict):
        raise WorkflowError("MODEL_SETTINGS_MISSING", "旧会话没有模型设置，请重新上传图片", 409)
    return models


def _session_view_model_settings(state: dict) -> dict[str, str]:
    """Roll back the 2.6 trial when the user next generates or edits a view."""
    models = dict(_session_model_settings(state))
    if models.get("image_model") == "gpt-image-2.6-sunburst":
        models.update(image_model=IMAGE3D_VIEW_MODEL, image_quality=IMAGE3D_VIEW_QUALITY)
    return models


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "workflow": "gpt-multiview-to-hunyuan-3d",
        "model_configuration": "server-managed",
        "storage": storage_status(),
    }


@app.get("/api/local-library/tasks")
def local_library_tasks(
    request: Request,
    x_local_library: str | None = Header(default=None),
):
    _require_local_library_access(x_local_library, request)
    tasks = [_library_summary(record) for record in list_local_sessions()]
    tasks.sort(key=lambda item: (not item["favorite"], -(int(item["updated_at"]) if isinstance(item["updated_at"], (int, float)) else 0)))
    return {"items": [item for item in tasks if not item["archived"]]}


@app.post("/api/local-library/tasks/{task_id}/resume")
def resume_local_library_task(
    task_id: str,
    request: Request,
    x_local_library: str | None = Header(default=None),
):
    _require_local_library_access(x_local_library, request)
    if not TASK_ID.fullmatch(task_id):
        raise HTTPException(status_code=404, detail="作品记录不存在")
    token = secrets.token_urlsafe(32)
    state = rotate_local_session_token(task_id, token)
    workflow = state.get("workflow") or "image-to-3d"
    public_workflow = (
        "visual-studio"
        if workflow == "text-to-image" and state.get("purpose") == "visual_studio"
        else workflow
    )
    return {
        "task_id": task_id,
        "access_token": token,
        "workflow": public_workflow,
        "page": (
            "/tools/visual" if public_workflow == "visual-studio"
            else "/text-to-image" if workflow in {"text-to-image", "animal-photo-cutout"}
            else "/image-to-3d"
        ),
    }


@app.patch("/api/local-library/tasks/{task_id}")
def update_local_library_task(
    task_id: str,
    data: LibraryTaskUpdate,
    request: Request,
    x_local_library: str | None = Header(default=None),
):
    _require_local_library_access(x_local_library, request)
    if not TASK_ID.fullmatch(task_id):
        raise HTTPException(status_code=404, detail="作品记录不存在")
    values = data.model_dump(exclude_none=True)
    if "title" in values:
        values["title"] = values["title"].strip()
    state = update_local_session_library(task_id, values)
    return _library_summary({
        "id": task_id,
        "state": state,
        "created_at": state.get("created_at"),
        "updated_at": state.get("updated_at"),
    })


@app.get("/api/local-library/preferences")
def get_local_library_preferences(
    request: Request,
    x_local_library: str | None = Header(default=None),
):
    _require_local_library_access(x_local_library, request)
    return load_local_preferences()


@app.put("/api/local-library/preferences")
def update_local_library_preferences(
    data: LocalPreferencesUpdate,
    request: Request,
    x_local_library: str | None = Header(default=None),
):
    _require_local_library_access(x_local_library, request)
    prompt = data.prompt.strip()
    if data.enabled and not prompt:
        raise WorkflowError("PREFERENCE_REQUIRED", "启用个人偏好前请先填写偏好内容", 422)
    return save_local_preferences(data.enabled, prompt)


@app.get("/api/bootstrap/status", include_in_schema=False)
def legacy_bootstrap_status():
    return {"required": False, "desktop": False, "compatibility_mode": True}


@app.get("/api/auth/status", include_in_schema=False)
def auth_status():
    return {"setup_required": setup_required()}


def _set_session_cookie(response: Response, token: str) -> None:
    secure = bool(
        os.getenv("VERCEL")
        or os.getenv("AUTH_SECURE_COOKIE", "").lower() in {"1", "true", "yes"}
    )
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS, httponly=True,
        secure=secure, samesite="strict", path="/",
    )


@app.post("/api/auth/login", include_in_schema=False)
@app.post("/api/login", include_in_schema=False)
def sign_in(data: LoginRequest, response: Response):
    token, user = authenticate(data.username, data.password)
    _set_session_cookie(response, token)
    return {"user": user}


@app.post("/api/auth/logout", include_in_schema=False)
@app.post("/api/logout", include_in_schema=False)
def sign_out(request: Request, response: Response):
    revoke_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me", include_in_schema=False)
def auth_me(request: Request):
    return {"user": request.state.user, "feature_catalog": FEATURES}


@app.get("/api/admin/users", include_in_schema=False)
def admin_users():
    return {"users": list_users(), "feature_catalog": FEATURES}


def _require_managed_user(user_id: str) -> dict:
    user = next((item for item in list_users() if item["id"] == user_id), None)
    if not user:
        raise AuthError("USER_NOT_FOUND", "账号不存在", 404)
    return user


@app.post("/api/admin/users", status_code=201, include_in_schema=False)
def admin_create_user(data: UserCreateRequest):
    user = create_user(data.username, data.name, data.password, data.role, data.features)
    return {"user": user}


@app.patch("/api/admin/users/{user_id}", include_in_schema=False)
def admin_update_user(user_id: str, data: UserUpdateRequest, request: Request):
    changes = data.model_dump(exclude_none=True)
    return {"user": update_user(user_id, changes, request.state.user["id"])}


@app.delete("/api/admin/users/{user_id}", include_in_schema=False)
def admin_delete_user(user_id: str, request: Request):
    """Delete a team account. Its sessions end immediately."""
    delete_user(user_id, request.state.user["id"])
    return {"ok": True}


@app.get("/api/admin/users/{user_id}/usage-limits", include_in_schema=False)
def admin_get_usage_limits(user_id: str):
    _require_managed_user(user_id)
    return {"limits": get_usage_limits(user_id)}


@app.put("/api/admin/users/{user_id}/usage-limits", include_in_schema=False)
def admin_set_usage_limits(user_id: str, data: UsageLimitsUpdateRequest, request: Request):
    _require_managed_user(user_id)
    return {"limits": set_usage_limits(
        user_id,
        daily_limit_usd=data.daily_limit_usd,
        weekly_limit_usd=data.weekly_limit_usd,
        monthly_limit_usd=data.monthly_limit_usd,
        actor_id=request.state.user["id"],
    )}


@app.post("/api/admin/users/{user_id}/usage-limits/reset", include_in_schema=False)
def admin_reset_usage_limits(user_id: str, data: UsageLimitResetRequest, request: Request):
    _require_managed_user(user_id)
    return {"limits": reset_usage_limits(
        user_id, data.period, actor_id=request.state.user["id"],
    )}


@app.post("/api/auth/password", include_in_schema=False)
def change_own_password_route(data: ChangePasswordRequest, request: Request):
    """Let the signed-in account change its own password."""
    change_own_password(
        request.state.user["id"], data.current_password, data.new_password,
        request.cookies.get(SESSION_COOKIE),
    )
    return {"ok": True}


@app.get("/api/admin/usage", include_in_schema=False)
def admin_usage():
    """Token and dollar usage per account and per feature."""
    return usage_report(list_users())


@app.get("/api/me", include_in_schema=False)
def legacy_cloud_workspace(request: Request):
    image_api_ready = bool(
        os.getenv("OPENAI_API_KEY", "").strip()
        and os.getenv("OPENAI_BASE_URL", "").strip()
    )
    return {
        "user": {
            "id": request.state.user["id"],
            "name": request.state.user["name"],
            "role": request.state.user["role"],
            "features": request.state.user["features"],
        },
        "desktop": False,
        "workspace": {
            "id": "cloud-workspace",
            "name": "灵界云端工作台",
            "learning_enabled": False,
            "personalization_enabled": False,
            "review_position": 0,
            "learned_position": 0,
            "active_snapshot_id": None,
        },
        "assistant": {"id": "cloud-assistant", "name": "灵界助手"},
        "private_workspace": True,
        "key_bound": True,
        "api_setup_required": False,
        "free_services": {},
        "provider": "server-managed",
        "mode": "SERVER_MANAGED",
        "budget_scope": "PROVIDER_ACCOUNT",
        "live_enabled": image_api_ready,
        "styles": [],
        "compatibility_mode": True,
    }


@app.get("/api/assets", include_in_schema=False)
@app.get("/api/jobs", include_in_schema=False)
@app.get("/api/masters", include_in_schema=False)
@app.get("/api/reviews", include_in_schema=False)
def legacy_empty_collections():
    return []


@app.get("/api/budget", include_in_schema=False)
def legacy_budget():
    return {
        "quota_source": "PROVIDER_ACCOUNT",
        "limit_micros": None,
        "held_micros": None,
        "spent_micros": None,
        "available_micros": None,
        "pools": [],
    }


@app.get("/api/learning", include_in_schema=False)
def legacy_learning():
    return {
        "rules": [], "evidence": [], "snapshots": [],
        "active_snapshot_id": None, "pending": 0, "failures": [],
    }


@app.get("/api/schedules", include_in_schema=False)
@app.get("/api/recipes", include_in_schema=False)
def legacy_empty_settings_collections():
    return []


@app.get("/api/connections", include_in_schema=False)
def legacy_connections():
    return {"items": [], "inactive": [], "templates": [], "protocols": {}}


@app.get("/api/ai-connections", include_in_schema=False)
def legacy_ai_connections():
    return {"items": []}


@app.post("/api/text-image/tasks", status_code=201)
def create_text_image_task(data: TextImageTaskRequest):
    prompts = [prompt.strip() for prompt in data.prompts]
    if any(not prompt for prompt in prompts):
        raise WorkflowError("PROMPT_REQUIRED", "每一条图片要求都不能为空", 422)
    if any(len(prompt) > 2000 for prompt in prompts):
        raise WorkflowError("PROMPT_TOO_LONG", "每一条图片要求不能超过 2000 字", 422)
    preference_prompt = _active_preference_prompt(data.use_preferences)
    task_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    state = {
        "session_id": task_id,
        "workflow": "text-to-image",
        "purpose": data.purpose,
        "status": "QUEUED",
        "items": [
            {
                "index": index,
                "prompt": prompt,
                "status": "QUEUED",
                "url": None,
                "sha256": None,
                "size_bytes": None,
                "usage": {},
                "error": None,
                "started_at": None,
                "completed_at": None,
            }
            for index, prompt in enumerate(prompts)
        ],
        "model_settings": {
            "model": TEXT_IMAGE_MODEL,
            "quality": TEXT_IMAGE_QUALITY,
            "size": TEXT_IMAGE_SIZE,
        },
        "preference_prompt": preference_prompt,
        "reference_image": None,
        "reference_images": [],
        "product_reference_images": [],
        "example_reference_images": [],
        "created_at": now,
        "updated_at": now,
    }
    create_session(task_id, token, state)
    return _text_image_response(state, token=token)


@app.post("/api/text-image/tasks/{task_id}/reference")
async def upload_text_image_reference(task_id: str, image: UploadFile = File(...),
                                      x_session_token: str | None = Header(default=None)):
    return await _upload_text_image_references(task_id, [image], [], x_session_token)


@app.post("/api/text-image/tasks/{task_id}/references")
async def upload_text_image_references(task_id: str,
                                       images: list[UploadFile] | None = File(default=None),
                                       product_images: list[UploadFile] | None = File(default=None),
                                       example_images: list[UploadFile] | None = File(default=None),
                                       x_session_token: str | None = Header(default=None)):
    return await _upload_text_image_references(
        task_id, product_images or images or [], example_images or [], x_session_token,
    )


async def _upload_text_image_references(task_id: str, product_images: list[UploadFile],
                                        example_images: list[UploadFile],
                                        x_session_token: str | None) -> dict:
    state, version = _load_text_image_task(task_id, x_session_token)
    if state["status"] != "QUEUED" or any(item["status"] != "QUEUED" for item in state["items"]):
        raise WorkflowError("REFERENCE_LOCKED", "图片开始生成后不能更换参考图", 409)
    if not product_images and not example_images:
        raise WorkflowError("REFERENCE_IMAGE_MISSING", "请至少上传一张参考图", 422)
    product_references, example_references = _text_image_reference_groups(state)
    if len(product_references) + len(product_images) > MAX_REFERENCE_IMAGES:
        raise WorkflowError("TOO_MANY_PRODUCT_REFERENCES", f"产品图片最多上传 {MAX_REFERENCE_IMAGES} 张", 422)
    if len(example_references) + len(example_images) > MAX_REFERENCE_IMAGES:
        raise WorkflowError("TOO_MANY_EXAMPLE_REFERENCES", f"生成样例图片最多上传 {MAX_REFERENCE_IMAGES} 张", 422)

    normalized_images = []
    for kind, images in (("product", product_images), ("example", example_images)):
        for image in images:
            raw = await image.read(MAX_REFERENCE_UPLOAD_BYTES + 1)
            normalized, metadata = normalize_image(raw, image.content_type)
            normalized_images.append((kind, image, normalized, metadata))

    blobs = PublicBlobStore()
    for kind, image, normalized, metadata in normalized_images:
        references = product_references if kind == "product" else example_references
        index = len(references) + 1
        url = blobs.put(
            f"text-image/{task_id}/references/{kind}/{index:02d}.png",
            normalized,
            "image/png",
        )
        references.append({
            "url": url,
            "filename": (image.filename or f"reference-{index}.png")[:255],
            **metadata,
        })
    references = product_references + example_references
    state["product_reference_images"] = product_references
    state["example_reference_images"] = example_references
    state["reference_images"] = references
    state["reference_image"] = references[0] if references else None
    _save(state, version)
    return _text_image_response(state)


@app.get("/api/text-image/tasks/{task_id}")
def read_text_image_task(task_id: str, x_session_token: str | None = Header(default=None)):
    state, _ = _load_text_image_task(task_id, x_session_token)
    return _text_image_response(state)


@app.get("/api/text-image/tasks/{task_id}/items/{item_index}/download/{file_type}")
def download_text_image_item(
    task_id: str,
    item_index: int,
    file_type: Literal["png", "svg", "dxf"],
    x_session_token: str | None = Header(default=None),
):
    return _download_text_image_item(task_id, item_index, file_type, x_session_token)


@app.post("/api/text-image/tasks/{task_id}/items/{item_index}/download/{file_type}")
def download_text_image_item_native(
    task_id: str,
    item_index: int,
    file_type: Literal["png", "svg", "dxf"],
    session_token: str = Form(...),
):
    """Serve a browser-native download without exposing the task token in the URL."""
    return _download_text_image_item(task_id, item_index, file_type, session_token)


def _download_text_image_item(
    task_id: str,
    item_index: int,
    file_type: Literal["png", "svg", "dxf"],
    session_token: str | None,
):
    state, version = _load_text_image_task(task_id, session_token)
    if not 0 <= item_index < len(state["items"]):
        raise WorkflowError("IMAGE_ITEM_NOT_FOUND", "图片任务不存在", 404)
    item = state["items"][item_index]
    if item.get("status") != "SUCCEEDED":
        raise WorkflowError("IMAGE_NOT_READY", "图片尚未生成完成", 409)
    source_url = item.get("url")
    if not source_url:
        raise WorkflowError("IMAGE_FILE_MISSING", "PNG 文件不存在", 404)
    if file_type == "png":
        payload = fetch_bytes(source_url, 30_000_000)
    elif file_type == "svg":
        svg_url = item.get("svg_url")
        if svg_url and item.get("svg_trace_version") == COLOR_SVG_TRACE_VERSION:
            payload = fetch_bytes(svg_url, 30_000_000)
        else:
            # Upgrade every legacy colour SVG on its first subsequent download.
            # The browser uses a native attachment response, so this one-time
            # rebuild does not pass a large SVG through a JavaScript Blob.
            payload = _image_svg(
                fetch_bytes(source_url, 30_000_000),
                (state.get("model_settings") or {}).get("size", TEXT_IMAGE_SIZE),
            )
            svg_url = PublicBlobStore().put(
                f"text-image/{task_id}/{item_index + 1}-{COLOR_SVG_TRACE_VERSION}.svg",
                payload,
                "image/svg+xml",
            )
            item["svg_url"] = svg_url
            item["svg_trace_version"] = COLOR_SVG_TRACE_VERSION
            _save(state, version)
    else:
        payload = _image_dxf(fetch_bytes(source_url, 30_000_000))
    filename = f"lingjie-image-{item_index + 1}.{file_type}"
    media_type = {
        "png": "image/png", "svg": "image/svg+xml", "dxf": "application/dxf",
    }[file_type]
    return Response(
        content=payload,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/text-image/tasks/{task_id}/items/{item_index}/generate")
def generate_text_image_item(task_id: str, item_index: int, request: Request,
                             x_session_token: str | None = Header(default=None)):
    state, version = _load_text_image_task(task_id, x_session_token)
    if not 0 <= item_index < len(state["items"]):
        raise WorkflowError("IMAGE_ITEM_NOT_FOUND", "图片任务不存在", 404)
    item = state["items"][item_index]
    if item["status"] == "SUCCEEDED":
        return _text_image_response(state)
    if item["status"] == "GENERATING":
        raise WorkflowError("IMAGE_ALREADY_GENERATING", "这张图片正在生成，请勿重复提交", 409)

    item["status"] = "GENERATING"
    item["error"] = None
    item["started_at"] = int(time.time())
    state["status"] = "GENERATING"
    version = _save(state, version)
    try:
        settings = state["model_settings"]
        generation_prompt = _apply_personal_preferences(
            item["prompt"], state.get("preference_prompt", ""),
        )
        if state.get("purpose") == "visual_studio":
            generation_prompt += (
                "\n输出约束：只生成当前这一个场景的一张完整独立图片；"
                "不得拼接、分屏、网格排版或在同一张图中展示多个场景。"
            )
        product_references, example_references = _text_image_reference_groups(state)
        references = product_references + example_references
        if references:
            reference_bytes = [
                fetch_bytes(reference["url"], 20_000_000)
                for reference in references[:MAX_REFERENCE_IMAGES]
            ]
            generated, usage = _metered_provider_call(
                _account_user(request), "text_to_image", settings["model"], "生成图片",
                lambda: generate_view(
                    reference_bytes,
                    _text_image_edit_prompt(generation_prompt, len(product_references), len(example_references)),
                    settings["model"], settings["quality"], settings["size"],
                ),
            )
        else:
            generated, usage = _metered_provider_call(
                _account_user(request), "text_to_image", settings["model"], "生成图片",
                lambda: generate_image(
                    generation_prompt, settings["model"], settings["quality"], settings["size"],
                ),
            )
        url = PublicBlobStore().put(
            f"text-image/{task_id}/{item_index + 1}.png",
            generated,
            "image/png",
        )
        svg = _image_svg(generated, settings["size"])
        svg_url = PublicBlobStore().put(
            f"text-image/{task_id}/{item_index + 1}-{COLOR_SVG_TRACE_VERSION}.svg",
            svg,
            "image/svg+xml",
        )
        state, version = _load_text_image_task(task_id, x_session_token)
        item = state["items"][item_index]
        item.update({
            "status": "SUCCEEDED",
            "url": url,
            "svg_url": svg_url,
            "svg_trace_version": COLOR_SVG_TRACE_VERSION,
            "sha256": hashlib.sha256(generated).hexdigest(),
            "size_bytes": len(generated),
            "usage": usage,
            "error": None,
            "completed_at": int(time.time()),
        })
        state["status"] = _text_image_status(state["items"])
        _save(state, version)
        return _text_image_response(state)
    except Exception as exc:
        try:
            state, version = _load_text_image_task(task_id, x_session_token)
            item = state["items"][item_index]
            item["status"] = "FAILED"
            item["error"] = {
                "code": getattr(exc, "code", "IMAGE_GENERATION_FAILED"),
                "message": str(exc)[:500] or "图片生成失败",
            }
            state["status"] = _text_image_status(state["items"])
            _save(state, version)
        except StoreError:
            pass
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("IMAGE_GENERATION_FAILED", "图片生成发生意外错误", 502) from exc


@app.post("/api/animal-cutout/tasks", status_code=201)
def create_animal_cutout_task(
    image: UploadFile = File(...),
    prompt: str = Form("", max_length=4000),
    generation_count: int = Form(3, ge=1, le=5),
    use_preferences: bool = Form(True),
):
    normalized, image_info = normalize_image(image.file.read(), image.content_type)
    preference_prompt = _active_preference_prompt(use_preferences)
    generation_prompt = _apply_personal_preferences(
        prompt.strip() or ANIMAL_CUTOUT_PROMPT, preference_prompt,
    )
    task_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    source_url = PublicBlobStore().put(
        f"animal-cutout/{task_id}/source.png", normalized, "image/png",
    )
    now = int(time.time())
    state = {
        "session_id": task_id,
        "workflow": "animal-photo-cutout",
        "status": "READY",
        "prompt": generation_prompt,
        "preference_prompt": preference_prompt,
        "source": {
            "url": source_url,
            "sha256": hashlib.sha256(normalized).hexdigest(),
            "image_info": image_info,
        },
        "result": None,
        "original_result": None,
        "generation_count": generation_count,
        "candidates": [],
        "selected_candidate_index": None,
        "connectivity": None,
        "repair_attempts": 0,
        "automatic_repair_attempts": 0,
        "repair_history": [],
        "operation": None,
        "last_error": None,
        "started_at": None,
        "model_settings": {
            "model": CUTOUT_GENERATION_MODEL,
            "quality": CUTOUT_GENERATION_QUALITY,
            "repair_model": CUTOUT_REPAIR_MODEL,
            "repair_quality": CUTOUT_REPAIR_QUALITY,
            "size": CUTOUT_IMAGE_SIZE,
        },
        "created_at": now,
        "updated_at": now,
    }
    create_session(task_id, token, state)
    return _animal_cutout_response(state, token=token)


@app.get("/api/animal-cutout/prompt-template")
def animal_cutout_prompt_template():
    return {"prompt": ANIMAL_CUTOUT_PROMPT}


@app.get("/api/animal-cutout/tasks/{task_id}")
def read_animal_cutout_task(task_id: str, x_session_token: str | None = Header(default=None)):
    state, _ = _load_animal_cutout_task(task_id, x_session_token)
    return _animal_cutout_response(state)


def _smooth_cutout_contour(contour: np.ndarray, supersample: int) -> np.ndarray:
    """Remove sub-pixel stair steps while keeping the traced outline bounded."""
    points = contour.reshape(-1, 2).astype(np.float64) / supersample
    if len(points) < 8:
        return points

    # The contour is sampled at almost uniform pixel steps.  A short circular
    # Gaussian removes raster staircase reversals without the corner cutting
    # and shrinkage caused by repeated polygon subdivision.
    sigma = 0.65
    radius = 2
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    weights = np.exp(-(offsets ** 2) / (2.0 * sigma ** 2))
    weights /= weights.sum()
    smoothed = sum(
        weight * np.roll(points, int(offset), axis=0)
        for offset, weight in zip(offsets, weights)
    )

    perimeter = cv2.arcLength(smoothed.astype(np.float32).reshape(-1, 1, 2), True)
    epsilon = max(0.12, perimeter * 0.00012)
    simplified = cv2.approxPolyDP(
        smoothed.astype(np.float32).reshape(-1, 1, 2), epsilon, True,
    ).reshape(-1, 2)

    # Keep DXF files practical for large generated images.  Raising epsilon is
    # deterministic and only applies when the first smooth trace is excessive.
    while len(simplified) > 4000:
        epsilon *= 1.35
        simplified = cv2.approxPolyDP(
            smoothed.astype(np.float32).reshape(-1, 1, 2), epsilon, True,
        ).reshape(-1, 2)
    return simplified.astype(np.float64)


def _trace_cutout_contours(image_bytes: bytes) -> tuple[int, int, list[np.ndarray]]:
    """Return one shared, smoothed contour set for cutout SVG and DXF exports.

    Every boundary is retained: the outside edge of the black material and the
    edges of white openings inside it.  Exporters must not fall back to
    ``RETR_EXTERNAL`` here, because doing so fills the openings that make the
    design a stencil.
    """
    with Image.open(io.BytesIO(image_bytes)) as source:
        gray = np.asarray(source.convert("L"))
    mask = np.where(gray < 128, 255, 0).astype(np.uint8)
    supersample = 4
    antialiased = cv2.resize(
        cv2.GaussianBlur(mask, (0, 0), 0.55),
        None,
        fx=supersample,
        fy=supersample,
        interpolation=cv2.INTER_CUBIC,
    )
    traced = np.where(antialiased >= 128, 255, 0).astype(np.uint8)
    contours, _ = cv2.findContours(traced, cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
    height, width = mask.shape
    smoothed_contours = []
    for contour in contours:
        if abs(cv2.contourArea(contour)) / (supersample ** 2) < 4:
            continue
        points = _smooth_cutout_contour(contour, supersample)
        if len(points) >= 3:
            smoothed_contours.append(points)
    smoothed_contours.sort(
        key=lambda points: abs(cv2.contourArea(points.astype(np.float32))),
        reverse=True,
    )
    if not smoothed_contours:
        raise WorkflowError("CUTOUT_VECTOR_EMPTY", "当前结果没有可导出的黑色轮廓", 409)
    return width, height, smoothed_contours


def _cutout_svg_path(points: np.ndarray) -> str:
    def number(value: float) -> str:
        return f"{value:.3f}".rstrip("0").rstrip(".")

    commands = [f"M{number(points[0][0])} {number(points[0][1])}"]
    commands.extend(f"L{number(x)} {number(y)}" for x, y in points[1:])
    commands.append("Z")
    return "".join(commands)


def _cutout_svg(image_bytes: bytes) -> bytes:
    """Export black retained material with transparent, even-odd cut openings."""
    width, height, contours = _trace_cutout_contours(image_bytes)
    millimetre_scale = 100.0 / max(width, height)
    path_data = "".join(_cutout_svg_path(contour) for contour in contours)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" version="1.1" '
        f'width="{width * millimetre_scale:.4f}mm" '
        f'height="{height * millimetre_scale:.4f}mm" '
        f'viewBox="0 0 {width} {height}">\n'
        '  <title>Black material cutout with transparent openings</title>\n'
        '  <desc>Black is retained material. Transparent areas are through-cut openings.</desc>\n'
        f'  <path id="cutout" d="{path_data}" fill="#000000" stroke="none" '
        'fill-rule="evenodd" clip-rule="evenodd"/>\n'
        '</svg>\n'
    ).encode("utf-8")


def _cutout_dxf(image_bytes: bytes) -> bytes:
    """Export the same outer and inner boundaries as closed AutoCAD R12 paths."""
    width, height, contours = _trace_cutout_contours(image_bytes)
    scale = 100.0 / max(width, height)
    entities: list[str] = []
    next_handle = 0x100

    def new_handle() -> str:
        nonlocal next_handle
        handle = f"{next_handle:X}"
        next_handle += 1
        return handle

    for points in contours:
        vertices = "".join(
            f"0\nVERTEX\n5\n{new_handle()}\n8\nCUT\n"
            f"10\n{x * scale:.4f}\n20\n{(height - y) * scale:.4f}\n30\n0.0000\n70\n0\n"
            for x, y in points
        )
        polyline_handle = new_handle()
        seqend_handle = new_handle()
        entities.append(
            f"0\nPOLYLINE\n5\n{polyline_handle}\n8\nCUT\n66\n1\n"
            "10\n0.0000\n20\n0.0000\n30\n0.0000\n70\n1\n"
            f"{vertices}"
            f"0\nSEQEND\n5\n{seqend_handle}\n8\nCUT\n"
        )
    document = (
        "0\nSECTION\n2\nHEADER\n"
        "9\n$ACADVER\n1\nAC1009\n"
        "9\n$MEASUREMENT\n70\n1\n"
        f"9\n$HANDSEED\n5\n{next_handle:X}\n"
        "0\nENDSEC\n"
        "0\nSECTION\n2\nTABLES\n"
        "0\nTABLE\n2\nLTYPE\n70\n1\n"
        "0\nLTYPE\n2\nCONTINUOUS\n70\n64\n3\nSolid line\n72\n65\n73\n0\n40\n0.0\n"
        "0\nENDTAB\n"
        "0\nTABLE\n2\nLAYER\n70\n1\n"
        "0\nLAYER\n2\nCUT\n70\n0\n62\n7\n6\nCONTINUOUS\n"
        "0\nENDTAB\n0\nENDSEC\n"
        "0\nSECTION\n2\nBLOCKS\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n"
        + "".join(entities)
        + "0\nENDSEC\n0\nEOF\n"
    )
    return document.replace("\n", "\r\n").encode("ascii")


@app.get("/api/animal-cutout/tasks/{task_id}/svg")
def download_animal_cutout_svg(
    task_id: str,
    x_session_token: str | None = Header(default=None),
):
    state, _ = _load_animal_cutout_task(task_id, x_session_token)
    result = state.get("result") or {}
    if state.get("status") not in {"SUCCEEDED", "REVIEW_REQUIRED"} or not result.get("url"):
        raise WorkflowError("ANIMAL_CUTOUT_NOT_READY", "还没有可导出的最终结果", 409)
    svg = _cutout_svg(fetch_bytes(result["url"], 25_000_000))
    return Response(
        svg,
        media_type="image/svg+xml",
        headers={"Content-Disposition": f'attachment; filename="cutout-{task_id[:8]}.svg"'},
    )


@app.get("/api/animal-cutout/tasks/{task_id}/dxf")
def download_animal_cutout_dxf(
    task_id: str,
    x_session_token: str | None = Header(default=None),
):
    state, _ = _load_animal_cutout_task(task_id, x_session_token)
    result = state.get("result") or {}
    if state.get("status") not in {"SUCCEEDED", "REVIEW_REQUIRED"} or not result.get("url"):
        raise WorkflowError("ANIMAL_CUTOUT_NOT_READY", "还没有可导出的最终结果", 409)
    dxf = _cutout_dxf(fetch_bytes(result["url"], 25_000_000))
    return Response(
        dxf,
        media_type="application/dxf",
        headers={"Content-Disposition": f'attachment; filename="cutout-{task_id[:8]}.dxf"'},
    )


@app.post("/api/animal-cutout/tasks/{task_id}/generate")
def generate_animal_cutout_task(task_id: str, request: Request,
                                x_session_token: str | None = Header(default=None)):
    state, version = _load_animal_cutout_task(task_id, x_session_token)
    if state.get("candidates"):
        return _animal_cutout_response(state)
    if state["status"] == "GENERATING":
        raise WorkflowError("CUTOUT_ALREADY_GENERATING", "镂空剪影候选正在生成，请勿重复提交", 409)
    state["status"] = "GENERATING"
    state["operation"] = "generate"
    state["started_at"] = int(time.time())
    state["last_error"] = None
    version = _save(state, version)
    account = _account_user(request)
    try:
        source = fetch_bytes(state["source"]["url"], 20_000_000)
        settings = state["model_settings"]
        generation_count = int(state.get("generation_count", 1))

        def generate_candidate(index: int) -> dict:
            generated, usage = _metered_provider_call(
                account, "animal_cutout", settings["model"], "生成剪影候选",
                lambda: generate_view(
                    [source],
                    state["prompt"],
                    settings["model"],
                    settings["quality"],
                    settings["size"],
                ),
            )
            candidate_url = PublicBlobStore().put(
                f"animal-cutout/{task_id}/candidate-{index + 1}.png",
                generated,
                "image/png",
            )
            return {
                "index": index,
                "url": candidate_url,
                "sha256": hashlib.sha256(generated).hexdigest(),
                "size_bytes": len(generated),
                "usage": usage,
            }

        candidates: list[dict] = []
        failures: list[dict] = []
        quota_errors: list[UsageLimitError] = []
        with ThreadPoolExecutor(max_workers=min(generation_count, 3)) as executor:
            futures = {
                executor.submit(generate_candidate, index): index
                for index in range(generation_count)
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    candidates.append(future.result())
                except Exception as exc:
                    if isinstance(exc, UsageLimitError):
                        quota_errors.append(exc)
                    failures.append({
                        "index": index,
                        "code": getattr(exc, "code", "CUTOUT_CANDIDATE_FAILED"),
                        "message": str(exc)[:300] or "候选图生成失败",
                    })
        candidates.sort(key=lambda item: item["index"])
        if not candidates:
            if quota_errors:
                raise quota_errors[0]
            first_error = failures[0] if failures else {"message": "候选图生成失败"}
            raise WorkflowError("CUTOUT_CANDIDATES_FAILED", first_error["message"], 502)

        state, version = _load_animal_cutout_task(task_id, x_session_token)
        state["status"] = "CANDIDATES_READY"
        state["candidates"] = candidates
        state["candidate_failures"] = failures
        state["selected_candidate_index"] = None
        state["result"] = None
        state["original_result"] = None
        state["connectivity"] = None
        state["repair_attempts"] = 0
        state["automatic_repair_attempts"] = 0
        state["repair_history"] = []
        state["operation"] = None
        state["last_error"] = ({
            "code": "CUTOUT_CANDIDATES_PARTIAL",
            "message": f"{len(failures)} 张候选生成失败，其余候选仍可选择。",
        } if failures else None)
        state["completed_at"] = int(time.time())
        _save(state, version)
        return _animal_cutout_response(state)
    except Exception as exc:
        try:
            state, version = _load_animal_cutout_task(task_id, x_session_token)
            state["status"] = "FAILED"
            state["operation"] = None
            state["last_error"] = {
                "code": getattr(exc, "code", "CUTOUT_GENERATION_FAILED"),
                "message": str(exc)[:500] or "镂空剪影候选生成失败",
            }
            _save(state, version)
        except StoreError:
            pass
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("CUTOUT_GENERATION_FAILED", "镂空剪影候选生成发生意外错误", 502) from exc


@app.post("/api/animal-cutout/tasks/{task_id}/select")
def select_cutout_candidate(
    task_id: str,
    data: CutoutCandidateSelectRequest,
    x_session_token: str | None = Header(default=None),
):
    state, version = _load_animal_cutout_task(task_id, x_session_token)
    if state["status"] == "GENERATING":
        raise WorkflowError("CUTOUT_ALREADY_GENERATING", "当前任务正在处理，请稍后再选择", 409)
    candidate = next(
        (item for item in state.get("candidates", []) if int(item.get("index", -1)) == data.candidate_index),
        None,
    )
    if not candidate:
        raise WorkflowError("CUTOUT_CANDIDATE_NOT_FOUND", "所选候选图不存在", 404)

    state["status"] = "GENERATING"
    state["operation"] = "select"
    state["started_at"] = int(time.time())
    state["last_error"] = None
    version = _save(state, version)
    try:
        selected = fetch_bytes(candidate["url"], 25_000_000)
        connectivity = _inspect_and_store_cutout(
            task_id,
            selected,
            f"candidate-{data.candidate_index + 1}-selected",
        )
        result = _cutout_result(
            selected,
            candidate["url"],
            candidate.get("usage", {}),
            connectivity,
            revision=0,
        )
        state, version = _load_animal_cutout_task(task_id, x_session_token)
        state["selected_candidate_index"] = data.candidate_index
        state["result"] = result
        state["original_result"] = result
        state["connectivity"] = connectivity
        state["repair_attempts"] = 0
        state["automatic_repair_attempts"] = 0
        state["repair_history"] = []
        state["status"] = _cutout_status(connectivity, 0)
        state["operation"] = None
        state["last_error"] = None
        state["completed_at"] = int(time.time())
        _save(state, version)
        return _animal_cutout_response(state)
    except Exception as exc:
        try:
            state, version = _load_animal_cutout_task(task_id, x_session_token)
            state["status"] = "CANDIDATES_READY"
            state["operation"] = None
            state["last_error"] = {
                "code": getattr(exc, "code", "CUTOUT_SELECTION_FAILED"),
                "message": str(exc)[:500] or "候选图检测失败",
            }
            _save(state, version)
        except StoreError:
            pass
        if isinstance(exc, (WorkflowError, StoreError)):
            raise
        raise WorkflowError("CUTOUT_SELECTION_FAILED", "候选图检测发生意外错误", 502) from exc


@app.post("/api/animal-cutout/tasks/{task_id}/repair")
def repair_animal_cutout_task(
    task_id: str,
    data: AnimalCutoutRepairRequest,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    state, version = _load_animal_cutout_task(task_id, x_session_token)
    if state["status"] == "GENERATING":
        raise WorkflowError("ANIMAL_CUTOUT_ALREADY_GENERATING", "镂空剪影正在处理，请勿重复提交", 409)
    result = state.get("result")
    connectivity = state.get("connectivity") or (result or {}).get("connectivity")
    if not result or not connectivity:
        raise WorkflowError("ANIMAL_CUTOUT_NOT_READY", "还没有可修复的黑白镂空图", 409)
    if connectivity.get("passed"):
        return _animal_cutout_response(state)
    if connectivity.get("island_count", 0) <= 0:
        raise WorkflowError("ANIMAL_CUTOUT_NOT_REPAIRABLE", "当前结果没有可自动修复的孤岛，请人工处理", 409)

    automatic_attempts = int(state.get("automatic_repair_attempts", 0))
    if data.automatic and automatic_attempts >= MAX_AUTOMATIC_CUTOUT_REPAIRS:
        state["status"] = "REVIEW_REQUIRED"
        version = _save(state, version)
        return _animal_cutout_response(state)

    attempt = int(state.get("repair_attempts", 0)) + 1
    if data.automatic:
        automatic_attempts += 1
    state["status"] = "GENERATING"
    state["operation"] = "repair"
    state["repair_attempts"] = attempt
    state["automatic_repair_attempts"] = automatic_attempts
    state["started_at"] = int(time.time())
    state["last_error"] = None
    version = _save(state, version)

    repair_prompt = ""
    try:
        current = fetch_bytes(result["url"], 25_000_000)
        # Always rebuild the guide so older tasks also use the current
        # blue-subject/red-issue diagnostic convention.
        repair_connectivity, _ = analyze_connectivity(current)
        repair_mask = create_repair_mask(current)
        mask_url = PublicBlobStore().put(
            f"animal-cutout/{task_id}/repair-{attempt}-mask.png",
            repair_mask,
            "image/png",
        )
        settings = state["model_settings"]
        repair_model = settings.get("repair_model", CUTOUT_REPAIR_MODEL)
        repair_quality = settings.get("repair_quality", CUTOUT_REPAIR_QUALITY)
        repair_prompt = _cutout_repair_prompt(repair_connectivity)
        repaired, usage = _metered_provider_call(
            _account_user(request), "animal_cutout", repair_model, "修复剪影",
            lambda: generate_view(
                [current],
                repair_prompt,
                repair_model,
                repair_quality,
                settings["size"],
                repair_mask,
            ),
        )
        ai_repaired_url = PublicBlobStore().put(
            f"animal-cutout/{task_id}/repair-{attempt}-ai.png", repaired, "image/png",
        )
        repaired_connectivity, _ = analyze_connectivity(repaired)
        repaired_url = PublicBlobStore().put(
            f"animal-cutout/{task_id}/repair-{attempt}.png", repaired, "image/png",
        )
        repaired_connectivity = _inspect_and_store_cutout(task_id, repaired, f"repair-{attempt}")
        repaired_result = _cutout_result(
            repaired, repaired_url, usage, repaired_connectivity, revision=attempt,
        )

        state, version = _load_animal_cutout_task(task_id, x_session_token)
        state["result"] = repaired_result
        state["connectivity"] = repaired_connectivity
        state.setdefault("repair_history", []).append({
            "attempt": attempt,
            "automatic": data.automatic,
            "status": "COMPLETED",
            "prompt": repair_prompt,
            "model": repair_model,
            "quality": repair_quality,
            "input_url": result["url"],
            "mask_url": mask_url,
            "ai_result_url": ai_repaired_url,
            "url": repaired_url,
            "result": repaired_result,
            "connectivity": repaired_connectivity,
            "usage": usage,
            "completed_at": int(time.time()),
        })
        state["status"] = (
            _cutout_status(repaired_connectivity, automatic_attempts)
            if data.automatic else
            ("SUCCEEDED" if repaired_connectivity.get("passed") else "REVIEW_REQUIRED")
        )
        state["operation"] = None
        state["last_error"] = None
        state["completed_at"] = int(time.time())
        _save(state, version)
        return _animal_cutout_response(state)
    except Exception as exc:
        try:
            state, version = _load_animal_cutout_task(task_id, x_session_token)
            error = {
                "code": getattr(exc, "code", "ANIMAL_REPAIR_FAILED"),
                "message": (str(exc)[:500] or "AI 修复失败") + "；已保留修复前结果。",
            }
            state["status"] = "REVIEW_REQUIRED"
            state["operation"] = None
            state["last_error"] = error
            state.setdefault("repair_history", []).append({
                "attempt": attempt,
                "automatic": data.automatic,
                "status": "FAILED",
                "prompt": repair_prompt or ANIMAL_CUTOUT_REPAIR_PROMPT,
                "error": error,
                "completed_at": int(time.time()),
            })
            _save(state, version)
        except StoreError:
            pass
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("ANIMAL_REPAIR_FAILED", "AI 修复发生意外错误", 502) from exc


@app.post("/api/animal-cutout/tasks/{task_id}/restore-original")
def restore_original_animal_cutout(
    task_id: str,
    x_session_token: str | None = Header(default=None),
):
    state, version = _load_animal_cutout_task(task_id, x_session_token)
    if state["status"] == "GENERATING":
        raise WorkflowError("ANIMAL_CUTOUT_ALREADY_GENERATING", "镂空剪影正在处理，请稍后再恢复", 409)
    original = state.get("original_result")
    if not original:
        raise WorkflowError("ORIGINAL_RESULT_NOT_FOUND", "原始生成图不可用", 404)
    connectivity = original.get("connectivity")
    state["result"] = original
    state["connectivity"] = connectivity
    state["status"] = "SUCCEEDED" if connectivity and connectivity.get("passed") else "REVIEW_REQUIRED"
    state["operation"] = None
    state["last_error"] = None
    state["completed_at"] = int(time.time())
    _save(state, version)
    return _animal_cutout_response(state)


@app.post("/api/sessions")
def new_session(
    image: UploadFile = File(...),
    prompt: str = Form("", max_length=4000),
    view_source: Literal["generated", "uploaded"] = Form("generated"),
    model_provider: Literal["hunyuan", "meshy"] | None = Form(None),
    use_preferences: bool = Form(True),
    initial_view: str = Form("front"),
):
    models = _model_settings(
        IMAGE3D_VISION_MODEL, IMAGE3D_VIEW_MODEL, IMAGE3D_VIEW_QUALITY, IMAGE3D_MODEL,
    )
    models["texture_model"] = IMAGE3D_MATERIAL_MODEL
    models["texture_quality"] = IMAGE3D_MATERIAL_QUALITY
    view_types = HUNYUAN_VIEW_TYPES if model_provider == "hunyuan" else AI_GENERATED_VIEWS
    if initial_view not in view_types:
        raise WorkflowError("INVALID_VIEW", f"当前模型不支持视角 {initial_view}", 422)
    normalized, image_info = normalize_image(image.file.read(), image.content_type)
    preference_prompt = _active_preference_prompt(use_preferences)
    base_prompt = prompt.strip()
    if view_source == "uploaded" and not base_prompt:
        base_prompt = "保持用户提交的各视图主体、结构、比例、材质和颜色一致"
    input_notes = _apply_personal_preferences(base_prompt, preference_prompt)
    user_prompt = input_notes

    session_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    reference_url = PublicBlobStore().put(
        f"image3d/{session_id}/reference/01-primary.png", normalized, "image/png",
    )
    reference = {
        "url": reference_url,
        "sha256": hashlib.sha256(normalized).hexdigest(),
        "role": "primary",
        "index": 1,
    }
    initial_views = {}
    if view_source == "uploaded":
        initial_views[initial_view] = {
            "url": reference_url,
            "sha256": hashlib.sha256(normalized).hexdigest(),
            "revision": 1,
            "prompt_revision": 1,
            "generated": False,
            "uploaded": True,
        }
    now = int(time.time())
    state = {
        "session_id": session_id,
        "status": "REFERENCES_READY" if view_source == "generated" else "VIEWS_REVIEW",
        "analysis": {},
        "input_notes": input_notes,
        "user_prompt": user_prompt,
        "effective_prompt": effective_prompt(user_prompt) if user_prompt else "",
        "prompt_revision": 1,
        "views_stale": True,
        "views": initial_views,
        "reference_image": reference,
        "reference_images": [reference],
        "texture_edits": [],
        "active_texture_image": None,
        "source_image": image_info,
        "description_confirmed_at": None,
        "confirmed_snapshot": None,
        "assembly_plan": None,
        "model_task": None,
        "hunyuan_task": None,
        "last_error": None,
        "model_settings": models,
        "view_source": view_source,
        "model_provider": model_provider,
        "view_mode": "faithful",
        "workflow": "image-to-3d",
        "preference_prompt": preference_prompt,
        "created_at": now,
        "updated_at": now,
    }
    create_session(session_id, token, state)
    return _response(state, token=token)


@app.post("/api/sessions/{session_id}/references")
def upload_reference(session_id: str, image: UploadFile = File(...),
                     x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state.get("view_source") != "generated":
        raise WorkflowError("GENERATED_MODE_REQUIRED", "手动四视图模式不使用补充参考图", 409)
    if state["status"] != "REFERENCES_READY":
        raise WorkflowError("INVALID_SESSION_STATE", "只能在 AI 分析前添加补充参考图", 409)
    references = state.setdefault("reference_images", [])
    if len(references) >= MAX_REFERENCE_IMAGES:
        raise WorkflowError("TOO_MANY_REFERENCES", f"最多上传 {MAX_REFERENCE_IMAGES} 张参考图", 422)
    normalized, image_info = normalize_image(image.file.read(), image.content_type)
    index = len(references) + 1
    url = PublicBlobStore().put(
        f"image3d/{session_id}/reference/{index:02d}-supplemental.png",
        normalized,
        "image/png",
    )
    references.append({
        "url": url,
        "sha256": hashlib.sha256(normalized).hexdigest(),
        "role": "supplemental",
        "index": index,
        "source_image": image_info,
    })
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/texture")
def edit_reference_texture(session_id: str, data: TextureEditRequest, request: Request,
                           x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    models = _session_model_settings(state)
    texture_model = models.get("texture_model", models["image_model"])
    texture_quality = models.get("texture_quality", models["image_quality"])
    if state.get("view_source") != "generated" or state["status"] != "REFERENCES_READY":
        raise WorkflowError("INVALID_SESSION_STATE", "只能在分析参考图前修改纹理", 409)
    source = state.get("active_texture_image") or state.get("reference_image")
    if not source or not source.get("url"):
        raise WorkflowError("REFERENCE_IMAGE_MISSING", "原始参考图不存在，请重新上传", 409)
    prompt = data.prompt.strip()
    instruction = (
        "请编辑输入图片，只根据下面要求修改主体的表面纹理、材质、颜色或图案。"
        "必须严格保持主体身份、几何形状、轮廓、比例、姿势、部件数量、摄像机视角、构图和背景不变。"
        "不得增删零件，不得改变结构，不得增加文字或水印。\n\n"
        f"纹理修改要求：\n{prompt}"
    )
    try:
        source_bytes = fetch_bytes(source["url"], 20_000_000)
        generated, usage = _metered_provider_call(
            _account_user(request), "image_to_3d", texture_model, "修改参考图纹理",
            lambda: generate_view(
                [source_bytes], instruction, texture_model, texture_quality,
            ),
        )
        revision = len(state.get("texture_edits") or []) + 1
        url = PublicBlobStore().put(
            f"image3d/{session_id}/texture/texture-r{revision}.png", generated, "image/png",
        )
    except Exception as exc:
        state["last_error"] = {
            "code": getattr(exc, "code", "TEXTURE_EDIT_FAILED"),
            "message": str(exc)[:500] or "纹理修改失败",
        }
        _save(state, version)
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("TEXTURE_EDIT_FAILED", "纹理修改发生意外错误", 502) from exc
    item = {
        "url": url,
        "sha256": hashlib.sha256(generated).hexdigest(),
        "revision": revision,
        "prompt": prompt,
        "created_at": int(time.time()),
        "usage": usage,
    }
    state.setdefault("texture_edits", []).append(item)
    state["active_texture_image"] = item
    state["analysis"] = {}
    state["description_confirmed_at"] = None
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/analyze")
def analyze_references(session_id: str, request: Request,
                       x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    models = _session_model_settings(state)
    if state.get("view_source") != "generated" or state["status"] != "REFERENCES_READY":
        raise WorkflowError("INVALID_SESSION_STATE", "当前状态不能分析参考图", 409)
    references = _effective_image3d_references(state)
    if len(references) < MIN_IMAGE3D_REFERENCE_IMAGES:
        raise WorkflowError("INSUFFICIENT_REFERENCE_IMAGES", "AI 生成四视图需至少上传 2 张参考图", 409)
    state["status"] = "ANALYZING_REFERENCES"
    state["last_error"] = None
    version = _save(state, version)
    try:
        images = [fetch_bytes(item["url"], 20_000_000) for item in references[:MAX_REFERENCE_IMAGES]]
        analysis, usage = _metered_provider_call(
            _account_user(request), "image_to_3d", models["vision_model"], "AI 分析参考图",
            lambda: analyze_images(
                images, state.get("input_notes", ""), models["vision_model"],
            ),
        )
    except Exception as exc:
        state["status"] = "REFERENCES_READY"
        state["last_error"] = {
            "code": getattr(exc, "code", "REFERENCE_ANALYSIS_FAILED"),
            "message": str(exc)[:500] or "参考图分析失败",
        }
        _save(state, version)
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("REFERENCE_ANALYSIS_FAILED", "参考图分析发生意外错误", 502) from exc
    user_prompt = _apply_personal_preferences(
        analysis.get("suggested_prompt_zh", "").strip(),
        state.get("preference_prompt", ""),
    )
    if not user_prompt:
        state["status"] = "REFERENCES_READY"
        state["last_error"] = {
            "code": "OPENAI_INVALID_RESPONSE",
            "message": "AI 没有返回可确认的图片描述",
        }
        _save(state, version)
        raise WorkflowError("OPENAI_INVALID_RESPONSE", state["last_error"]["message"], 502)
    state["analysis"] = analysis
    state["user_prompt"] = user_prompt
    state["effective_prompt"] = effective_prompt(user_prompt, state.get("view_mode", "faithful"))
    state["description_confirmed_at"] = None
    state["status"] = "PROMPT_REVIEW"
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/views/{view}/upload")
def upload_view(session_id: str, view: str, image: UploadFile = File(...),
                x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state.get("view_source") != "uploaded":
        raise WorkflowError("UPLOAD_MODE_REQUIRED", "当前会话使用 AI 生成四视图", 409)
    if state["status"] not in {
        "VIEWS_REVIEW", "VIEWS_CONFIRMED", "CONFIRMED", "ASSEMBLY_REVIEW",
        "ASSEMBLY_CONFIRMED", "FAILED",
    }:
        raise WorkflowError("INVALID_SESSION_STATE", "当前状态不能上传四视图", 409)
    if view not in _session_view_types(state):
        raise WorkflowError("INVALID_VIEW", "该视角不属于当前 3D 模型的上传组", 422)

    normalized, image_info = normalize_image(image.file.read(), image.content_type)
    previous = state["views"].get(view, {})
    revision = int(previous.get("revision", 0)) + 1
    url = PublicBlobStore().put(
        f"image3d/{session_id}/views/{view}-r{revision}.png",
        normalized,
        "image/png",
    )
    state["views"][view] = {
        "url": url,
        "sha256": hashlib.sha256(normalized).hexdigest(),
        "revision": revision,
        "prompt_revision": state["prompt_revision"],
        "generated": False,
        "uploaded": True,
        "source_image": image_info,
    }
    state["status"] = "VIEWS_REVIEW"
    state["views_stale"] = not _views_current(state)
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["model_task"] = None
    state["hunyuan_task"] = None
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str, x_session_token: str | None = Header(default=None)):
    state, _ = _load(session_id, x_session_token)
    return _response(state)


@app.get("/api/view-library/folders")
def get_view_library_folders():
    return {"folders": list_view_folders()}


@app.post("/api/view-library/folders")
def create_view_library_folder(
    data: ViewFolderCreateRequest,
    x_session_token: str | None = Header(default=None),
):
    state, _ = _load(data.session_id, x_session_token)
    name = data.name.strip()
    if not name:
        raise WorkflowError("INVALID_FOLDER_NAME", "请输入四视图文件夹名称", 422)
    if state["status"] in {"GENERATING_VIEWS", "REVIEWING_VIEWS"}:
        raise WorkflowError("VIEWS_BUSY", "四视图正在生成或检查，请完成后再保存", 409)
    views = state.get("views") or {}
    if any(view not in views or not views[view].get("url") for view in AI_GENERATED_VIEWS):
        raise WorkflowError("VIEWS_NOT_READY", "正、左、右、背四视图齐全后才能加入四视图库", 409)
    if not _views_current(state, AI_GENERATED_VIEWS):
        raise WorkflowError("VIEWS_NOT_READY", "正、左、右、背四视图与当前描述和造型模式不一致", 409)
    snapshot = {
        view: {
            "url": views[view]["url"],
            "sha256": views[view].get("sha256", ""),
            "revision": views[view].get("revision", 1),
        }
        for view in AI_GENERATED_VIEWS
    }
    return save_view_folder(name, snapshot)


@app.delete("/api/view-library/folders/{folder_id}")
def remove_view_library_folder(folder_id: str):
    if not re.fullmatch(r"[a-f0-9]{32}", folder_id) or not delete_view_folder(folder_id):
        raise HTTPException(status_code=404, detail="四视图文件夹不存在")
    return {"deleted": True}


def _color_draft_response(draft: dict) -> dict:
    return {
        "id": draft["id"],
        "folder_id": draft["folder_id"],
        "status": draft.get("status", "FRONT_READY"),
        "name": draft.get("name", "AI配色"),
        "analysis": draft.get("analysis", {}),
        "views": draft.get("views", {}),
    }


@app.post("/api/view-library/folders/{folder_id}/color-drafts/front")
def generate_color_front(folder_id: str, request: Request, data: ColorFrontRequest | None = None):
    folder = get_view_folder(folder_id)
    if not folder:
        raise HTTPException(status_code=404, detail="四视图文件夹不存在")
    models = _model_settings(
        IMAGE3D_VISION_MODEL, IMAGE3D_MATERIAL_MODEL, IMAGE3D_MATERIAL_QUALITY, IMAGE3D_MODEL,
    )
    source_images = [fetch_bytes(folder["views"][view]["url"], 20_000_000) for view in AI_GENERATED_VIEWS]
    account = _account_user(request)
    analysis, _ = _metered_provider_call(
        account, "image_to_3d", models["vision_model"], "AI分析四视图配色",
        lambda: analyze_coloring(source_images, models["vision_model"], {
            "name": data.previous_name,
            "palette": data.previous_palette,
        } if data and (data.previous_name or data.previous_palette) else None),
    )
    front_prompt = (
        "图片1是必须保持的原始正视图，其余图片只用于理解同一物体的部件与材质。"
        "只对图片1中物体进行上色和材质表现；严格保持原始几何、轮廓、尺寸比例、部件数量、摄像机视角、构图和背景。"
        "不得重新设计、增删部件、改变姿态、添加文字或水印。\n\n"
        f"配色要求：\n{analysis['coloring_prompt']}"
    )
    generated, usage = _metered_provider_call(
        account, "image_to_3d", models["image_model"], "生成配色正视图",
        lambda: generate_view(source_images, front_prompt, models["image_model"], models["image_quality"]),
    )
    draft_seed = uuid.uuid4().hex
    front_url = PublicBlobStore().put(
        f"image3d/color-drafts/{draft_seed}/front.png", generated, "image/png",
    )
    draft = save_color_draft(folder_id, {
        "status": "FRONT_READY",
        "name": analysis["scheme_name"],
        "analysis": analysis,
        "views": {"front": {"url": front_url, "sha256": hashlib.sha256(generated).hexdigest(), "usage": usage}},
    })
    return _color_draft_response(draft)


@app.post("/api/view-library/color-drafts/{draft_id}/complete")
def complete_color_draft(draft_id: str, request: Request):
    draft = load_color_draft(draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="配色草稿不存在")
    if draft.get("status") == "COMPLETE":
        return _color_draft_response(draft)
    folder = get_view_folder(draft["folder_id"])
    if not folder or not draft.get("views", {}).get("front", {}).get("url"):
        raise WorkflowError("COLOR_DRAFT_INCOMPLETE", "配色草稿缺少原始四视图或正视图", 409)
    models = _model_settings(
        IMAGE3D_VISION_MODEL, IMAGE3D_MATERIAL_MODEL, IMAGE3D_MATERIAL_QUALITY, IMAGE3D_MODEL,
    )
    colored_front = fetch_bytes(draft["views"]["front"]["url"], 20_000_000)
    account = _account_user(request)
    generated_views: dict[str, tuple[bytes, dict]] = {}
    failures: list[tuple[str, Exception]] = []

    def generate_matching_view(view: str):
        original_target = fetch_bytes(folder["views"][view]["url"], 20_000_000)
        prompt = (
            f"生成与图片1完全同一套配色的{VIEW_NAMES[view]}。"
            f"图片1是已确认的彩色正视图，是颜色、材质、光泽和部件对应的最高优先级参考；"
            f"图片2是必须严格保持几何、轮廓、部件数量、摄像机视角和构图的原始{VIEW_NAMES[view]}。"
            "将图片1的同一配色按真实部件连续关系准确迁移到图片2，包括转到侧面或背面的区域。"
            "不得创造新配色、改变主色比例、重新设计、增删部件、添加文字或水印。\n\n"
            f"已确认配色说明：\n{draft['analysis'].get('coloring_prompt', '')}"
        )
        return _metered_provider_call(
            account, "image_to_3d", models["image_model"], f"生成配色{VIEW_NAMES[view]}",
            lambda: generate_view([colored_front, original_target], prompt, models["image_model"], models["image_quality"]),
        )

    missing_views = [view for view in GENERATED_VIEWS if view not in draft.get("views", {})]
    with ThreadPoolExecutor(max_workers=max(1, len(missing_views))) as executor:
        futures = {executor.submit(generate_matching_view, view): view for view in missing_views}
        for future in as_completed(futures):
            view = futures[future]
            try:
                generated_views[view] = future.result()
            except Exception as exc:
                failures.append((view, exc))
    views = dict(draft["views"])
    blobs = PublicBlobStore()
    for view, (generated, usage) in generated_views.items():
        url = blobs.put(f"image3d/color-drafts/{draft_id}/{view}.png", generated, "image/png")
        views[view] = {"url": url, "sha256": hashlib.sha256(generated).hexdigest(), "usage": usage}
    status = "COMPLETE" if all(view in views for view in AI_GENERATED_VIEWS) else "PARTIAL"
    draft = update_color_draft(draft_id, {"status": status, "views": views})
    if failures:
        failed_names = "、".join(VIEW_NAMES[view] for view, _ in failures)
        first_error = failures[0][1]
        raise WorkflowError(
            getattr(first_error, "code", "COLOR_VIEW_GENERATION_FAILED"),
            f"{failed_names}生成失败；已完成的配色视图已保留，可再次点击继续生成。{str(first_error)[:240]}",
            first_error.status if isinstance(first_error, (WorkflowError, UsageLimitError)) else 502,
        )
    return _color_draft_response(draft)


@app.post("/api/view-library/color-drafts/{draft_id}/save")
def save_completed_color_draft(draft_id: str, data: ColorDraftSaveRequest):
    draft = load_color_draft(draft_id)
    if not draft:
        raise HTTPException(status_code=404, detail="配色草稿不存在")
    if draft.get("status") != "COMPLETE" or any(view not in draft.get("views", {}) for view in AI_GENERATED_VIEWS):
        raise WorkflowError("COLOR_DRAFT_INCOMPLETE", "请先生成完整配色四视图", 409)
    name = (data.name or draft.get("name") or "AI配色").strip()[:40]
    scheme = save_color_scheme(draft["folder_id"], name, draft["views"], draft.get("analysis", {}))
    update_color_draft(draft_id, {"status": "SAVED"})
    return scheme


@app.patch("/api/sessions/{session_id}/prompt")
def update_prompt(session_id: str, data: PromptUpdate,
                  x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state.get("view_source") != "generated":
        raise WorkflowError("GENERATED_MODE_REQUIRED", "手动上传四视图无需修改 AI 描述", 409)
    if state["status"] in {"REFERENCES_READY", "ANALYZING_REFERENCES", "GENERATING_VIEWS", "REVIEWING_VIEWS", "SUBMITTING_3D", "GENERATING_3D", "SUCCEEDED"}:
        raise WorkflowError("SESSION_LOCKED", "3D任务提交后不能修改提示词", 409)
    prompt = data.prompt.strip()
    if not prompt:
        raise WorkflowError("EMPTY_DESCRIPTION", "主体描述不能为空", 422)
    view_mode = data.view_mode or state.get("view_mode", "faithful")
    if prompt == state.get("user_prompt", "") and view_mode == state.get("view_mode", "faithful"):
        return _response(state)
    state["user_prompt"] = prompt
    state["view_mode"] = view_mode
    state["effective_prompt"] = effective_prompt(state["user_prompt"], view_mode)
    state["prompt_revision"] += 1
    state["views_stale"] = True
    state["view_review"] = None
    state["description_confirmed_at"] = None
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["model_task"] = None
    state["hunyuan_task"] = None
    state["last_error"] = None
    state["status"] = "PROMPT_REVIEW"
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/description/confirm")
def confirm_description(session_id: str, x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state.get("view_source") != "generated" or state["status"] != "PROMPT_REVIEW":
        raise WorkflowError("INVALID_SESSION_STATE", "请先上传参考图并完成 AI 分析", 409)
    if not state.get("user_prompt", "").strip():
        raise WorkflowError("EMPTY_DESCRIPTION", "AI 图片描述不能为空", 422)
    state["description_confirmed_at"] = int(time.time())
    state["status"] = "DESCRIPTION_CONFIRMED"
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/views")
def create_views(session_id: str, data: ViewGenerationRequest, request: Request,
                 x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    models = _session_view_model_settings(state)
    if state.get("view_source") != "generated":
        raise WorkflowError("GENERATED_MODE_REQUIRED", "当前会话使用手动上传视图", 409)
    if state["status"] not in {"DESCRIPTION_CONFIRMED", "VIEWS_REVIEW"}:
        raise WorkflowError("INVALID_SESSION_STATE", "当前状态不能生成多视图", 409)
    if not state.get("description_confirmed_at"):
        raise WorkflowError("DESCRIPTION_NOT_CONFIRMED", "请先确认 AI 对图片的描述", 409)
    view_types = _session_view_types(state)
    requested = list(dict.fromkeys(data.views if data.views is not None else view_types))
    if not requested or any(view not in view_types for view in requested):
        raise WorkflowError("INVALID_VIEW", "请只生成当前 3D 模型支持的视角", 422)
    requested = [view for view in view_types if view in requested]
    _remember_view_issues(state)
    corrections = {
        view: "；".join(state["views"].get(view, {}).get("retry_issues", []))[:300]
        for view in requested
    }
    state["model_settings"] = models
    state["status"] = "GENERATING_VIEWS"
    state["view_review"] = None
    state["views_stale"] = True
    for view in requested:
        if view in state["views"]:
            # A failed paid replacement must not leave its old image marked current.
            state["views"][view]["prompt_revision"] = 0
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["model_task"] = None
    state["hunyuan_task"] = None
    state["last_error"] = None
    version = _save(state, version)
    generated_views = {}
    failures: list[tuple[str, Exception]] = []
    started_at = time.monotonic()
    try:
        references = _effective_image3d_references(state)
        if not references:
            raise WorkflowError("REFERENCE_IMAGE_MISSING", "原始参考图不存在，请重新上传", 409)
        sources = [fetch_bytes(item["url"], 20_000_000) for item in references[:MAX_REFERENCE_IMAGES]]
        account = _account_user(request)
        blobs = PublicBlobStore()
        for view in requested[:1] if data.single_step else requested:
            # Leave room for a full 280s provider call plus storage within Vercel's
            # 300s limit. Browser clients explicitly request one step at a time.
            if generated_views and time.monotonic() - started_at > 10:
                break
            try:
                prior_views = _prior_generated_views(state, view)
                prior_images = [
                    generated_views[prior][0] if prior in generated_views
                    else fetch_bytes(state["views"][prior]["url"], 20_000_000)
                    for prior in prior_views
                ]
                generated, usage = _metered_provider_call(
                    account, "image_to_3d", models["image_model"], "生成四视图",
                    lambda: generate_view(
                        [*sources, *prior_images],
                        view_prompt(
                            state["user_prompt"], view, corrections[view],
                            source_view=(state.get("analysis") or {}).get("source_view", "UNKNOWN"),
                            reference_count=len(sources),
                            view_mode=state.get("view_mode", "faithful"),
                            prior_views=tuple(prior_views),
                        ),
                        models["image_model"], models["image_quality"],
                    ),
                )
                previous = state["views"].get(view, {})
                revision = int(previous.get("revision", 0)) + 1
                url = blobs.put(
                    f"image3d/{session_id}/views/{view}-r{revision}.png",
                    generated,
                    "image/png",
                )
                state["views"][view] = {
                    "url": url,
                    "sha256": hashlib.sha256(generated).hexdigest(),
                    "revision": revision,
                    "prompt_revision": state["prompt_revision"],
                    "view_mode": state.get("view_mode", "faithful"),
                    "generated": True,
                    "refinement_prompt": "",
                    "usage": usage,
                }
                version = _save(state, version)
                generated_views[view] = (generated, usage)
            except Exception as exc:
                failures.append((view, exc))
                break  # Do not propagate an incomplete chain to later angles.
    except Exception as exc:
        failures.append(("all", exc))

    state["views_stale"] = not _views_approved(state)
    state["status"] = "VIEWS_REVIEW"
    if failures:
        failed_names = "、".join(
            VIEW_NAMES.get(view, "视图") for view, _ in failures if view not in {"all", "storage"}
        )
        first_error = failures[0][1]
        message = str(first_error) if isinstance(
            first_error, (WorkflowError, StoreError, UsageLimitError),
        ) else "多视图生成发生意外错误"
        if failed_names:
            message = f"{failed_names}生成失败：{message}；已完成视图已保留，可继续补全未完成视角"
        state["last_error"] = {
            "code": getattr(first_error, "code", "VIEW_GENERATION_FAILED"),
            "message": message,
        }
    else:
        state["last_error"] = None
    _save(state, version)
    if failures:
        first_error = failures[0][1]
        if isinstance(first_error, UsageLimitError) and not generated_views:
            raise first_error
        raise WorkflowError(
            state["last_error"]["code"],
            state["last_error"]["message"],
            first_error.status if isinstance(first_error, (WorkflowError, UsageLimitError)) else 502,
        )
    return {**_response(state), "pending_views": [view for view in requested if view not in generated_views]}


@app.post("/api/sessions/{session_id}/views/review")
def check_views(session_id: str, request: Request,
                x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state.get("view_source") != "generated":
        raise WorkflowError("GENERATED_MODE_REQUIRED", "自行上传的四视图请人工核对", 409)
    if state["status"] not in {"VIEWS_REVIEW", "VIEWS_CONFIRMED", "CONFIRMED", "FAILED"} or not _views_current(state):
        raise WorkflowError("VIEWS_NOT_READY", "当前版本的四视图齐全后才能检查", 409)
    if current_review(state):
        return _response(state)  # Both accepted and rejected unchanged sets are cached.
    models = _session_model_settings(state)
    previous_status = state["status"]
    state["status"] = "REVIEWING_VIEWS"
    state["views_stale"] = not _views_current(state)
    state["last_error"] = None
    version = _save(state, version)
    try:
        view_types = _session_view_types(state)
        images = {view: fetch_bytes(state["views"][view]["url"], 20_000_000) for view in view_types}
        local_checks = local_view_checks(images)
        if local_checks["exact_duplicates"]:
            issues = {}
            for first, second in local_checks["exact_duplicates"]:
                issues.setdefault(second, []).append(f"与{VIEW_NAMES[first]}为相同图片，请改变相机到目标视角")
            review = {
                "status": "failed", "failed_views": list(issues),
                "views": {view: {"status": "failed" if view in issues else "pending",
                                 "issues": issues.get(view, [])} for view in view_types},
            }
            usage = {}  # Exact duplicates need no paid visual review.
        else:
            references = _effective_image3d_references(state)
            if not references:
                raise WorkflowError("REFERENCE_IMAGE_MISSING", "缺少原始参考图，无法检查主体一致性", 409)
            reference = fetch_bytes(references[0]["url"], 20_000_000)
            review, usage = _metered_provider_call(
                _account_user(request), "image_to_3d", models["vision_model"], "检查四视图",
                lambda: review_views(images, reference, models["vision_model"], local_checks,
                                     view_mode=state.get("view_mode", "faithful")),
            )
        state["view_review"] = {
            **review, "signature": review_signature(state), "local_checks": local_checks,
            "usage": usage, "checked_at": int(time.time()),
        }
        state["views_stale"] = not _views_approved(state)
    except Exception as exc:
        state["status"] = previous_status
        state["last_error"] = {
            "code": getattr(exc, "code", "VIEW_REVIEW_FAILED"),
            "message": "视角检查未完成，图片已保留；可继续确认并生成 3D，也可只重试检查。" + str(exc)[:300],
        }
        _save(state, version)
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("VIEW_REVIEW_FAILED", state["last_error"]["message"], 502) from exc
    state["status"] = previous_status
    _save(state, version)
    return _response(state)


@app.get("/api/sessions/{session_id}/views/{view}/edit-image")
def view_edit_image(session_id: str, view: str, revision: int,
                    x_session_token: str | None = Header(default=None)):
    state, _ = _load(session_id, x_session_token)
    item = state.get("views", {}).get(view)
    if view not in _session_view_types(state) or not item:
        raise WorkflowError("INVALID_VIEW", "视图不存在", 404)
    if item.get("revision") != revision:
        raise WorkflowError("VIEW_EDIT_STALE", "视图已更新，请重新打开局部修复", 409)
    # Same-origin, session-authenticated bytes avoid canvas CORS restrictions.
    return Response(fetch_bytes(item["url"], 20_000_000), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/sessions/{session_id}/views/{view}/refine")
def refine_view(session_id: str, view: str, data: ViewRefinementRequest, request: Request,
                x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    models = _session_view_model_settings(state)
    uploaded = state.get("view_source") == "uploaded"
    editable_statuses = {"VIEWS_REVIEW", "VIEWS_CONFIRMED", "CONFIRMED", "FAILED"} if data.mask_data_url is not None else {"VIEWS_REVIEW"}
    if state["status"] not in editable_statuses:
        raise WorkflowError("INVALID_SESSION_STATE", "只有待确认图片可以微调", 409)
    if (state.get("view_source") not in {"generated", "uploaded"} or view not in _session_view_types(state)
            or view not in state.get("views", {})):
        raise WorkflowError("INVALID_VIEW", "只能修改当前 3D 模型上传组中已存在的视图", 422)
    if uploaded and data.mask_data_url is None:
        raise WorkflowError("VIEW_MASK_REQUIRED", "自行上传的视图请使用提示词和涂抹选区进行局部修复", 422)
    if not data.prompt.strip():
        raise WorkflowError("EMPTY_REFINEMENT", "请输入需要修改的内容", 422)
    mask = None
    original = None
    edit_image = edit_mask = None
    previous_view = dict(state["views"][view])
    if data.mask_data_url is not None:
        if (data.source_revision != previous_view.get("revision")
                or not data.source_sha256 or data.source_sha256 != previous_view.get("sha256")
                or previous_view.get("prompt_revision") != state["prompt_revision"]
                or (not uploaded and previous_view.get("view_mode", "faithful") != state.get("view_mode", "faithful"))):
            raise WorkflowError("VIEW_EDIT_STALE", "视图或描述已更新，请重新打开当前图片的局部修复", 409)
        original = fetch_bytes(previous_view["url"], 20_000_000)
        mask = validate_view_mask(data.mask_data_url, original)
        edit_image, edit_mask = prepare_masked_view(original, mask)
    # Manual sessions may start with any angle and later replace it. Their
    # historical reference_image must not compete with the current edit target.
    uploaded_references = [] if uploaded else _effective_image3d_references(state)
    if not uploaded and not uploaded_references:
        raise WorkflowError("REFERENCE_IMAGE_MISSING", "原始参考图不存在，请重新上传", 409)
    revision = int(state["views"][view].get("revision", 0)) + 1
    _remember_view_issues(state)
    corrections = "；".join(state["views"][view].get("retry_issues", []))[:300]
    state["model_settings"] = models
    state["status"] = "GENERATING_VIEWS"
    state["view_review"] = None
    state["views_stale"] = True
    state["views"][view]["prompt_revision"] = 0
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["model_task"] = None
    state["hunyuan_task"] = None
    state["last_error"] = None
    version = _save(state, version)
    try:
        references = [fetch_bytes(item["url"], 20_000_000) for item in uploaded_references[:MAX_REFERENCE_IMAGES]]
        original_count = len(references)
        prior_views = [] if uploaded else _prior_generated_views(state, view)
        references.extend(fetch_bytes(state["views"][prior]["url"], 20_000_000) for prior in prior_views)
        if mask is not None:
            # The edit mask belongs to the FIRST image, never an original
            # reference or one of the other camera angles.
            references.insert(0, edit_image)
            prompt = masked_view_prompt(state["user_prompt"], view, data.prompt,
                                        original_count, prior_views, state.get("view_mode", "faithful"))
        else:
            references.append(fetch_bytes(state["views"][view]["url"], 20_000_000))
            prompt = view_prompt(
                state["user_prompt"], view, data.prompt + ("\n视角检查：" + corrections if corrections else ""),
                source_view=(state.get("analysis") or {}).get("source_view", "UNKNOWN"),
                reference_count=original_count, editing_current=True,
                view_mode=state.get("view_mode", "faithful"), prior_views=tuple(prior_views),
            )
        generated, usage = _metered_provider_call(
            _account_user(request), "image_to_3d", models["image_model"], "遮罩局部修复" if mask is not None else "微调视图",
            lambda: generate_view(
                references, prompt,
                models["image_model"], models["image_quality"],
                **({"mask": edit_mask} if mask is not None else {}),
            ),
        )
        if mask is not None:
            generated = composite_view_edit(original, generated, mask, padded=True)
        url = PublicBlobStore().put(
            f"image3d/{session_id}/views/{view}-r{revision}.png", generated, "image/png",
        )
    except Exception as exc:
        state["status"] = "VIEWS_REVIEW"
        if mask is not None:
            state["views"][view] = previous_view
            state["views_stale"] = not _views_approved(state)
        state["last_error"] = {"code": getattr(exc, "code", "VIEW_REFINEMENT_FAILED"),
                               "message": "微调未完成，原图片已保留。" + str(exc)[:300]}
        _save(state, version)
        if isinstance(exc, (WorkflowError, StoreError, UsageLimitError)):
            raise
        raise WorkflowError("VIEW_REFINEMENT_FAILED", state["last_error"]["message"], 502) from exc
    state["views"][view] = {
        "url": url,
        "sha256": hashlib.sha256(generated).hexdigest(),
        "revision": revision,
        "prompt_revision": state["prompt_revision"],
        "generated": True,
        "refinement_prompt": data.prompt.strip(),
        "refinement_kind": "masked" if mask is not None else "prompt",
        **({"uploaded": True} if uploaded else {}),
        "view_mode": state.get("view_mode", "faithful"),
        "usage": usage,
    }
    state["status"] = "VIEWS_REVIEW"
    state["views_stale"] = not _views_approved(state)
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/confirm")
def confirm_views(session_id: str, x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state["status"] != "VIEWS_REVIEW":
        raise WorkflowError("VIEWS_NOT_READY", "请在视图检查阶段确认要用于 3D 的图片", 409)
    _require_model_views(state)
    selected = _selected_model_views(state)
    state["views_stale"] = not _views_current(state)
    state["confirmed_snapshot"] = {
        "prompt_revision": state["prompt_revision"],
        "view_mode": state.get("view_mode", "faithful"),
        "user_prompt": state["user_prompt"],
        "views": {view: dict(state["views"][view]) for view in selected},
        "selected_views": selected,
        "confirmed_at": int(time.time()),
    }
    state["status"] = "VIEWS_CONFIRMED"
    state["assembly_plan"] = None
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.patch("/api/sessions/{session_id}/model-views")
def select_model_views(session_id: str, data: ModelViewSelection,
                       x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    if state["status"] not in {"VIEWS_REVIEW", "VIEWS_CONFIRMED", "CONFIRMED", "FAILED"}:
        raise WorkflowError("VIEWS_SELECTION_LOCKED", "当前任务正在处理或已经完成，不能更改提交视图", 409)
    if len(set(data.excluded_views)) != len(data.excluded_views):
        raise WorkflowError("INVALID_VIEW_SELECTION", "排除视图不能重复", 422)
    view_types = _session_view_types(state)
    if any(view not in view_types for view in data.excluded_views):
        raise WorkflowError("INVALID_VIEW_SELECTION", "排除视角不属于当前 3D 模型", 422)
    if len(data.excluded_views) >= len(view_types):
        raise WorkflowError("INVALID_VIEW_SELECTION", "至少保留一张视图参与 3D 生成", 422)
    excluded = [view for view in view_types if view in data.excluded_views]
    if excluded == state.get("excluded_3d_views", []):
        return _response(state)
    state["excluded_3d_views"] = excluded
    state["confirmed_snapshot"] = None
    state["assembly_plan"] = None
    state["model_task"] = None
    state["hunyuan_task"] = None
    state["status"] = "VIEWS_REVIEW"
    state["last_error"] = None
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/generate")
def generate_3d(session_id: str, data: Generate3DRequest, request: Request,
                x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    bound_provider = state.get("model_provider")
    if bound_provider and data.model_provider != bound_provider:
        raise WorkflowError(
            "MODEL_PROVIDER_MISMATCH",
            "当前任务的上传图片已与所选 3D 模型绑定，请新建任务后切换模型",
            409,
        )
    if state["status"] not in {"VIEWS_CONFIRMED", "CONFIRMED", "FAILED"} or not state.get("confirmed_snapshot"):
        raise WorkflowError("NOT_CONFIRMED", "请先确认要用于 3D 的视图", 409)
    _require_model_views(state)
    selected = _selected_model_views(state)
    if data.model_provider == "meshy" and len(selected) > 4:
        raise WorkflowError("TOO_MANY_MODEL_VIEWS", "Meshy 最多接收 4 张视图", 422)
    snapshot = state["confirmed_snapshot"]
    saved_views = snapshot.get("views", {})
    # Validate on the server too: cached clients cannot submit an old selection.
    if set(saved_views) != set(selected) or any(
        any(saved_views[view].get(field) != state["views"][view].get(field)
            for field in ("url", "sha256", "revision", "prompt_revision", "view_mode"))
        for view in selected
    ):
        raise WorkflowError("NOT_CONFIRMED", "视图或参与范围已变化，请重新确认", 409)
    if data.model_provider == "hunyuan" and "front" not in selected:
        raise WorkflowError("FRONT_VIEW_REQUIRED", "腾讯混元需要正视图，请恢复正视图或切换到 Meshy", 409)
    options = data.model_dump(exclude={"model_provider"})
    # Older cached clients may still submit normal; all new 3D tasks use the
    # fixed detailed geometry settings and record those actual settings.
    options["quality"] = "good"
    provider = data.model_provider
    if provider != "meshy":
        options.pop("image_enhancement", None)
    provider_label = "国内模型（腾讯混元）" if provider == "hunyuan" else "国外模型（Meshy 7.1）"
    provider_name = "腾讯混元" if provider == "hunyuan" else "Meshy"
    provider_code = "HUNYUAN" if provider == "hunyuan" else "MESHY"
    model = IMAGE3D_MODEL if provider == "hunyuan" else MESHY_IMAGE3D_MODEL
    primary = selected[0]
    if any(snapshot["views"][view]["url"].startswith("/local-blobs/") for view in selected):
        state["last_error"] = {
            "code": "PUBLIC_BLOB_REQUIRED",
            "message": f"提交{provider_label}需要公网图片地址，请先配置 BLOB_READ_WRITE_TOKEN",
        }
        _save(state, version)
        raise WorkflowError(
            "PUBLIC_BLOB_REQUIRED",
            f"本地图片无法被{provider_name}访问，请配置 BLOB_READ_WRITE_TOKEN 后重新创建会话",
            409,
        )
    reservation_id = reserve_usage(
        _account_user(request), "image_to_3d", model, f"生成 STL · {provider_label}",
    )
    submitted_at = int(time.time())
    pending_task = {
        "provider": provider,
        "provider_label": provider_label,
        "model": model,
        "status": "submitting",
        "submitted_at": submitted_at,
        "request": options,
        "input_views": selected,
        "primary_view": primary,
        "models": {},
    }
    state["status"] = "SUBMITTING_3D"
    state["model_task"] = pending_task
    state["hunyuan_task"] = pending_task if provider == "hunyuan" else None
    state["last_error"] = None
    version = _save(state, version)
    try:
        submit = submit_hunyuan if provider == "hunyuan" else submit_meshy
        created, model = submit(
            snapshot["views"][primary]["url"],
            {view: snapshot["views"][view]["url"] for view in selected[1:]},
            options,
            model,
        )
    except (WorkflowError, UsageLimitError) as exc:
        release_usage_reservation(reservation_id)
        state["status"] = "VIEWS_CONFIRMED"
        state["model_task"] = None
        state["hunyuan_task"] = None
        state["last_error"] = {"code": exc.code, "message": exc.message}
        _save(state, version)
        raise
    record_usage(
        _account_user(request), "image_to_3d", model, created, f"生成 STL · {provider_label}",
        reservation_id,
    )
    task_id = str(created.get("id", ""))
    if not TASK_ID.fullmatch(task_id):
        state["status"] = "VIEWS_CONFIRMED"
        state["model_task"] = None
        state["hunyuan_task"] = None
        state["last_error"] = {
            "code": f"{provider_code}_INVALID_RESPONSE",
            "message": f"{provider_name}没有返回任务编号，请检查错误信息后重试",
        }
        _save(state, version)
        raise WorkflowError(f"{provider_code}_INVALID_RESPONSE", f"{provider_name}没有返回任务编号", 502)
    task = {
        "id": task_id,
        "provider": provider,
        "provider_label": provider_label,
        "model": model,
        "status": str(created.get("status", "queued")),
        "request_id": created.get("request_id"),
        "submitted_at": submitted_at,
        "request": options,
        "input_views": selected,
        "primary_view": primary,
        "models": {},
    }
    state["model_task"] = task
    state["hunyuan_task"] = task if provider == "hunyuan" else None
    state["status"] = "GENERATING_3D"
    _save(state, version)
    return _response(state)


@app.get("/api/sessions/{session_id}/3d")
def poll_3d(session_id: str, x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    task = state.get("model_task") or state.get("hunyuan_task") or {}
    if not TASK_ID.fullmatch(str(task.get("id", ""))):
        raise WorkflowError("TASK_NOT_CREATED", "3D任务尚未创建", 409)
    if state["status"] == "SUCCEEDED" and task.get("models", {}).get("stl", {}).get("url"):
        return _response(state)
    provider = task.get("provider", "hunyuan")
    provider_name = "腾讯混元" if provider == "hunyuan" else "Meshy"
    provider_code = "HUNYUAN" if provider == "hunyuan" else "MESHY"
    query = query_hunyuan if provider == "hunyuan" else query_meshy
    result = query(task["id"], task["model"])
    provider_status = str(result.get("status", "")).lower()
    status_map = {
        "queued": "GENERATING_3D", "pending": "GENERATING_3D",
        "in_progress": "GENERATING_3D", "processing": "GENERATING_3D", "running": "GENERATING_3D",
        "completed": "SUCCEEDED", "failed": "FAILED",
    }
    if provider_status not in status_map:
        state["status"] = "FAILED"
        state["last_error"] = {
            "code": f"{provider_code}_INVALID_RESPONSE",
            "message": f"{provider_name}返回未知任务状态：{provider_status or '空'}",
        }
        _save(state, version)
        raise WorkflowError(f"{provider_code}_INVALID_RESPONSE", state["last_error"]["message"], 502)
    task["status"] = provider_status
    task["progress"] = result.get("progress")
    task["request_id"] = result.get("request_id", task.get("request_id"))
    task["completed_at"] = result.get("completed_at")
    task["credit_details"] = result.get("result_credit_details")
    task.setdefault("models", {})
    if provider_status == "completed":
        blobs = PublicBlobStore()
        for item in result.get("data") or []:
            model_type = str(item.get("type", "")).lower()
            source_url = item.get("url")
            if model_type != "stl":
                continue
            if not isinstance(source_url, str) or not source_url.startswith("https://"):
                continue
            if task["models"].get(model_type, {}).get("url"):
                continue
            raw = fetch_bytes(source_url)
            suffix = model_suffix(source_url, model_type)
            url = blobs.put(
                f"image3d/{session_id}/models/{model_type}{suffix}",
                raw,
                "application/octet-stream",
            )
            task["models"][model_type] = {
                "url": url,
                "preview_image_url": item.get("preview_image_url"),
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        if task["models"].get("stl", {}).get("url"):
            state["status"] = "SUCCEEDED"
            state["last_error"] = None
        else:
            state["status"] = "FAILED"
            state["last_error"] = {
                "code": f"{provider_code}_STL_MISSING",
                "message": f"{provider_name}任务已完成，但没有返回可下载的 STL 文件，请重试或核对模型输出格式。",
            }
    elif provider_status == "failed":
        state["status"] = "FAILED"
        state["last_error"] = {
            "code": f"{provider_code}_GENERATION_FAILED",
            "message": str(result.get("error", result.get("message", f"{provider_name}生成失败")))[:500],
        }
    else:
        state["status"] = "GENERATING_3D"
    state["model_task"] = task
    state["hunyuan_task"] = task if provider == "hunyuan" else None
    _save(state, version)
    return _response(state)


def _model_file_job_active(model: dict) -> bool:
    job = model.get("quality_job") or {}
    lifetime = 360 if job.get("operation") in {"smooth", "process"} else 180
    return job.get("started_at", 0) > time.time() - lifetime


def _check_model_file(session_id: str, token: str | None, *, repair: bool = False):
    state, version = _load(session_id, token)
    task = state.get("model_task") or state.get("hunyuan_task") or {}
    model = task.get("models", {}).get("stl", {})
    if state["status"] != "SUCCEEDED" or not model.get("url"):
        raise WorkflowError("STL_NOT_READY", "请先等待 STL 生成并保存完成", 409)
    quality = model.get("quality") or {}
    cached = (quality.get("version") == CHECKER_VERSION and model.get("sha256")
              and quality.get("sha256") == model["sha256"])
    if cached and quality.get("status") in {"passed", "issues", "invalid"}:
        if not repair or model.get("repaired") or not quality.get("repairable"):
            return _response(state)
    if _model_file_job_active(model):
        raise WorkflowError("STL_CHECK_RUNNING", "模型正在检查、修复或平滑，请稍后刷新", 409)
    model["quality_job"] = {"started_at": int(time.time()), "operation": "repair" if repair else "check"}
    state["model_task"] = task
    state["hunyuan_task"] = task if task.get("provider", "hunyuan") == "hunyuan" else None
    version = _save(state, version)  # Optimistic lock before expensive work.
    try:
        if model.get("size_bytes", 0) > MAX_CHECK_BYTES:
            report = incomplete_report("文件超过 64 MiB 基础检查上限，请使用桌面网格工具检查。",
                                       sha256=model.get("sha256"))
            output = None
        else:
            raw = fetch_bytes(model["url"], limit=MAX_CHECK_BYTES, timeout=30, max_seconds=60)
            digest = hashlib.sha256(raw).hexdigest()
            if model.get("sha256") and model["sha256"] != digest:
                raise WorkflowError("STL_CHANGED", "存储中的 STL 内容发生变化，已停止检查和修复", 409)
            model["sha256"] = digest
            report, output = process_stl(raw, repair=repair)
        if output is not None:
            # Content/version-addressed output cannot overwrite the original file.
            output_hash = hashlib.sha256(output).hexdigest()
            url = PublicBlobStore().put(
                f"image3d/{session_id}/models/repaired-{CHECKER_VERSION}-{output_hash}.stl",
                output, "model/stl",
            )
            model["repaired"] = {"url": url, "size_bytes": len(output), "sha256": output_hash,
                                 "source_sha256": model["sha256"], "version": CHECKER_VERSION,
                                 **report["repair"]}
        model["quality"] = report
    except (WorkflowError, StoreError) as exc:
        # Preserve a valid earlier diagnostic if only the repair/storage failed.
        message = "检查或修复未完成，原文件已保留，请重试。"
        if isinstance(exc, WorkflowError):
            message = exc.message
        if repair and cached:
            model["quality"]["repair_error"] = message
        else:
            model["quality"] = incomplete_report(message, sha256=model.get("sha256"))
    except Exception:
        logging.exception("STL quality processing failed")
        model["quality"] = incomplete_report("检查发生异常，原文件已保留，请重试。",
                                             sha256=model.get("sha256"))
    model.pop("quality_job", None)
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/3d/check")
def check_model_file(session_id: str, x_session_token: str | None = Header(default=None)):
    return _check_model_file(session_id, x_session_token)


@app.post("/api/sessions/{session_id}/3d/repair")
def repair_model_file(session_id: str, x_session_token: str | None = Header(default=None)):
    return _check_model_file(session_id, x_session_token, repair=True)


def _smoothing_source(model: dict) -> tuple[dict, str]:
    repaired = model.get("repaired") or {}
    quality = model.get("quality") or {}
    # Legacy repairs recorded the source association in the quality report only.
    source_matches = bool(model.get("sha256")) and (
        (repaired.get("source_sha256") == model["sha256"] and repaired.get("version") == CHECKER_VERSION)
        or (quality.get("sha256") == model["sha256"] and quality.get("version") == CHECKER_VERSION
            and ((quality.get("repair") or {}).get("report") or {}).get("sha256") == repaired.get("sha256"))
    )
    if (source_matches and repaired.get("url") and repaired.get("sha256")
            and (repaired.get("report") or {}).get("sha256") == repaired["sha256"]
            and (repaired.get("report") or {}).get("version") == CHECKER_VERSION):
        return repaired, "repaired"
    return model, "original"


@app.post("/api/sessions/{session_id}/3d/smooth")
def smooth_model_file(session_id: str, payload: SmoothSTLRequest,
                      x_session_token: str | None = Header(default=None)):
    state, version = _load(session_id, x_session_token)
    task = state.get("model_task") or state.get("hunyuan_task") or {}
    model = task.get("models", {}).get("stl", {})
    if state["status"] != "SUCCEEDED" or not model.get("url"):
        raise WorkflowError("STL_NOT_READY", "请先等待 STL 生成并保存完成", 409)
    if _model_file_job_active(model):
        raise WorkflowError("STL_CHECK_RUNNING", "模型正在检查、修复或平滑，请稍后刷新", 409)
    source, source_kind = _smoothing_source(model)
    previous = model.get("smoothed") or {}
    if (previous.get("url") and previous.get("version") == SMOOTHER_VERSION
            and source.get("sha256") and previous.get("source_sha256") == source["sha256"]
            and previous.get("original_sha256", previous.get("source_sha256")) == model.get("sha256")
            and previous.get("strength") == payload.strength
            and previous.get("subdivide") == payload.subdivide
            and (previous.get("report") or {}).get("status") == "smoothed"):
        # Repeated clicks reuse the verified copy rather than smoothing it again.
        if model.get("smoothing") != previous["report"]:
            model["smoothing"] = previous["report"]
            _save(state, version)
        return _response(state)
    model["quality_job"] = {"started_at": int(time.time()), "operation": "smooth",
                            "job_id": secrets.token_hex(12)}
    state["model_task"] = task
    state["hunyuan_task"] = task if task.get("provider", "hunyuan") == "hunyuan" else None
    version = _save(state, version)
    started = time.monotonic()

    def failed_report(message: str) -> dict:
        return {"version": SMOOTHER_VERSION, "source_sha256": source.get("sha256"),
                "original_sha256": model.get("sha256"), "source_kind": source_kind,
                "strength": payload.strength, "subdivide": payload.subdivide,
                "status": "incomplete", "message": message, "stats": {},
                "before": {}, "after": {}, "limitations": [],
                "elapsed_ms": round((time.monotonic() - started) * 1000)}

    try:
        if source.get("size_bytes", 0) > MAX_SMOOTH_BYTES:
            model["smoothing"] = failed_report("文件超过 64 MiB 平滑上限，请使用桌面网格工具处理。原文件已保留。")
        else:
            # Never compound smoothing. A verified structural repair may precede it.
            raw = fetch_bytes(source["url"], limit=MAX_SMOOTH_BYTES, timeout=30, max_seconds=60)
            digest = hashlib.sha256(raw).hexdigest()
            if source.get("sha256") and source["sha256"] != digest:
                raise WorkflowError("STL_CHANGED", "存储中的 STL 内容发生变化，已停止平滑。原文件记录已保留。", 409)
            source["sha256"] = digest
            report, output = process_smoothing(raw, strength=payload.strength, subdivide=payload.subdivide)
            report.update(original_sha256=model["sha256"], source_kind=source_kind)
            if output is not None:
                if (report.get("status") != "smoothed" or report.get("source_sha256") != digest
                        or report.get("version") != SMOOTHER_VERSION):
                    raise WorkflowError("STL_SMOOTH_UNVERIFIED", "平滑结果校验未完成，未保存副本。", 409)
                output_hash = hashlib.sha256(output).hexdigest()
                url = PublicBlobStore().put(
                    f"image3d/{session_id}/models/smoothed-{SMOOTHER_VERSION}-{output_hash}.stl",
                    output, "model/stl",
                )
                model["smoothed"] = {"url": url, "size_bytes": len(output), "sha256": output_hash,
                                     "source_sha256": digest, "version": SMOOTHER_VERSION,
                                     "original_sha256": model["sha256"], "source_kind": source_kind,
                                     "strength": payload.strength, "subdivide": payload.subdivide,
                                     "report": report}
            elif report.get("status") == "smoothed":
                raise WorkflowError("STL_SMOOTH_EMPTY", "平滑结果缺少文件，未保存副本。", 409)
            model["smoothing"] = report
    except WorkflowError as exc:
        model["smoothing"] = failed_report(exc.message)
    except StoreError:
        model["smoothing"] = failed_report("平滑副本保存未完成，原文件和已有副本已保留，请重试。")
    except Exception:
        logging.exception("STL smoothing failed")
        model["smoothing"] = failed_report("平滑发生异常，原文件和已有副本已保留，请重试。")
    model.pop("quality_job", None)
    # A concurrent/newer session revision must never be overwritten by this result.
    _save(state, version)
    return _response(state)


@app.post("/api/sessions/{session_id}/3d/process")
def process_model_file(session_id: str, x_session_token: str | None = Header(default=None)):
    """Retire automatic finishing, including requests from cached older pages."""
    # Authenticate without _load's unrelated legacy-state recovery writes.
    load_session(session_id, _require_token(x_session_token))
    raise WorkflowError("STL_PROCESSING_DISABLED", "自动后处理已停用，请下载原始 STL。", 410)


@app.get("/api/meshy/balance")
def meshy_balance():
    return query_meshy_balance()


@app.get("/image-to-3d", include_in_schema=False)
def image_to_3d_page():
    return FileResponse(
        IMAGE3D_FRONTEND / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/text-to-image", include_in_schema=False)
def text_to_image_page():
    return FileResponse(
        TEXT2IMAGE_FRONTEND / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/login", include_in_schema=False)
def login_page():
    return FileResponse(AUTH_FRONTEND / "login.html", headers={"Cache-Control": "no-store"})


@app.get("/portal", include_in_schema=False)
def portal_page():
    return RedirectResponse("/", status_code=303)


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(AUTH_FRONTEND / "admin.html", headers={"Cache-Control": "no-store"})


@app.get("/similarity-search", include_in_schema=False)
def similarity_search_page():
    return FileResponse(
        SIMILARITY_SEARCH_FRONTEND / "index.html",
        headers={"Cache-Control": "no-store"},
    )


def _photography_stem(value: str, fallback: str = "media") -> str:
    value = value.replace("\\", "/").split("/")[-1].strip()
    stem = Path(value).stem if Path(value).suffix else value
    stem = re.sub(r"[^\w\-.()\u4e00-\u9fff]+", "-", stem, flags=re.UNICODE).strip("-._ ")
    return (stem[:100] or fallback)


def _scaled_size(width: int, height: int, max_width: int, max_height: int) -> tuple[int, int]:
    ratio = min(1.0, max_width / max(1, width), max_height / max(1, height))
    scaled_width = max(2, int(width * ratio))
    scaled_height = max(2, int(height * ratio))
    return scaled_width - scaled_width % 2, scaled_height - scaled_height % 2


def _compress_photography_image(data: bytes) -> tuple[bytes, int, int, int, int]:
    try:
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            image = ImageOps.exif_transpose(source)
            original_width, original_height = image.size
            stored_width, stored_height = _scaled_size(
                original_width, original_height,
                PHOTOGRAPHY_IMAGE_MAX_EDGE, PHOTOGRAPHY_IMAGE_MAX_EDGE,
            )
            if (stored_width, stored_height) != image.size:
                image = image.resize((stored_width, stored_height), Image.Resampling.LANCZOS)
            has_alpha = image.mode in {"RGBA", "LA"} or "transparency" in image.info
            image = image.convert("RGBA" if has_alpha else "RGB")
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=72 if not has_alpha else 78, method=6)
            compressed = output.getvalue()
            if len(compressed) >= len(data) and max(stored_width, stored_height) > 1200:
                retry_size = _scaled_size(stored_width, stored_height, 2048, 2048)
                if retry_size != image.size:
                    image = image.resize(retry_size, Image.Resampling.LANCZOS)
                    stored_width, stored_height = retry_size
                output = io.BytesIO()
                image.save(output, format="WEBP", quality=62, method=6)
                compressed = output.getvalue()
            return compressed, original_width, original_height, stored_width, stored_height
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise PhotographyError("INVALID_IMAGE", "图片无法读取或文件已经损坏", 422) from exc


def _ffmpeg_binary(name: str) -> str | None:
    # Do not bundle imageio-ffmpeg's 165 MB executable into the Vercel
    # function. Hosts that provide FFmpeg retain the higher-quality path;
    # serverless hosts fall back to OpenCV, which is already required by image
    # search and EdgeSAM inference.
    return shutil.which(name)


def _probe_video(path: Path) -> tuple[int, int]:
    capture = cv2.VideoCapture(str(path))
    try:
        if not capture.isOpened():
            raise PhotographyError("INVALID_VIDEO", "视频无法读取或不包含有效画面", 422)
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if width < 2 or height < 2:
            raise PhotographyError("INVALID_VIDEO", "视频无法读取或不包含有效画面", 422)
        return width, height
    finally:
        capture.release()


def _transcode_video_with_opencv(
    source: Path,
    output: Path,
    width: int,
    height: int,
) -> None:
    capture = cv2.VideoCapture(str(source))
    writer: cv2.VideoWriter | None = None
    frame_count = 0
    try:
        if not capture.isOpened():
            raise PhotographyError("INVALID_VIDEO", "视频无法读取或不包含有效画面", 422)
        fps = float(capture.get(cv2.CAP_PROP_FPS))
        if not np.isfinite(fps) or fps < 1 or fps > 240:
            fps = 24.0
        writer = cv2.VideoWriter(
            str(output),
            cv2.VideoWriter_fourcc(*"mp4v"),
            fps,
            (width, height),
        )
        if not writer.isOpened():
            raise PhotographyError(
                "VIDEO_CODEC_UNAVAILABLE",
                "服务器视频编码器不可用，请改为上传图片",
                503,
            )
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            if frame.shape[1] != width or frame.shape[0] != height:
                shrinking = width < frame.shape[1] or height < frame.shape[0]
                frame = cv2.resize(
                    frame,
                    (width, height),
                    interpolation=cv2.INTER_AREA if shrinking else cv2.INTER_CUBIC,
                )
            writer.write(frame)
            frame_count += 1
    finally:
        capture.release()
        if writer is not None:
            writer.release()
    if frame_count == 0 or not output.is_file() or output.stat().st_size == 0:
        output.unlink(missing_ok=True)
        raise PhotographyError("VIDEO_COMPRESSION_FAILED", "视频压缩没有生成有效文件", 422)


def _compress_photography_video(data: bytes, extension: str) -> tuple[bytes, int, int, int, int]:
    directory = Path(tempfile.mkdtemp(prefix="photography-upload-"))
    source = directory / f"source{extension}"
    output = directory / "compressed.mp4"
    try:
        source.write_bytes(data)
        original_width, original_height = _probe_video(source)
        stored_width, stored_height = _scaled_size(
            original_width, original_height,
            PHOTOGRAPHY_VIDEO_MAX_WIDTH, PHOTOGRAPHY_VIDEO_MAX_HEIGHT,
        )
        ffmpeg = _ffmpeg_binary("ffmpeg")
        if ffmpeg:
            command = [
                ffmpeg, "-y", "-v", "error", "-i", str(source),
                "-map", "0:v:0", "-map", "0:a?", "-vf", f"scale={stored_width}:{stored_height}:flags=lanczos",
                "-c:v", "libx264", "-preset", "medium", "-crf", "29", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(output),
            ]
            try:
                subprocess.run(command, capture_output=True, timeout=900, check=True)
            except subprocess.SubprocessError as exc:
                raise PhotographyError("VIDEO_COMPRESSION_FAILED", "视频压缩失败，请检查文件编码", 422) from exc
        else:
            _transcode_video_with_opencv(source, output, stored_width, stored_height)
        compressed = output.read_bytes()
        if not compressed:
            raise PhotographyError("VIDEO_COMPRESSION_FAILED", "视频压缩没有生成有效文件", 422)
        return compressed, original_width, original_height, stored_width, stored_height
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _public_photography_media(record: dict) -> dict:
    original_size = int(record["original_size_bytes"])
    stored_size = int(record["stored_size_bytes"])
    return {
        "id": record["id"],
        "folder_id": record["folder_id"],
        "name": record["display_name"],
        "media_type": record["media_type"],
        "content_type": record["content_type"],
        "original_width": record["original_width"],
        "original_height": record["original_height"],
        "stored_width": record["stored_width"],
        "stored_height": record["stored_height"],
        "original_size_bytes": original_size,
        "stored_size_bytes": stored_size,
        "saved_bytes": max(0, original_size - stored_size),
        "saving_percent": round(max(0, 1 - stored_size / max(1, original_size)) * 100, 1),
        "uploader_name": record["uploader_name"],
        "created_at": record["created_at"],
        "content_url": f"/api/photography/media/{record['id']}/content",
        "download_url": f"/api/photography/media/{record['id']}/download",
    }


def _read_photography_blob(record: dict) -> bytes:
    try:
        data, _ = PrivateMaterialBlobStore().read(record["url"])
        return data
    except StoreError as exc:
        raise PhotographyError("MEDIA_READ_FAILED", "压缩文件读取失败", 503) from exc


def _download_header(filename: str) -> str:
    fallback = re.sub(r"[^A-Za-z0-9_.-]+", "-", filename).strip("-.") or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def _restore_image(record: dict, data: bytes) -> tuple[bytes, str, str]:
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        image = source
        original_size = (record["original_width"], record["original_height"])
        if image.size != original_size:
            image = image.resize(original_size, Image.Resampling.LANCZOS)
        extension = record["original_extension"].lower()
        output = io.BytesIO()
        if extension in {".png"}:
            image.save(output, format="PNG", optimize=True)
            content_type = "image/png"
        elif extension in {".webp"}:
            image.save(output, format="WEBP", quality=95, method=6)
            content_type = "image/webp"
        else:
            if image.mode != "RGB":
                background = Image.new("RGB", image.size, "white")
                if image.mode == "RGBA":
                    background.paste(image, mask=image.getchannel("A"))
                else:
                    background.paste(image.convert("RGB"))
                image = background
            image.save(output, format="JPEG", quality=95, optimize=True)
            extension = ".jpg"
            content_type = "image/jpeg"
    return output.getvalue(), f"{record['display_name']}{extension}", content_type


def _restore_video_to_file(record: dict, data: bytes, directory: Path) -> tuple[Path, str]:
    source = directory / "compressed.mp4"
    output = directory / "restored.mp4"
    source.write_bytes(data)
    ffmpeg = _ffmpeg_binary("ffmpeg")
    if ffmpeg:
        command = [
            ffmpeg, "-y", "-v", "error", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a?",
        ]
        if (record["stored_width"], record["stored_height"]) != (
            record["original_width"], record["original_height"],
        ):
            command += [
                "-vf", f"scale={record['original_width']}:{record['original_height']}:flags=lanczos",
            ]
        command += [
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-movflags", "+faststart", str(output),
        ]
        try:
            subprocess.run(command, capture_output=True, timeout=1200, check=True)
        except subprocess.SubprocessError as exc:
            raise PhotographyError("VIDEO_RESTORE_FAILED", "视频恢复尺寸失败", 503) from exc
    elif (record["stored_width"], record["stored_height"]) == (
        record["original_width"], record["original_height"],
    ):
        output.write_bytes(data)
    else:
        try:
            _transcode_video_with_opencv(
                source,
                output,
                int(record["original_width"]),
                int(record["original_height"]),
            )
        except PhotographyError as exc:
            raise PhotographyError("VIDEO_RESTORE_FAILED", "视频恢复尺寸失败", 503) from exc
    return output, f"{record['display_name']}.mp4"


@app.get("/api/photography/folders", include_in_schema=False)
def photography_folders(request: Request):
    return {"folders": list_photography_folders(request.state.user)}


@app.get("/api/admin/photography/folders", include_in_schema=False)
def admin_photography_folders():
    members = [
        {"id": user["id"], "name": user["name"], "username": user["username"]}
        for user in list_users() if user["role"] == "member" and user["active"]
    ]
    return {"folders": list_folders_for_admin(), "members": members}


@app.post("/api/admin/photography/folders", status_code=201, include_in_schema=False)
def admin_create_photography_folder(data: PhotographyFolderRequest, request: Request):
    folder = create_photography_folder(data.name, data.member_ids, request.state.user["id"])
    return {"folder": folder}


@app.put("/api/admin/photography/folders/{folder_id}", include_in_schema=False)
def admin_update_photography_folder(
    folder_id: str, data: PhotographyFolderRequest, request: Request,
):
    folder = update_photography_folder(folder_id, data.name, data.member_ids, request.state.user["id"])
    return {"folder": folder}


@app.delete("/api/admin/photography/folders/{folder_id}", include_in_schema=False)
def admin_delete_photography_folder(folder_id: str):
    delete_photography_folder(folder_id)
    return {"ok": True}


@app.get("/api/photography/folders/{folder_id}/media", include_in_schema=False)
def photography_media(folder_id: str, request: Request):
    items = list_photography_media(request.state.user, folder_id)
    return {"items": [_public_photography_media(item) for item in items]}


def _store_photography_upload(
    folder_id: str,
    user: dict,
    original_filename: str,
    custom_filename: str,
    data: bytes,
) -> dict:
    original_filename = Path(original_filename).name.strip()
    extension = Path(original_filename).suffix.lower()
    if extension not in PHOTOGRAPHY_IMAGE_EXTENSIONS | PHOTOGRAPHY_VIDEO_EXTENSIONS:
        raise PhotographyError("UNSUPPORTED_MEDIA", "只支持常见图片和视频格式", 422)
    if not data:
        raise PhotographyError("EMPTY_MEDIA", "上传文件为空", 422)
    if len(data) > MAX_PHOTOGRAPHY_UPLOAD_BYTES:
        raise PhotographyError("MEDIA_TOO_LARGE", "单个文件不能超过 200 MB", 413)

    media_id = uuid.uuid4().hex
    display_name = _photography_stem(custom_filename or original_filename, "media")
    if extension in PHOTOGRAPHY_IMAGE_EXTENSIONS:
        compressed, original_width, original_height, stored_width, stored_height = (
            _compress_photography_image(data)
        )
        media_type = "image"
        stored_extension = ".webp"
        content_type = "image/webp"
    else:
        compressed, original_width, original_height, stored_width, stored_height = (
            _compress_photography_video(data, extension)
        )
        media_type = "video"
        stored_extension = ".mp4"
        content_type = "video/mp4"

    # Recheck after potentially long video transcoding in case access was revoked meanwhile.
    require_folder_access(user, folder_id)
    pathname = f"photography/{folder_id}/{time.strftime('%Y/%m')}/{media_id}{stored_extension}"
    try:
        # Final media is private. Preview and download routes enforce folder access.
        url = PrivateMaterialBlobStore().put(pathname, compressed, content_type)
    except StoreError as exc:
        raise PhotographyError("MEDIA_SAVE_FAILED", str(exc), 503) from exc
    record = save_photography_media({
        "id": media_id,
        "folder_id": folder_id,
        "display_name": display_name,
        "original_filename": original_filename,
        "original_extension": extension,
        "pathname": pathname,
        "url": url,
        "media_type": media_type,
        "content_type": content_type,
        "original_width": original_width,
        "original_height": original_height,
        "stored_width": stored_width,
        "stored_height": stored_height,
        "original_size_bytes": len(data),
        "stored_size_bytes": len(compressed),
        "uploader_id": user["id"],
        "uploader_name": user["name"],
        "created_at": time.time(),
    })
    return {"item": _public_photography_media(record)}


@app.post("/api/photography/folders/{folder_id}/media", status_code=201, include_in_schema=False)
async def upload_photography_media(
    folder_id: str,
    request: Request,
    file: UploadFile = File(...),
    filename: str = Form(""),
):
    user = request.state.user
    require_folder_access(user, folder_id)
    original_filename = Path(file.filename or "").name.strip()
    data = await file.read(MAX_PHOTOGRAPHY_UPLOAD_BYTES + 1)
    await file.close()
    return _store_photography_upload(folder_id, user, original_filename, filename, data)


def _photography_staging_references(folder_id: str, user_id: str, upload_id: str, count: int) -> list[str]:
    return [
        f"photography-staging/{folder_id}/{user_id}/{upload_id}/{index:04d}.part"
        for index in range(count)
    ]


@app.post(
    "/api/photography/folders/{folder_id}/uploads/{upload_id}/chunks/{chunk_index}",
    include_in_schema=False,
)
async def upload_photography_chunk(
    folder_id: str,
    upload_id: str,
    chunk_index: int,
    request: Request,
    chunk: UploadFile = File(...),
):
    user = request.state.user
    require_folder_access(user, folder_id)
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id) or chunk_index < 0 or chunk_index >= 100:
        raise PhotographyError("INVALID_UPLOAD", "上传分片标识无效", 422)
    data = await chunk.read(MAX_PHOTOGRAPHY_CHUNK_BYTES + 1)
    await chunk.close()
    if not data:
        raise PhotographyError("EMPTY_MEDIA_CHUNK", "上传分片为空", 422)
    if len(data) > MAX_PHOTOGRAPHY_CHUNK_BYTES:
        raise PhotographyError("MEDIA_CHUNK_TOO_LARGE", "上传分片超过 3.5 MB", 413)
    reference = _photography_staging_references(folder_id, user["id"], upload_id, chunk_index + 1)[-1]
    try:
        PrivateMaterialBlobStore().put(reference, data, "application/octet-stream")
    except StoreError as exc:
        raise PhotographyError("MEDIA_CHUNK_SAVE_FAILED", str(exc), 503) from exc
    return {"chunk_index": chunk_index}


@app.post(
    "/api/photography/folders/{folder_id}/uploads/{upload_id}/complete",
    status_code=201,
    include_in_schema=False,
)
def complete_photography_upload(
    folder_id: str,
    upload_id: str,
    data: PhotographyUploadCompleteRequest,
    request: Request,
):
    user = request.state.user
    require_folder_access(user, folder_id)
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
        raise PhotographyError("INVALID_UPLOAD", "上传分片标识无效", 422)
    references = _photography_staging_references(folder_id, user["id"], upload_id, data.chunk_count)
    store = PrivateMaterialBlobStore()
    parts: list[bytes] = []
    total = 0
    try:
        for reference in references:
            part, _ = store.read(reference)
            total += len(part)
            if total > MAX_PHOTOGRAPHY_UPLOAD_BYTES:
                raise PhotographyError("MEDIA_TOO_LARGE", "单个文件不能超过 200 MB", 413)
            parts.append(part)
        return _store_photography_upload(
            folder_id, user, data.filename, data.custom_filename, b"".join(parts),
        )
    except StoreError as exc:
        raise PhotographyError("MEDIA_CHUNKS_MISSING", "上传分片不完整，请重新上传", 409) from exc
    finally:
        try:
            store.delete(references)
        except StoreError:
            pass


@app.get("/api/photography/media/{media_id}/content", include_in_schema=False)
def photography_media_content(media_id: str, request: Request):
    record = get_photography_media(request.state.user, media_id)
    data = _read_photography_blob(record)
    status_code = 200
    response_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", ""))
    if match and data:
        start_text, end_text = match.groups()
        if not start_text and end_text:
            length = min(len(data), int(end_text))
            start, end = len(data) - length, len(data) - 1
        else:
            start = int(start_text or 0)
            end = min(len(data) - 1, int(end_text) if end_text else len(data) - 1)
        if 0 <= start <= end < len(data):
            response_headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            data = data[start:end + 1]
            status_code = 206
    response_headers["Content-Length"] = str(len(data))
    return Response(
        data,
        status_code=status_code,
        media_type=record["content_type"],
        headers=response_headers,
    )


@app.get("/api/photography/media/{media_id}/download", include_in_schema=False)
def download_photography_media(media_id: str, request: Request):
    record = get_photography_media(request.state.user, media_id)
    data = _read_photography_blob(record)
    if record["media_type"] == "image":
        restored, filename, content_type = _restore_image(record, data)
        return Response(
            restored,
            media_type=content_type,
            headers={"Content-Disposition": _download_header(filename), "Cache-Control": "no-store"},
        )
    directory = Path(tempfile.mkdtemp(prefix="photography-download-"))
    try:
        output, filename = _restore_video_to_file(record, data, directory)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return FileResponse(
        output,
        media_type="video/mp4",
        filename=filename,
        background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True),
    )


@app.get("/api/photography/folders/{folder_id}/download", include_in_schema=False)
def download_photography_batch(folder_id: str, ids: str, request: Request):
    all_items = list_photography_media(request.state.user, folder_id)
    selected_ids = set(filter(None, ids.split(",")))
    selected = [item for item in all_items if item["id"] in selected_ids][:50]
    if not selected:
        raise PhotographyError("NO_MEDIA_SELECTED", "请至少选择一个文件", 422)
    directory = Path(tempfile.mkdtemp(prefix="photography-batch-"))
    archive = directory / "photography-download.zip"
    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output_zip:
            for record in selected:
                data = _read_photography_blob(record)
                if record["media_type"] == "image":
                    restored, filename, _ = _restore_image(record, data)
                    payload = restored
                else:
                    video, filename = _restore_video_to_file(record, data, directory)
                    payload = video.read_bytes()
                stem, suffix = Path(filename).stem, Path(filename).suffix
                candidate = filename
                counter = 2
                while candidate in used_names:
                    candidate = f"{stem}-{counter}{suffix}"
                    counter += 1
                used_names.add(candidate)
                output_zip.writestr(candidate, payload)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return FileResponse(
        archive,
        media_type="application/zip",
        filename="photography-download.zip",
        background=BackgroundTask(shutil.rmtree, directory, ignore_errors=True),
    )


@app.get("/photography-center", include_in_schema=False)
def photography_center_page():
    return FileResponse(
        PHOTOGRAPHY_FRONTEND / "index.html",
        headers={"Cache-Control": "no-store"},
    )


def _background_removal_item(record: dict) -> dict:
    return {
        "id": record["id"],
        "original_name": record["original_name"],
        "size": int(record.get("size_bytes") or 0),
        "width": int(record["width"]),
        "height": int(record["height"]),
        "created_at": float(record["created_at"]),
        "file_url": f"/api/background-removal/items/{record['id']}/file",
    }


@app.post("/api/background-removal", status_code=201)
async def create_background_removal(request: Request, file: UploadFile = File(...)):
    """Extract the main subject and persist the account-private PNG in the database."""
    data = await file.read(MAX_BACKGROUND_REMOVAL_UPLOAD_BYTES + 1)
    await file.close()
    user = request.state.user

    def provider_call():
        png_data, metadata, usage = remove_subject_background(
            data, file.content_type, SUBJECT_CUTOUT_MODEL, SUBJECT_CUTOUT_QUALITY,
        )
        return (png_data, metadata), usage

    (png_data, metadata), _ = _metered_provider_call(
        user, "subject_cutout", SUBJECT_CUTOUT_MODEL, "remove_background", provider_call,
    )

    original_name = Path(file.filename or "image").name.strip() or "image"
    removal_id = uuid.uuid4().hex
    record = save_background_removal({
        "id": removal_id,
        "original_name": original_name,
        "png_data": png_data,
        "size_bytes": len(png_data),
        "width": metadata["width"],
        "height": metadata["height"],
        "uploader_id": user["id"],
        "uploader_name": user["name"],
        "uploader_username": user["username"],
        "created_at": time.time(),
    })
    return _background_removal_item(record)


@app.get("/api/background-removal/items")
def background_removal_items(request: Request):
    """List only the transparent PNGs owned by the signed-in account."""
    records = list_background_removals(request.state.user["id"], limit=30)
    return {"items": [_background_removal_item(record) for record in records]}


@app.get("/api/background-removal/items/{removal_id}/file")
def background_removal_file(request: Request, removal_id: str):
    """Serve a database-backed PNG after an owner check."""
    if not re.fullmatch(r"[a-f0-9]{32}", removal_id):
        raise HTTPException(status_code=404, detail="透明 PNG 不存在")
    record = get_background_removal(removal_id, request.state.user["id"])
    if not record:
        # Do not reveal whether the id belongs to another account.
        raise HTTPException(status_code=404, detail="透明 PNG 不存在")
    stem = re.sub(r"[^\w\-.]+", "-", Path(record["original_name"]).stem, flags=re.UNICODE).strip("-._")
    filename = f"{stem[:80] or 'image'}-transparent.png"
    return Response(
        content=bytes(record["png_data"]),
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/background-removal/download")
def download_background_removals(request: Request, data: BackgroundRemovalDownloadRequest):
    """Download up to 30 account-owned cutouts in the requested order."""
    unique_ids = list(dict.fromkeys(data.ids))
    if any(not re.fullmatch(r"[a-f0-9]{32}", item_id) for item_id in unique_ids):
        raise HTTPException(status_code=404, detail="抠图结果不存在")
    records = get_background_removals(unique_ids, request.state.user["id"])
    if len(records) != len(unique_ids):
        # One missing or foreign id rejects the whole batch without revealing ownership.
        raise HTTPException(status_code=404, detail="抠图结果不存在")

    archive = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output_zip:
        for record in records:
            stem = re.sub(
                r"[^\w\-.]+", "-", Path(record["original_name"]).stem,
                flags=re.UNICODE,
            ).strip("-._")
            base = f"{stem[:80] or 'image'}-transparent"
            filename = f"{base}.png"
            counter = 2
            while filename in used_names:
                filename = f"{base}-{counter}.png"
                counter += 1
            used_names.add(filename)
            output_zip.writestr(filename, bytes(record["png_data"]))
    return Response(
        content=archive.getvalue(),
        media_type="application/zip",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "attachment; filename=subject-cutouts.zip",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/deliverables/upload", status_code=201)
async def upload_deliverable(
    request: Request,
    file: UploadFile = File(...),
    task: str = Form("other"),
):
    """Store a shared asset; the uploader is taken from the signed-in account."""
    original_name = Path(file.filename or "").name.strip()
    extension = Path(original_name).suffix.lower()
    if not original_name or extension not in DELIVERABLE_EXTENSIONS:
        raise HTTPException(status_code=422, detail="不支持该文件类型")
    if task not in DELIVERABLE_TASKS:
        raise HTTPException(status_code=422, detail="请选择有效的所属任务")

    data = await file.read(MAX_DELIVERABLE_UPLOAD_BYTES + 1)
    await file.close()
    if not data:
        raise HTTPException(status_code=422, detail="文件内容为空")
    if len(data) > MAX_DELIVERABLE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="单个文件不能超过 4 MB")

    safe_stem = re.sub(r"[^\w\-.]+", "-", Path(original_name).stem, flags=re.UNICODE).strip("-._")
    safe_name = f"{safe_stem[:80] or 'file'}{extension}"
    content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    # Vector markup is downloadable as data rather than executable browser content.
    if extension in {".svg", ".ai"}:
        content_type = "application/octet-stream"
    upload_id = uuid.uuid4().hex
    pathname = f"deliverables/{task}/{time.strftime('%Y/%m/%d')}/{upload_id}/{safe_name}"
    try:
        url = PublicBlobStore().put(pathname, data, content_type)
    except StoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    uploader = _account_user(request) or {}
    record = save_deliverable({
        "id": upload_id,
        "task": task,
        "name": original_name,
        "pathname": pathname,
        "url": url,
        "size_bytes": len(data),
        "content_type": content_type,
        "uploader_id": uploader.get("id"),
        "uploader_name": uploader.get("name"),
        "uploader_username": uploader.get("username"),
        "created_at": time.time(),
    })
    return {
        "id": record["id"],
        "name": record["name"],
        "size": record["size_bytes"],
        "content_type": record["content_type"],
        "url": record["url"],
        "task": record["task"],
        "task_label": DELIVERABLE_TASKS[record["task"]],
        "uploader_name": record.get("uploader_name"),
        "uploader_username": record.get("uploader_username"),
        "uploaded_at": record["created_at"],
    }


@app.get("/api/deliverables")
def list_deliverables():
    """Shared assets with their uploader, so the page can group by account and type."""
    try:
        records = list_deliverable_records(limit=500)
    except StoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    image_extensions = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".bmp"}
    items = []
    for record in records:
        name = record.get("name") or Path(record["pathname"]).name
        extension = Path(name).suffix.lower()
        items.append({
            "id": record["id"],
            "name": name,
            "size": int(record.get("size_bytes") or 0),
            "type": "image" if extension in image_extensions else "file",
            "extension": extension.removeprefix(".").upper() or "FILE",
            "url": record["url"],
            "task": record["task"],
            "task_label": DELIVERABLE_TASKS.get(record["task"], "未分类"),
            "uploader_id": record.get("uploader_id"),
            "uploader_name": record.get("uploader_name") or "未标注上传者",
            "uploader_username": record.get("uploader_username") or "",
            "uploaded_at": record.get("created_at"),
        })
    items.sort(key=lambda item: item["uploaded_at"] or 0, reverse=True)
    uploaders: dict[str, dict[str, Any]] = {}
    for item in items:
        key = item["uploader_id"] or item["uploader_name"]
        if key not in uploaders:
            uploaders[key] = {
                "id": key,
                "name": item["uploader_name"],
                "username": item["uploader_username"],
            }
    return {
        "items": items,
        "accounts": sorted(uploaders.values(), key=lambda account: account["name"]),
        "tasks": [{"key": key, "label": label} for key, label in DELIVERABLE_TASKS.items()],
    }


@app.get("/file-upload", include_in_schema=False)
def file_upload_page():
    return FileResponse(
        ORIGINAL_FRONTEND / "upload.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/tools/{tool_slug}", include_in_schema=False)
def standalone_tool_page(tool_slug: str):
    if tool_slug not in WORKBENCH_TOOLS:
        raise HTTPException(status_code=404, detail="功能不存在")
    if tool_slug == "visual":
        return FileResponse(
            TEXT2IMAGE_FRONTEND / "index.html",
            headers={"Cache-Control": "no-store"},
        )
    return FileResponse(
        ORIGINAL_FRONTEND / "index.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/local-blobs/{blob_path:path}", include_in_schema=False)
def local_blob(blob_path: str):
    path = local_blob_path(f"/local-blobs/{blob_path}")
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="本地文件不存在")
    return FileResponse(path)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(
        ORIGINAL_FRONTEND / "home.html",
        headers={"Cache-Control": "no-store"},
    )


app.mount("/assets", StaticFiles(directory=ORIGINAL_FRONTEND / "assets"), name="original-assets")
app.mount("/branding", StaticFiles(directory=ORIGINAL_FRONTEND / "branding"), name="original-branding")
app.mount("/static", StaticFiles(directory=IMAGE3D_FRONTEND), name="static")
app.mount("/text-image-static", StaticFiles(directory=TEXT2IMAGE_FRONTEND), name="text-image-static")
app.mount("/auth-static", StaticFiles(directory=AUTH_FRONTEND), name="auth-static")
app.mount(
    "/photography-static",
    StaticFiles(directory=PHOTOGRAPHY_FRONTEND),
    name="photography-static",
)
app.mount(
    "/similarity-search-static",
    StaticFiles(directory=SIMILARITY_SEARCH_FRONTEND),
    name="similarity-search-static",
)
