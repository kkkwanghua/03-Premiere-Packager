#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Premiere Packager 纯 Python 核心引擎（零第三方依赖、零 Node.js）。

功能：
1. 流式解析 `.prproj`（gzip 或明文 XML，兼容 UTF-8 BOM），不硬编码 PR XML 版本号，
   自动正确解码 `&` / `'` / `"` 等 XML 实体，兼容纯音频序列、字幕轨、MOGRT 与合成素材。
2. 安全打包拷贝引擎：
   - 原子写入临时文件（`.packager-partial`），异常或取消时严禁删除原本存在的目标文件；
   - 扁平模式预先检测同名素材冲突（含大小写不敏感冲突），支持自动重命名去重或切换保留目录结构；
   - 保留目录结构时规范化 Windows 盘符 / UNC / 扩展路径并防止 `..` 路径穿越；
   - 源/目标同文件保护、目录型素材包单文件错误隔离、目标磁盘剩余空间预检、后台权限预检；
   - 原样原子复制 `.prproj` 工程副本（不修改工程内路径）并写出 `media_copy_report.json`。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import errno
import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat as stat_mod
import sys
import threading
import time
from typing import Callable
import unicodedata
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET
import zlib

PACKAGED_MEDIA_DIR_NAME = "Media"
PACKAGED_PROJECT_DIR_NAME = "Project"
PARTIAL_SUFFIX = ".packager-partial"
COPY_CHUNK_SIZE = 8 * 1024 * 1024
GZIP_MAGIC = b"\x1f\x8b"


class ProjectParseError(RuntimeError):
    """解析 .prproj 文件失败。"""


class CopyCancelledError(RuntimeError):
    """用户取消了打包复制任务。"""


class InsufficientDiskSpaceError(RuntimeError):
    """目标磁盘剩余空间不足。"""

    def __init__(self, free_bytes: int, required_bytes: int, destination: str) -> None:
        self.free_bytes = free_bytes
        self.required_bytes = required_bytes
        self.destination = destination
        super().__init__(
            f"目标磁盘空间不足：需要约 {format_bytes(required_bytes)}，"
            f"当前可用 {format_bytes(free_bytes)}（目录：{destination}）。"
        )


class PreflightPermissionError(RuntimeError):
    """后台预检发现素材盘读取权限不足。"""

    def __init__(self, source_path: str, detail: str) -> None:
        self.source_path = source_path
        self.detail = detail
        super().__init__(f"无法读取素材文件：{source_path}（{detail}）")


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _direct_child_text(elem: ET.Element, child_name: str) -> str:
    for child in elem:
        if _local_tag(child.tag) == child_name:
            return (child.text or "").strip()
    return ""


def _descendant_text(elem: ET.Element, tag_name: str) -> str:
    for node in elem.iter():
        if node is not elem and _local_tag(node.tag) == tag_name:
            text = (node.text or "").strip()
            if text:
                return text
    return ""


def _direct_child(elem: ET.Element, child_name: str) -> ET.Element | None:
    for child in elem:
        if _local_tag(child.tag) == child_name:
            return child
    return None


def _extract_attr_values(
    elem: ET.Element,
    tag_name: str,
    attr_names: tuple[str, ...],
) -> list[str]:
    values: list[str] = []
    for node in elem.iter():
        if node is elem:
            continue
        if _local_tag(node.tag) != tag_name:
            continue
        for attr in attr_names:
            val = node.attrib.get(attr)
            if val:
                values.append(val)
                break
    return values


def _first_attr_value(
    elem: ET.Element,
    tag_name: str,
    attr_names: tuple[str, ...],
) -> str | None:
    for node in elem.iter():
        if node is elem:
            continue
        if _local_tag(node.tag) != tag_name:
            continue
        for attr in attr_names:
            val = node.attrib.get(attr)
            if val:
                return val
    return None


def is_permission_error_message(message: object) -> bool:
    text = str(message).lower()
    return (
        "operation not permitted" in text
        or "permission denied" in text
        or "[errno 1]" in text
        or "[errno 13]" in text
    )


def normalize_size_bytes(value: object) -> int:
    if value in (None, "", False):
        return 0
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return 0
    return max(numeric, 0)


def format_bytes(size_bytes: object) -> str:
    size = float(normalize_size_bytes(size_bytes))
    if size <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    precision = 0 if unit_index == 0 else 2
    return f"{size:.{precision}f} {units[unit_index]}"


def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec <= 0:
        return "-- MB/s"
    if bytes_per_sec >= 1024 * 1024 * 1024:
        return f"{bytes_per_sec / (1024 * 1024 * 1024):.2f} GB/s"
    if bytes_per_sec >= 1024 * 1024:
        return f"{bytes_per_sec / (1024 * 1024):.1f} MB/s"
    return f"{bytes_per_sec / 1024:.0f} KB/s"


def format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds > 99 * 3600:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def path_contains_filter_keyword(file_path: str, keyword: str) -> bool:
    normalized_keyword = keyword.strip().lower()
    if not normalized_keyword:
        return False
    return normalized_keyword in file_path.replace("\\", "/").lower()


def normalize_dropped_path(raw_path: str) -> str:
    value = raw_path.strip()
    if not value:
        return ""
    if value.startswith("file://"):
        parsed = urlparse(value)
        path = unquote(parsed.path)
        if parsed.netloc and parsed.netloc != "localhost":
            path = f"//{parsed.netloc}{path}"
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        value = path
    return value


def manifest_status(item: dict) -> str:
    if item.get("missing"):
        return "missing"
    if item.get("filteredRename"):
        return "filtered_rename"
    if item.get("selected"):
        return "selected"
    return "normal"


def manifest_status_label(item: dict) -> str:
    status = manifest_status(item)
    if status == "missing":
        return "离线"
    if status == "filtered_rename":
        return "已筛除"
    if status == "selected":
        return "可复制"
    return "未勾选"


def safe_basename(file_path: str) -> str:
    normalized = str(file_path or "").replace("\\", "/").rstrip("/")
    if not normalized:
        return ""
    return normalized.rsplit("/", 1)[-1]


def sanitize_relative_structure_path(source_path: str) -> str:
    """将任意 POSIX / Windows / UNC / 扩展长路径规范为安全的相对路径，严防目录穿越。"""
    raw = str(source_path or "").strip()
    if not raw:
        return ""
    # 处理 Windows 扩展长路径前缀 \\?\UNC\... 与 \\?\C:\...
    if raw.startswith("\\\\?\\UNC\\") or raw.startswith("//?/UNC/"):
        raw = raw[8:]
    elif raw.startswith("\\\\?\\") or raw.startswith("//?/"):
        raw = raw[4:]

    normalized = raw.replace("\\", "/")
    parts: list[str] = []
    for segment in normalized.split("/"):
        seg = segment.strip()
        if not seg or seg == ".":
            continue
        if seg == "..":
            # 严禁通过 .. 逃逸出目标目录
            continue
        # 处理 Windows 盘符，如 "C:" -> "C"
        if re.fullmatch(r"[A-Za-z]:", seg):
            seg = seg[0].upper()
        else:
            seg = seg.replace(":", "_")
        parts.append(seg)
    return os.path.join(*parts) if parts else ""


def destination_path_for_source(
    destination_root: str,
    source_path: str,
    preserve_structure: bool,
) -> str:
    root_abs = os.path.abspath(destination_root)
    if preserve_structure:
        rel = sanitize_relative_structure_path(source_path)
        if not rel:
            rel = safe_basename(source_path) or "unnamed_media"
        candidate = os.path.abspath(os.path.join(root_abs, rel))
    else:
        name = safe_basename(source_path) or "unnamed_media"
        name = name.replace(":", "_")
        if name in {".", ".."}:
            name = "unnamed_media"
        candidate = os.path.abspath(os.path.join(root_abs, name))

    # 二次兜底校验：确保目标路径严格位于 destination_root 内部
    try:
        if os.path.commonpath([root_abs, candidate]) != root_abs or candidate == root_abs:
            fallback_name = safe_basename(source_path).replace(":", "_") or "unnamed_media"
            candidate = os.path.abspath(os.path.join(root_abs, fallback_name))
    except ValueError:
        fallback_name = safe_basename(source_path).replace(":", "_") or "unnamed_media"
        candidate = os.path.abspath(os.path.join(root_abs, fallback_name))
    return candidate


def is_same_file(path_a: str, path_b: str) -> bool:
    if not path_a or not path_b:
        return False
    try:
        if os.path.exists(path_a) and os.path.exists(path_b):
            return os.path.samefile(path_a, path_b)
    except OSError:
        pass
    real_a = os.path.normcase(os.path.realpath(path_a))
    real_b = os.path.normcase(os.path.realpath(path_b))
    return real_a == real_b


def _path_key_case_insensitive(path_str: str) -> str:
    return os.path.abspath(path_str).replace("\\", "/").casefold()


def _source_parent_segments(source_path: str) -> list[str]:
    normalized = str(source_path or "").replace("\\", "/")
    parts = [p for p in normalized.split("/") if p and p not in {".", ".."}]
    if len(parts) <= 1:
        return []
    parents = []
    for seg in parts[:-1]:
        clean = re.sub(r"[:\\/*?\"<>|]+", "_", seg).strip(" ._")
        if clean:
            parents.append(clean)
    return parents


@dataclass(frozen=True)
class TargetConflictGroup:
    target_path: str
    items: tuple[dict, ...]


def detect_target_conflicts(
    selected_items: list[dict],
    media_destination: str,
    preserve_structure: bool,
) -> list[TargetConflictGroup]:
    """检测多个不同源路径映射到同一目标路径的冲突（按大小写不敏感规则，兼容 APFS/NTFS）。"""
    buckets: dict[str, list[dict]] = {}
    first_target: dict[str, str] = {}
    for item in selected_items:
        source_path = item.get("path", "")
        if not source_path:
            continue
        target = destination_path_for_source(media_destination, source_path, preserve_structure)
        key = _path_key_case_insensitive(target)
        buckets.setdefault(key, []).append(item)
        first_target.setdefault(key, target)

    conflicts: list[TargetConflictGroup] = []
    for key, group in buckets.items():
        distinct_sources = {
            os.path.normcase(os.path.abspath(it.get("path", "")))
            for it in group
        }
        if len(distinct_sources) > 1:
            conflicts.append(
                TargetConflictGroup(target_path=first_target[key], items=tuple(group))
            )
    return conflicts


def plan_copy_targets(
    selected_items: list[dict],
    media_destination: str,
    preserve_structure: bool,
    conflict_resolution: str = "dedupe",
) -> list[dict]:
    """
    为所有待拷贝素材计算最终 targetPath。
    - preserve_structure=True 或无冲突：直接使用规范路径。
    - conflict_resolution == "preserve_structure"：切换为保留目录结构。
    - conflict_resolution == "dedupe"：对冲突文件自动加最近父目录前缀（若仍冲突则加 _2/_3 序号），
      同时避让本批中已有非冲突目标文件名。
    """
    effective_preserve = preserve_structure or (conflict_resolution == "preserve_structure")
    planned: list[dict] = []

    raw_targets: list[str] = [
        destination_path_for_source(media_destination, item.get("path", ""), effective_preserve)
        for item in selected_items
    ]

    key_counts: dict[str, int] = {}
    for target in raw_targets:
        key = _path_key_case_insensitive(target)
        key_counts[key] = key_counts.get(key, 0) + 1

    # 先占住所有非冲突目标路径（大小写不敏感）
    used_keys: set[str] = {
        key for key, count in key_counts.items() if count == 1
    }

    for item, target in zip(selected_items, raw_targets):
        key = _path_key_case_insensitive(target)
        entry = dict(item)
        entry["plannedTargetPath"] = target
        entry["renamedFromConflict"] = False

        if key_counts[key] > 1 and not effective_preserve and conflict_resolution == "dedupe":
            target_dir = os.path.dirname(target)
            base_name = os.path.basename(target)
            stem, ext = os.path.splitext(base_name)
            parents = _source_parent_segments(item.get("path", ""))

            chosen_path: str | None = None
            # 优先使用最近 1~2 级父目录前缀（如 CardA__C0001.MP4）
            for depth in (1, 2):
                if len(parents) >= depth:
                    prefix = "__".join(parents[-depth:])
                    candidate = os.path.join(target_dir, f"{prefix}__{base_name}")
                    cand_key = _path_key_case_insensitive(candidate)
                    if cand_key not in used_keys:
                        chosen_path = candidate
                        used_keys.add(cand_key)
                        break

            # 若父目录名也相同，则追加递增序号
            if chosen_path is None:
                prefix_part = f"{parents[-1]}__" if parents else ""
                idx = 2
                while True:
                    candidate = os.path.join(target_dir, f"{prefix_part}{stem}_{idx}{ext}")
                    cand_key = _path_key_case_insensitive(candidate)
                    if cand_key not in used_keys:
                        chosen_path = candidate
                        used_keys.add(cand_key)
                        break
                    idx += 1

            entry["plannedTargetPath"] = chosen_path
            entry["renamedFromConflict"] = True
        else:
            used_keys.add(key)

        planned.append(entry)

    return planned


# ---------------------------------------------------------------------------
# Pure Python Streaming .prproj Parser
# ---------------------------------------------------------------------------


@dataclass
class _SequenceRecord:
    uid: str
    name: str
    track_group_refs: list[str]


@dataclass
class _MasterClipRecord:
    uid: str
    name: str
    clip_refs: list[str]


@dataclass
class _SubClipRecord:
    obj_id: str
    name: str
    clip_ref: str | None
    master_clip_uid: str | None


@dataclass
class _MediaRecord:
    uid: str
    title: str
    file_path: str
    relative_path: str
    infinite: bool


_TARGET_TOP_TAGS = frozenset(
    {
        "Sequence",
        "MasterClip",
        "VideoTrackGroup",
        "AudioTrackGroup",
        "VideoClipTrack",
        "AudioClipTrack",
        "VideoClipTrackItem",
        "AudioClipTrackItem",
        "SubClip",
        "VideoClip",
        "AudioClip",
        "VideoMediaSource",
        "AudioMediaSource",
        "VideoSequenceSource",
        "AudioSequenceSource",
        "Media",
    }
)


class PremiereProject:
    """纯 Python 流式解析的 Premiere Pro 工程对象。"""

    def __init__(self, project_path: str | Path) -> None:
        self.project_path = str(project_path)
        self.sequences: dict[str, _SequenceRecord] = {}
        self.master_clips: dict[str, _MasterClipRecord] = {}
        self.video_track_groups: dict[str, list[str]] = {}
        self.audio_track_groups: dict[str, list[str]] = {}
        self.video_clip_tracks: dict[str, list[str]] = {}
        self.audio_clip_tracks: dict[str, list[str]] = {}
        self.video_track_items: dict[str, str] = {}
        self.audio_track_items: dict[str, str] = {}
        self.sub_clips: dict[str, _SubClipRecord] = {}
        self.video_clips: dict[str, str] = {}
        self.audio_clips: dict[str, str] = {}
        self.video_media_sources: dict[str, str] = {}
        self.audio_media_sources: dict[str, str] = {}
        self.video_sequence_sources: dict[str, str] = {}
        self.audio_sequence_sources: dict[str, str] = {}
        self.media: dict[str, _MediaRecord] = {}

        self._parse_project_file(self.project_path)

    def _open_xml_stream(self, path_str: str):
        if not os.path.exists(path_str):
            raise ProjectParseError(f"工程文件不存在：{path_str}")
        if os.path.isdir(path_str):
            raise ProjectParseError(f"所选路径是文件夹而非 .prproj 文件：{path_str}")

        try:
            with open(path_str, "rb") as probe:
                head = probe.read(64)
        except OSError as exc:
            raise ProjectParseError(f"无法读取工程文件：{exc}") from exc

        if not head:
            raise ProjectParseError("工程文件为空，无法解析。")

        if head.startswith(GZIP_MAGIC):
            # 确认 gzip 完整性并在流式解析期间捕获损坏错误
            return gzip.open(path_str, "rb"), True

        stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
        if not stripped.startswith(b"<"):
            raise ProjectParseError("文件不是有效的 Premiere 工程文件（既非 gzip 压缩包，也非有效 XML）。")
        return open(path_str, "rb"), False

    def _parse_project_file(self, path_str: str) -> None:
        stream, is_gzip = self._open_xml_stream(path_str)
        try:
            with stream:
                buffered = io.BufferedReader(stream, buffer_size=512 * 1024)
                root: ET.Element | None = None
                depth = 0
                target_tags = _TARGET_TOP_TAGS
                for event, elem in ET.iterparse(buffered, events=("start", "end")):
                    if event == "start":
                        if depth == 0:
                            root = elem
                        depth += 1
                        continue

                    # event == "end"
                    depth -= 1
                    if depth == 1:
                        raw_tag = elem.tag
                        tag = raw_tag.rsplit("}", 1)[1] if "}" in raw_tag else raw_tag
                        if tag in target_tags:
                            self._ingest_top_level_element(elem, tag)
                        elem.clear()
                        if root is not None:
                            root.clear()
        except (gzip.BadGzipFile, zlib.error, EOFError) as exc:
            if is_gzip:
                raise ProjectParseError(f"工程文件 gzip 数据已损坏或截断，无法解压：{exc}") from exc
            raise ProjectParseError(f"工程文件读取中断：{exc}") from exc
        except ET.ParseError as exc:
            raise ProjectParseError(f"工程文件 XML 格式错误，无法解析：{exc}") from exc
        except OSError as exc:
            raise ProjectParseError(f"读取工程文件时发生 I/O 错误：{exc}") from exc

    def _ingest_top_level_element(self, elem: ET.Element, tag: str | None = None) -> None:
        if tag is None:
            tag = _local_tag(elem.tag)
        attrib = elem.attrib

        if tag == "Sequence":
            uid = attrib.get("ObjectUID") or attrib.get("ObjectID")
            if not uid:
                return
            name = _direct_child_text(elem, "Name") or _descendant_text(elem, "Name") or uid
            track_group_refs: list[str] = []
            for node in elem.iter():
                if _local_tag(node.tag) == "TrackGroup":
                    ref = _first_attr_value(node, "Second", ("ObjectRef", "ObjectURef"))
                    if ref:
                        track_group_refs.append(ref)
            self.sequences[uid] = _SequenceRecord(
                uid=uid,
                name=name,
                track_group_refs=track_group_refs,
            )
            return

        if tag == "MasterClip":
            uid = attrib.get("ObjectUID") or attrib.get("ObjectID")
            if not uid:
                return
            name = _direct_child_text(elem, "Name") or _descendant_text(elem, "Name")
            clip_refs = _extract_attr_values(elem, "Clip", ("ObjectRef", "ObjectURef"))
            self.master_clips[uid] = _MasterClipRecord(
                uid=uid,
                name=name,
                clip_refs=clip_refs,
            )
            return

        if tag == "VideoTrackGroup":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            if obj_id:
                self.video_track_groups[obj_id] = _extract_attr_values(
                    elem, "Track", ("ObjectURef", "ObjectRef")
                )
            return

        if tag == "AudioTrackGroup":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            if obj_id:
                self.audio_track_groups[obj_id] = _extract_attr_values(
                    elem, "Track", ("ObjectURef", "ObjectRef")
                )
            return

        if tag == "VideoClipTrack":
            item_refs = self._extract_track_item_refs(elem)
            for key in (attrib.get("ObjectUID"), attrib.get("ObjectID")):
                if key:
                    self.video_clip_tracks[key] = item_refs
            return

        if tag == "AudioClipTrack":
            item_refs = self._extract_track_item_refs(elem)
            for key in (attrib.get("ObjectUID"), attrib.get("ObjectID")):
                if key:
                    self.audio_clip_tracks[key] = item_refs
            return

        if tag == "VideoClipTrackItem":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            sub_ref = _first_attr_value(elem, "SubClip", ("ObjectRef", "ObjectURef"))
            if obj_id and sub_ref:
                self.video_track_items[obj_id] = sub_ref
            return

        if tag == "AudioClipTrackItem":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            sub_ref = _first_attr_value(elem, "SubClip", ("ObjectRef", "ObjectURef"))
            if obj_id and sub_ref:
                self.audio_track_items[obj_id] = sub_ref
            return

        if tag == "SubClip":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            if not obj_id:
                return
            self.sub_clips[obj_id] = _SubClipRecord(
                obj_id=obj_id,
                name=_direct_child_text(elem, "Name") or _descendant_text(elem, "Name"),
                clip_ref=_first_attr_value(elem, "Clip", ("ObjectRef", "ObjectURef")),
                master_clip_uid=_first_attr_value(elem, "MasterClip", ("ObjectURef", "ObjectRef")),
            )
            return

        if tag == "VideoClip":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            source_ref = self._extract_clip_source_ref(elem)
            if obj_id and source_ref:
                self.video_clips[obj_id] = source_ref
            return

        if tag == "AudioClip":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            source_ref = self._extract_clip_source_ref(elem)
            if obj_id and source_ref:
                self.audio_clips[obj_id] = source_ref
            return

        if tag == "VideoMediaSource":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            media_uid = _first_attr_value(elem, "Media", ("ObjectURef", "ObjectRef"))
            if obj_id and media_uid:
                self.video_media_sources[obj_id] = media_uid
            return

        if tag == "AudioMediaSource":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            media_uid = _first_attr_value(elem, "Media", ("ObjectURef", "ObjectRef"))
            if obj_id and media_uid:
                self.audio_media_sources[obj_id] = media_uid
            return

        if tag == "VideoSequenceSource":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            seq_uid = _first_attr_value(elem, "Sequence", ("ObjectURef", "ObjectRef"))
            if obj_id and seq_uid:
                self.video_sequence_sources[obj_id] = seq_uid
            return

        if tag == "AudioSequenceSource":
            obj_id = attrib.get("ObjectID") or attrib.get("ObjectUID")
            seq_uid = _first_attr_value(elem, "Sequence", ("ObjectURef", "ObjectRef"))
            if obj_id and seq_uid:
                self.audio_sequence_sources[obj_id] = seq_uid
            return

        if tag == "Media":
            uid = attrib.get("ObjectUID") or attrib.get("ObjectID")
            if not uid:
                return
            actual = _direct_child_text(elem, "ActualMediaFilePath") or _descendant_text(elem, "ActualMediaFilePath")
            file_path = _direct_child_text(elem, "FilePath") or _descendant_text(elem, "FilePath")
            title = _direct_child_text(elem, "Title") or _descendant_text(elem, "Title")
            rel_path = _direct_child_text(elem, "RelativePath") or _descendant_text(elem, "RelativePath")
            infinite_text = _direct_child_text(elem, "Infinite") or _descendant_text(elem, "Infinite")
            preferred_path = actual or file_path
            record = _MediaRecord(
                uid=uid,
                title=title or safe_basename(preferred_path),
                file_path=preferred_path,
                relative_path=rel_path,
                infinite=infinite_text.lower() == "true",
            )
            self.media[uid] = record
            obj_id = attrib.get("ObjectID")
            if obj_id and obj_id != uid:
                self.media[obj_id] = record

    @staticmethod
    def _extract_track_item_refs(track_elem: ET.Element) -> list[str]:
        for node in track_elem.iter():
            if _local_tag(node.tag) == "ClipItems":
                refs = _extract_attr_values(node, "TrackItem", ("ObjectRef", "ObjectURef"))
                if refs:
                    return refs
        return _extract_attr_values(track_elem, "TrackItem", ("ObjectRef", "ObjectURef"))

    @staticmethod
    def _extract_clip_source_ref(clip_elem: ET.Element) -> str | None:
        inner_clip = _direct_child(clip_elem, "Clip")
        if inner_clip is not None:
            direct_source = _direct_child(inner_clip, "Source")
            if direct_source is not None:
                val = direct_source.attrib.get("ObjectRef") or direct_source.attrib.get("ObjectURef")
                if val:
                    return val
            nested_val = _first_attr_value(inner_clip, "Source", ("ObjectRef", "ObjectURef"))
            if nested_val:
                return nested_val
        return _first_attr_value(clip_elem, "Source", ("ObjectRef", "ObjectURef"))

    def _get_clip_source_ref(self, clip_ref: str | None) -> str | None:
        if not clip_ref:
            return None
        return self.video_clips.get(clip_ref) or self.audio_clips.get(clip_ref)

    def list_sequences(self) -> list[dict]:
        """列出工程中所有序列（兼容视频序列、纯音频序列等）。"""
        results: list[dict] = []
        seen: set[str] = set()

        for master_uid, master in self.master_clips.items():
            # 优先查视频 Clip，再查音频 Clip，并遍历所有 Clip 引用避免漏掉纯音频序列
            ordered_refs = [r for r in master.clip_refs if r in self.video_clips] + [
                r for r in master.clip_refs if r not in self.video_clips and r in self.audio_clips
            ]
            seq_uid: str | None = None
            for clip_ref in ordered_refs:
                source_ref = self._get_clip_source_ref(clip_ref)
                if not source_ref:
                    continue
                candidate = (
                    self.video_sequence_sources.get(source_ref)
                    or self.audio_sequence_sources.get(source_ref)
                )
                if candidate:
                    seq_uid = candidate
                    break
            if not seq_uid or seq_uid in seen:
                continue
            seen.add(seq_uid)
            seq_record = self.sequences.get(seq_uid)
            seq_name = (seq_record.name if seq_record else "") or master.name or seq_uid
            results.append(
                {
                    "uid": seq_uid,
                    "name": seq_name,
                    "masterClipUid": master_uid,
                }
            )

        results.sort(key=lambda item: (item["name"].casefold(), item["name"], item["uid"]))
        return results

    def _resolve_subclip_target(self, sub_clip: _SubClipRecord) -> tuple[str, object] | None:
        """
        解析 SubClip 指向的最终资源：
        - ("sequence", nested_sequence_uid)
        - ("media", (_MediaRecord, master_clip_name))
        - None（MOGRT / 合成素材 / 字幕 / 调整图层 / 悬空引用等，安全跳过不崩溃）
        """
        master = self.master_clips.get(sub_clip.master_clip_uid or "")
        master_name = master.name if master else sub_clip.name

        candidate_clip_refs: list[str] = []
        if sub_clip.clip_ref:
            candidate_clip_refs.append(sub_clip.clip_ref)
        if master:
            for ref in master.clip_refs:
                if ref not in candidate_clip_refs:
                    candidate_clip_refs.append(ref)

        for clip_ref in candidate_clip_refs:
            source_ref = self._get_clip_source_ref(clip_ref)
            if not source_ref:
                continue

            media_uid = (
                self.video_media_sources.get(source_ref)
                or self.audio_media_sources.get(source_ref)
            )
            if media_uid:
                media_rec = self.media.get(media_uid)
                if media_rec and media_rec.file_path:
                    return ("media", (media_rec, master_name))
                return None

            nested_seq_uid = (
                self.video_sequence_sources.get(source_ref)
                or self.audio_sequence_sources.get(source_ref)
            )
            if nested_seq_uid:
                return ("sequence", nested_seq_uid)

        return None

    def collect_sequence_media(
        self,
        sequence_uid: str,
        include_nested: bool = True,
    ) -> tuple[list[dict], int]:
        """收集指定序列使用到的全部外部文件素材，返回 (media_list, skipped_non_media_count)。"""
        if sequence_uid not in self.sequences:
            raise ProjectParseError(f"工程中未找到指定序列：{sequence_uid}")

        visited_sequences: set[str] = set()
        media_by_path: dict[str, dict] = {}
        skipped_non_media = 0

        def walk(uid: str) -> None:
            nonlocal skipped_non_media
            if uid in visited_sequences:
                return
            seq = self.sequences.get(uid)
            if seq is None:
                return
            visited_sequences.add(uid)

            # 收集该序列的所有视频轨和音频轨（兼容纯音频、纯视频、含字幕/数据轨）
            track_item_refs: list[tuple[str, str]] = []
            for tg_ref in seq.track_group_refs:
                if tg_ref in self.video_track_groups:
                    for track_uid in self.video_track_groups[tg_ref]:
                        for item_ref in self.video_clip_tracks.get(track_uid, ()):
                            track_item_refs.append(("video", item_ref))
                if tg_ref in self.audio_track_groups:
                    for track_uid in self.audio_track_groups[tg_ref]:
                        for item_ref in self.audio_clip_tracks.get(track_uid, ()):
                            track_item_refs.append(("audio", item_ref))

            for track_kind, item_ref in track_item_refs:
                sub_ref = (
                    self.video_track_items.get(item_ref)
                    if track_kind == "video"
                    else self.audio_track_items.get(item_ref)
                )
                if not sub_ref:
                    sub_ref = self.video_track_items.get(item_ref) or self.audio_track_items.get(item_ref)
                if not sub_ref:
                    skipped_non_media += 1
                    continue

                sub_clip = self.sub_clips.get(sub_ref)
                if sub_clip is None:
                    skipped_non_media += 1
                    continue

                resolved = self._resolve_subclip_target(sub_clip)
                if resolved is None:
                    skipped_non_media += 1
                    continue

                kind, value = resolved
                if kind == "sequence":
                    if include_nested and isinstance(value, str):
                        walk(value)
                    continue

                media_rec, master_name = value  # type: ignore[misc]
                assert isinstance(media_rec, _MediaRecord)
                if media_rec.file_path and media_rec.file_path not in media_by_path:
                    media_by_path[media_rec.file_path] = {
                        "path": media_rec.file_path,
                        "name": media_rec.title or safe_basename(media_rec.file_path),
                        "masterClipName": master_name or "",
                    }

        walk(sequence_uid)
        media_list = sorted(
            media_by_path.values(),
            key=lambda item: (item["path"].casefold(), item["path"]),
        )
        return media_list, skipped_non_media

    def build_sequence_media_manifest(
        self,
        sequence_uid: str,
        include_nested: bool = True,
        on_progress: Callable[[dict], None] | None = None,
    ) -> dict:
        seq = self.sequences.get(sequence_uid)
        if seq is None:
            raise ProjectParseError(f"工程中未找到指定序列：{sequence_uid}")

        if on_progress is not None:
            on_progress(
                {
                    "phase": "collect",
                    "determinate": False,
                    "percent": 0.0,
                    "message": f"正在分析序列「{seq.name}」的素材引用…",
                }
            )

        media_list, skipped_non_media = self.collect_sequence_media(
            sequence_uid,
            include_nested=include_nested,
        )

        total = len(media_list)
        if on_progress is not None:
            on_progress(
                {
                    "phase": "stat",
                    "determinate": total > 0,
                    "percent": 0.0,
                    "message": f"共发现 {total} 条素材，正在检查文件状态 (0/{total})…",
                }
            )

        items: list[dict | None] = [None] * total
        if total > 0:
            # 1) 快速检测未挂载的 macOS 卷（/Volumes/<VolName>），避免对离线卷做上百次无效 stat
            volume_mounted: dict[str, bool] = {}
            if sys.platform == "darwin":
                for entry in media_list:
                    sp = entry["path"]
                    if sp.startswith("/Volumes/"):
                        parts = sp.split("/", 3)
                        if len(parts) >= 3 and parts[2]:
                            vol_root = f"/Volumes/{parts[2]}"
                            if vol_root not in volume_mounted:
                                volume_mounted[vol_root] = os.path.exists(vol_root)

            # 2) 按父目录分组，便于目录级 os.scandir() 批量探测 + 多线程并发加速 NAS/SMB 检查
            groups: dict[str, list[tuple[int, dict]]] = {}
            fast_offline: list[tuple[int, dict]] = []
            for idx, entry in enumerate(media_list):
                sp = entry["path"]
                if not sp:
                    fast_offline.append((idx, entry))
                    continue
                if sys.platform == "darwin" and sp.startswith("/Volumes/"):
                    parts = sp.split("/", 3)
                    if len(parts) >= 3 and parts[2]:
                        vol_root = f"/Volumes/{parts[2]}"
                        if not volume_mounted.get(vol_root, True):
                            fast_offline.append((idx, entry))
                            continue
                parent_dir = os.path.dirname(sp)
                groups.setdefault(parent_dir, []).append((idx, entry))

            def _make_item(idx: int, entry: dict, *, missing: bool, is_dir: bool, size_bytes: int) -> dict:
                source_path = entry["path"]
                selected = not missing
                item = {
                    "id": f"media-{idx + 1}",
                    "name": entry.get("name") or safe_basename(source_path),
                    "path": source_path,
                    "sizeBytes": size_bytes,
                    "missing": missing,
                    "isDirectory": is_dir,
                    "filteredRename": False,
                    "selected": selected,
                }
                item["status"] = manifest_status(item)
                return item

            def _stat_single(source_path: str) -> tuple[bool, bool, int]:
                """单次 os.stat 获取 (missing, is_dir, size_bytes)，替代原先 3 次系统调用。"""
                try:
                    st = os.stat(source_path)
                except OSError:
                    return True, False, 0
                is_dir = stat_mod.S_ISDIR(st.st_mode)
                size_bytes = 0 if is_dir else normalize_size_bytes(st.st_size)
                return False, is_dir, size_bytes

            def _probe_group(parent_dir: str, group_entries: list[tuple[int, dict]]) -> list[tuple[int, dict]]:
                results: list[tuple[int, dict]] = []
                # 目录下 >= 2 个素材时优先用一次 os.scandir 批量拉取目录项，大幅减少 SMB/NAS 往返
                if parent_dir and len(group_entries) >= 2:
                    dir_entries_exact: dict[str, os.DirEntry] = {}
                    dir_entries_ci: dict[str, os.DirEntry] = {}
                    scandir_ok = False
                    try:
                        with os.scandir(parent_dir) as it:
                            for de in it:
                                dir_entries_exact[de.name] = de
                                norm_key = unicodedata.normalize("NFC", de.name).casefold()
                                dir_entries_ci.setdefault(norm_key, de)
                        scandir_ok = True
                    except (FileNotFoundError, NotADirectoryError):
                        # 整个目录都不存在，一次判定该目录下全部素材离线
                        for idx, entry in group_entries:
                            results.append((idx, _make_item(idx, entry, missing=True, is_dir=False, size_bytes=0)))
                        return results
                    except OSError:
                        scandir_ok = False

                    if scandir_ok:
                        for idx, entry in group_entries:
                            sp = entry["path"]
                            fname = os.path.basename(sp)
                            de = dir_entries_exact.get(fname)
                            if de is None:
                                norm_fname = unicodedata.normalize("NFC", fname).casefold()
                                de = dir_entries_ci.get(norm_fname)
                            if de is None:
                                results.append((idx, _make_item(idx, entry, missing=True, is_dir=False, size_bytes=0)))
                                continue
                            try:
                                st = de.stat(follow_symlinks=True)
                                is_dir = stat_mod.S_ISDIR(st.st_mode)
                                size_bytes = 0 if is_dir else normalize_size_bytes(st.st_size)
                                results.append((idx, _make_item(idx, entry, missing=False, is_dir=is_dir, size_bytes=size_bytes)))
                            except OSError:
                                missing, is_dir, size_bytes = _stat_single(sp)
                                results.append((idx, _make_item(idx, entry, missing=missing, is_dir=is_dir, size_bytes=size_bytes)))
                        return results

                # 单文件目录或 scandir 无权限时，使用单次 os.stat
                for idx, entry in group_entries:
                    missing, is_dir, size_bytes = _stat_single(entry["path"])
                    results.append((idx, _make_item(idx, entry, missing=missing, is_dir=is_dir, size_bytes=size_bytes)))
                return results

            checked = 0
            last_emit = 0.0

            def _report_checked(force: bool = False) -> None:
                nonlocal last_emit
                if on_progress is None or total <= 0:
                    return
                now = time.monotonic()
                if not force and (now - last_emit) < 0.08:
                    return
                last_emit = now
                pct = (checked / total) * 100.0
                on_progress(
                    {
                        "phase": "stat",
                        "determinate": True,
                        "percent": pct,
                        "message": f"正在检查素材状态 {checked}/{total} ({pct:.0f}%)",
                    }
                )

            for idx, entry in fast_offline:
                items[idx] = _make_item(idx, entry, missing=True, is_dir=False, size_bytes=0)
                checked += 1
            if fast_offline:
                _report_checked(force=True)

            if groups:
                max_workers = min(16, max(1, len(groups)))
                if max_workers == 1:
                    for pdir, gentries in groups.items():
                        for idx, built in _probe_group(pdir, gentries):
                            items[idx] = built
                            checked += 1
                        _report_checked(force=(checked == total))
                else:
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = [
                            pool.submit(_probe_group, pdir, gentries)
                            for pdir, gentries in groups.items()
                        ]
                        for fut in as_completed(futures):
                            for idx, built in fut.result():
                                items[idx] = built
                                checked += 1
                            _report_checked(force=(checked == total))

        final_items: list[dict] = [it for it in items if it is not None]

        return {
            "projectPath": self.project_path,
            "sequenceUid": sequence_uid,
            "sequenceName": seq.name,
            "includeNested": bool(include_nested),
            "skippedNonMedia": skipped_non_media,
            "totals": {
                "discovered": len(final_items),
                "selected": sum(1 for it in final_items if it["selected"]),
                "missing": sum(1 for it in final_items if it["missing"]),
                "filtered": sum(1 for it in final_items if it["filteredRename"]),
                "totalSizeBytes": sum(normalize_size_bytes(it.get("sizeBytes")) for it in final_items),
                "selectedSizeBytes": sum(
                    normalize_size_bytes(it.get("sizeBytes")) for it in final_items if it["selected"]
                ),
            },
            "items": final_items,
        }


_PROJECT_CACHE_LOCK = threading.Lock()
_PROJECT_CACHE_KEY: tuple[str, int, int] | None = None
_PROJECT_CACHE_OBJ: PremiereProject | None = None


def load_project(project_path: str | Path) -> PremiereProject:
    """加载并按 (路径, mtime_ns, size) 缓存最近解析的工程，避免选序列后再扫描重复解压 XML。"""
    global _PROJECT_CACHE_KEY, _PROJECT_CACHE_OBJ
    path_str = os.path.abspath(str(project_path))
    try:
        st = os.stat(path_str)
        cache_key = (path_str, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        cache_key = None

    if cache_key is not None:
        with _PROJECT_CACHE_LOCK:
            if _PROJECT_CACHE_KEY == cache_key and _PROJECT_CACHE_OBJ is not None:
                return _PROJECT_CACHE_OBJ

    proj = PremiereProject(project_path)
    if cache_key is not None:
        with _PROJECT_CACHE_LOCK:
            _PROJECT_CACHE_KEY = cache_key
            _PROJECT_CACHE_OBJ = proj
    return proj


def list_sequences(project_path: str | Path) -> list[dict]:
    return load_project(project_path).list_sequences()


def scan_sequence_media(
    project_path: str | Path,
    sequence_uid: str,
    include_nested: bool = True,
    on_progress: Callable[[dict], None] | None = None,
) -> dict:
    if on_progress is not None:
        on_progress(
            {
                "phase": "parse",
                "determinate": False,
                "percent": 0.0,
                "message": "正在读取并解析工程文件…",
            }
        )
    return load_project(project_path).build_sequence_media_manifest(
        sequence_uid,
        include_nested=include_nested,
        on_progress=on_progress,
    )


# ---------------------------------------------------------------------------
# Safe Atomic Packaging Copy Engine
# ---------------------------------------------------------------------------


def preflight_selected_media(
    selected_items: list[dict],
    cancel_event: threading.Event | None = None,
) -> tuple[str, str] | None:
    """
    在后台线程并发检查选中素材是否具备读权限（macOS 外置盘/网络盘权限预检）。
    返回第一个触发 PermissionError 的 (source_path, error_text)；正常返回 None。
    """
    candidates: list[str] = []
    for item in selected_items:
        source_path = item.get("path", "")
        if not item.get("selected") or item.get("missing") or not source_path:
            continue
        candidates.append(source_path)

    if not candidates:
        return None

    def _probe_one(source_path: str) -> tuple[str, str] | None:
        if cancel_event is not None and cancel_event.is_set():
            return None
        if os.path.isdir(source_path):
            return None
        try:
            with open(source_path, "rb") as handle:
                handle.read(1)
        except OSError as exc:
            if isinstance(exc, PermissionError) or is_permission_error_message(exc):
                return source_path, str(exc)
        return None

    if len(candidates) <= 4:
        for sp in candidates:
            if cancel_event is not None and cancel_event.is_set():
                raise CopyCancelledError("用户停止了打包任务。")
            res = _probe_one(sp)
            if res is not None:
                return res
        return None

    max_workers = min(12, len(candidates))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_probe_one, sp) for sp in candidates]
        for fut in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                raise CopyCancelledError("用户停止了打包任务。")
            res = fut.result()
            if res is not None:
                return res
    return None


def estimate_required_bytes(
    planned_items: list[dict],
    project_path: str,
    destination_dir: str,
    overwrite: bool,
) -> int:
    required = 0
    for item in planned_items:
        source_path = item.get("path", "")
        target_path = item.get("plannedTargetPath", "")
        if not source_path or not os.path.exists(source_path) or os.path.isdir(source_path):
            continue
        if target_path and is_same_file(source_path, target_path):
            continue
        if target_path and os.path.exists(target_path) and not overwrite:
            continue
        try:
            required += normalize_size_bytes(os.path.getsize(source_path))
        except OSError:
            required += normalize_size_bytes(item.get("sizeBytes"))

    if project_path and os.path.isfile(project_path):
        proj_target = os.path.join(
            destination_dir, PACKAGED_PROJECT_DIR_NAME, safe_basename(project_path)
        )
        if not (os.path.exists(proj_target) and not overwrite) and not is_same_file(project_path, proj_target):
            try:
                required += normalize_size_bytes(os.path.getsize(project_path))
            except OSError:
                pass
    return required


def check_disk_space(destination_dir: str, required_bytes: int) -> tuple[bool, int, int]:
    """检查目标目录所在卷的剩余空间，返回 (sufficient, free_bytes, required_bytes)。"""
    probe_dir = os.path.abspath(destination_dir)
    while not os.path.exists(probe_dir):
        parent = os.path.dirname(probe_dir)
        if parent == probe_dir:
            break
        probe_dir = parent
    try:
        usage = shutil.disk_usage(probe_dir)
    except OSError:
        return True, 0, required_bytes
    return usage.free >= required_bytes, int(usage.free), int(required_bytes)


def make_partial_path(target_path: str) -> str:
    parent = os.path.dirname(target_path)
    base = os.path.basename(target_path)
    return os.path.join(parent, f".{base}.{os.getpid()}.{threading.get_ident()}{PARTIAL_SUFFIX}")


def cleanup_partial_file(partial_path: str) -> None:
    if not partial_path:
        return
    try:
        if os.path.lexists(partial_path):
            os.unlink(partial_path)
    except OSError:
        pass


def copy_file_atomic(
    source_path: str,
    target_path: str,
    *,
    cancel_event: threading.Event | None = None,
    on_chunk: Callable[[int], None] | None = None,
    active_partials: set[str] | None = None,
    active_partials_lock: threading.Lock | None = None,
    chunk_size: int = COPY_CHUNK_SIZE,
) -> int:
    """
    将 source_path 原子复制到 target_path：
    - 始终先写入临时 `.packager-partial` 文件，完成后 `os.replace` 原子替换；
    - 任何异常或取消均只安全清理临时文件，严禁删除原有 target_path！
    """
    if os.path.isdir(source_path):
        raise IsADirectoryError(errno.EISDIR, "源路径是文件夹（目录型素材包），暂不支持按单文件直接复制", source_path)

    temp_target_path = make_partial_path(target_path)
    if active_partials is not None:
        if active_partials_lock is not None:
            with active_partials_lock:
                active_partials.add(temp_target_path)
        else:
            active_partials.add(temp_target_path)

    copied_bytes = 0
    replaced = False
    try:
        with open(source_path, "rb") as src_handle, open(temp_target_path, "wb") as dst_handle:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise CopyCancelledError("用户停止了打包任务。")
                chunk = src_handle.read(chunk_size)
                if not chunk:
                    break
                dst_handle.write(chunk)
                copied_bytes += len(chunk)
                if on_chunk is not None:
                    on_chunk(len(chunk))
        try:
            shutil.copystat(source_path, temp_target_path)
        except OSError:
            pass
        os.replace(temp_target_path, target_path)
        replaced = True
        return copied_bytes
    finally:
        if not replaced:
            cleanup_partial_file(temp_target_path)
        if active_partials is not None:
            if active_partials_lock is not None:
                with active_partials_lock:
                    active_partials.discard(temp_target_path)
            else:
                active_partials.discard(temp_target_path)


def copy_project_file_atomic(
    project_path: str,
    destination: str,
    overwrite: bool,
    *,
    cancel_event: threading.Event | None = None,
    active_partials: set[str] | None = None,
    active_partials_lock: threading.Lock | None = None,
) -> dict:
    """原样原子复制 .prproj 工程副本到 Project/（不修改工程内路径）。"""
    project_dir = os.path.join(destination, PACKAGED_PROJECT_DIR_NAME)
    target_path = os.path.join(project_dir, safe_basename(project_path))
    result: dict = {
        "sourcePath": project_path,
        "targetPath": target_path,
        "name": safe_basename(project_path),
        "sizeBytes": 0,
        "status": "pending",
    }

    if not project_path or not os.path.exists(project_path):
        result["status"] = "missing"
        result["error"] = "工程文件不存在"
        return result

    try:
        result["sizeBytes"] = normalize_size_bytes(os.path.getsize(project_path))
    except OSError:
        result["sizeBytes"] = 0

    try:
        os.makedirs(project_dir, exist_ok=True)
        if is_same_file(project_path, target_path):
            result["status"] = "skipped"
            result["reason"] = "same_file"
            return result
        if os.path.exists(target_path) and not overwrite:
            result["status"] = "skipped"
            result["reason"] = "exists"
            return result
        copy_file_atomic(
            project_path,
            target_path,
            cancel_event=cancel_event,
            active_partials=active_partials,
            active_partials_lock=active_partials_lock,
        )
        result["status"] = "copied"
    except CopyCancelledError:
        result["status"] = "cancelled"
    except OSError as exc:
        result["status"] = "error"
        result["error"] = str(exc)
    return result


def execute_copy_package(
    manifest_payload: dict,
    destination: str,
    *,
    preserve_structure: bool,
    overwrite: bool,
    conflict_resolution: str = "dedupe",
    check_space: bool = True,
    run_preflight: bool = True,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict], None] | None = None,
    active_partials: set[str] | None = None,
    active_partials_lock: threading.Lock | None = None,
) -> dict:
    """执行完整打包复制任务并写入 media_copy_report.json。"""
    project_path = manifest_payload.get("projectPath", "")
    effective_preserve = preserve_structure or (conflict_resolution == "preserve_structure")
    media_destination = os.path.join(destination, PACKAGED_MEDIA_DIR_NAME)

    copied: list[dict] = []
    skipped: list[dict] = []
    missing: list[dict] = []
    filtered: list[dict] = []
    errors: list[dict] = []
    selected_raw: list[dict] = []

    for raw_item in manifest_payload.get("items", []):
        item = {
            "id": raw_item.get("id", ""),
            "name": raw_item.get("name", "") or safe_basename(raw_item.get("path", "")),
            "path": raw_item.get("path", ""),
            "sizeBytes": normalize_size_bytes(raw_item.get("sizeBytes")),
            "missing": bool(raw_item.get("missing")),
            "filteredRename": bool(raw_item.get("filteredRename")),
            "filteredKeywords": list(raw_item.get("filteredKeywords") or []),
            "selected": bool(raw_item.get("selected")) and not bool(raw_item.get("missing")),
        }
        if item["filteredRename"]:
            filtered.append(
                {
                    "sourcePath": item["path"],
                    "targetPath": destination_path_for_source(
                        media_destination, item["path"], effective_preserve
                    ),
                    "name": item["name"],
                    "sizeBytes": item["sizeBytes"],
                    "reason": "excluded_keyword",
                    "keywords": item["filteredKeywords"],
                }
            )
            continue
        if item["missing"] or not item["path"] or not os.path.exists(item["path"]):
            missing.append(
                {
                    "sourcePath": item["path"],
                    "targetPath": destination_path_for_source(
                        media_destination, item["path"], effective_preserve
                    ),
                    "name": item["name"],
                    "sizeBytes": item["sizeBytes"],
                }
            )
            continue
        if item["selected"]:
            selected_raw.append(item)

    # 规划目标路径（含扁平模式冲突重命名去重）
    planned_items = plan_copy_targets(
        selected_raw,
        media_destination,
        preserve_structure,
        conflict_resolution=conflict_resolution,
    )

    if run_preflight:
        if on_progress is not None:
            on_progress(
                {
                    "phase": "preflight",
                    "percent": 0.0,
                    "message": "正在检查素材盘访问权限与目标磁盘空间…",
                }
            )
        perm_fail = preflight_selected_media(planned_items, cancel_event=cancel_event)
        if perm_fail is not None:
            raise PreflightPermissionError(perm_fail[0], perm_fail[1])

    if check_space:
        required_bytes = estimate_required_bytes(
            planned_items, project_path, destination, overwrite
        )
        sufficient, free_bytes, req_bytes = check_disk_space(destination, required_bytes)
        if not sufficient:
            raise InsufficientDiskSpaceError(free_bytes, req_bytes, destination)

    os.makedirs(destination, exist_ok=True)
    os.makedirs(media_destination, exist_ok=True)

    total_items = len(planned_items)
    total_bytes = sum(item["sizeBytes"] for item in planned_items)
    bytes_done = 0
    actual_written_bytes = 0
    processed_items = 0
    start_time = time.monotonic()
    last_emit = 0.0

    def emit_progress(force: bool = False, current_name: str = "") -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.12:
            return
        last_emit = now
        if total_bytes > 0:
            percent = (bytes_done / total_bytes) * 100.0
        elif total_items > 0:
            percent = (processed_items / total_items) * 100.0
        else:
            percent = 100.0
        percent = max(0.0, min(percent, 100.0))

        elapsed = max(now - start_time, 0.001)
        speed_bps = actual_written_bytes / elapsed if actual_written_bytes > 0 else 0.0
        remaining_bytes = max(total_bytes - bytes_done, 0)
        eta_sec = (remaining_bytes / speed_bps) if speed_bps > 0 and remaining_bytes > 0 else None

        speed_part = f"  {format_speed(speed_bps)}" if speed_bps > 0 else ""
        eta_part = f"  剩余 {format_eta(eta_sec)}" if eta_sec is not None else ""
        message = (
            f"打包进度 {percent:.1f}%  {processed_items}/{total_items} 条  "
            f"{format_bytes(bytes_done)} / {format_bytes(total_bytes)}{speed_part}{eta_part}"
        )
        on_progress(
            {
                "phase": "copy",
                "percent": percent,
                "message": message,
                "speedBps": speed_bps,
                "etaSeconds": eta_sec,
                "currentName": current_name,
            }
        )

    emit_progress(force=True)

    cancelled = False
    cancel_reason: str | None = None

    for item in planned_items:
        source_path = item["path"]
        target_path = item["plannedTargetPath"]
        size_bytes = item["sizeBytes"]
        renamed_from_conflict = bool(item.get("renamedFromConflict"))

        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            cancel_reason = "用户停止了打包任务。"
            break

        file_copied_so_far = 0
        try:
            # os.makedirs 放在单文件异常捕获内部，避免单个异常中断整批任务
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            if is_same_file(source_path, target_path):
                skipped.append(
                    {
                        "sourcePath": source_path,
                        "targetPath": target_path,
                        "name": item["name"],
                        "sizeBytes": size_bytes,
                        "reason": "same_file",
                    }
                )
                processed_items += 1
                bytes_done += size_bytes
                emit_progress(force=True, current_name=item["name"])
                continue

            if os.path.exists(target_path) and not overwrite:
                skipped.append(
                    {
                        "sourcePath": source_path,
                        "targetPath": target_path,
                        "name": item["name"],
                        "sizeBytes": size_bytes,
                        "reason": "exists",
                        "renamedFromConflict": renamed_from_conflict,
                    }
                )
                processed_items += 1
                bytes_done += size_bytes
                emit_progress(force=True, current_name=item["name"])
                continue

            def _on_chunk(delta: int) -> None:
                nonlocal bytes_done, actual_written_bytes, file_copied_so_far
                file_copied_so_far += delta
                bytes_done += delta
                actual_written_bytes += delta
                emit_progress(force=False, current_name=item["name"])

            copied_bytes = copy_file_atomic(
                source_path,
                target_path,
                cancel_event=cancel_event,
                on_chunk=_on_chunk,
                active_partials=active_partials,
                active_partials_lock=active_partials_lock,
            )
            # 若实际读取字节与预估略有差异，对齐进度累计
            if size_bytes > file_copied_so_far:
                bytes_done += size_bytes - file_copied_so_far

            copied.append(
                {
                    "sourcePath": source_path,
                    "targetPath": target_path,
                    "name": item["name"],
                    "sizeBytes": copied_bytes,
                    "renamedFromConflict": renamed_from_conflict,
                }
            )
            processed_items += 1
            emit_progress(force=True, current_name=item["name"])
        except CopyCancelledError as exc:
            cancelled = True
            cancel_reason = str(exc)
            break
        except Exception as exc:  # noqa: BLE001
            # P0 铁律：异常分支严禁删除原本存在的 target_path！
            errors.append(
                {
                    "sourcePath": source_path,
                    "targetPath": target_path,
                    "name": item["name"],
                    "sizeBytes": size_bytes,
                    "error": str(exc),
                }
            )
            bytes_done = min(total_bytes, bytes_done + max(size_bytes - file_copied_so_far, 0))
            processed_items += 1
            emit_progress(force=True, current_name=item["name"])

    if not cancelled:
        bytes_done = total_bytes
        emit_progress(force=True)

    project_copy = None
    if not cancelled:
        project_copy = copy_project_file_atomic(
            project_path,
            destination,
            overwrite,
            cancel_event=cancel_event,
            active_partials=active_partials,
            active_partials_lock=active_partials_lock,
        )

    renamed_count = sum(1 for it in copied if it.get("renamedFromConflict"))
    report = {
        "projectPath": project_path,
        "sequenceUid": manifest_payload.get("sequenceUid", ""),
        "sequenceName": manifest_payload.get("sequenceName", ""),
        "includeNested": bool(manifest_payload.get("includeNested", True)),
        "destinationDir": destination,
        "mediaDir": media_destination,
        "projectDir": os.path.join(destination, PACKAGED_PROJECT_DIR_NAME),
        "preserveStructure": effective_preserve,
        "overwrite": overwrite,
        "conflictResolution": conflict_resolution,
        "cancelled": cancelled,
        "cancelReason": cancel_reason,
        "totals": {
            "discovered": len(manifest_payload.get("items", [])),
            "selected": len(planned_items),
            "copied": len(copied),
            "renamedFromConflict": renamed_count,
            "skipped": len(skipped),
            "missing": len(missing),
            "filtered": len(filtered),
            "errors": len(errors),
            "permissionErrors": sum(1 for it in errors if is_permission_error_message(it.get("error"))),
            "projectCopied": 1 if project_copy and project_copy.get("status") == "copied" else 0,
            "projectSkipped": 1 if project_copy and project_copy.get("status") == "skipped" else 0,
            "projectErrors": 1 if project_copy and project_copy.get("status") in {"missing", "error"} else 0,
            "discoveredSizeBytes": sum(
                normalize_size_bytes(it.get("sizeBytes")) for it in manifest_payload.get("items", [])
            ),
            "selectedSizeBytes": total_bytes,
            "copiedSizeBytes": sum(normalize_size_bytes(it.get("sizeBytes")) for it in copied),
        },
        "copied": copied,
        "skipped": skipped,
        "missing": missing,
        "filtered": filtered,
        "errors": errors,
        "projectFile": project_copy,
    }

    report_path = os.path.join(destination, "media_copy_report.json")
    temp_report = make_partial_path(report_path)
    try:
        with open(temp_report, "w", encoding="utf8") as report_handle:
            json.dump(report, report_handle, ensure_ascii=False, indent=2)
        os.replace(temp_report, report_path)
    except OSError:
        cleanup_partial_file(temp_report)
        with open(report_path, "w", encoding="utf8") as report_handle:
            json.dump(report, report_handle, ensure_ascii=False, indent=2)

    report["reportPath"] = report_path
    return report
