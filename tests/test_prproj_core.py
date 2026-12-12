#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import prproj_core as core
from prproj_gui import build_sequence_labels, filter_visible_manifest_items


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _build_sample_prproj_xml(
    media_a: str,
    media_b: str,
    nested_media: str,
    audio_only_media: str,
) -> str:
    """构造覆盖多版本标签、实体路径、嵌套/循环序列、纯音频序列、字幕轨、MOGRT/合成素材的工程 XML。"""
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<PremiereData Version="3">
  <Sequence ObjectUID="seq-main" ClassID="1" Version="7">
    <Name>Main Edit</Name>
    <TrackGroups Version="2">
      <TrackGroup Version="2" Index="0">
        <First>video-type-guid</First>
        <Second ObjectRef="tg-v-main"/>
      </TrackGroup>
      <TrackGroup Version="2" Index="1">
        <First>audio-type-guid</First>
        <Second ObjectRef="tg-a-main"/>
      </TrackGroup>
      <TrackGroup Version="2" Index="2">
        <First>caption-type-guid</First>
        <Second ObjectRef="tg-caption-ignored"/>
      </TrackGroup>
    </TrackGroups>
  </Sequence>

  <Sequence ObjectUID="seq-nested" ClassID="1" Version="7">
    <Name>Nested Comp</Name>
    <TrackGroups Version="2">
      <TrackGroup Version="2" Index="0">
        <First>video-type-guid</First>
        <Second ObjectRef="tg-v-nested"/>
      </TrackGroup>
    </TrackGroups>
  </Sequence>

  <Sequence ObjectUID="seq-audio-only" ClassID="1" Version="7">
    <Name>Audio Only Mix</Name>
    <TrackGroups Version="2">
      <TrackGroup Version="2" Index="0">
        <First>audio-type-guid</First>
        <Second ObjectRef="tg-a-only"/>
      </TrackGroup>
    </TrackGroups>
  </Sequence>

  <MasterClip ObjectUID="mc-seq-main" Version="1">
    <Name>Main Edit</Name>
    <Clips Version="1">
      <Clip Index="0" ObjectRef="clip-seq-main-v"/>
    </Clips>
  </MasterClip>
  <VideoClip ObjectID="clip-seq-main-v" Version="9">
    <Clip Version="22">
      <Source ObjectRef="src-seq-main-v"/>
    </Clip>
  </VideoClip>
  <VideoSequenceSource ObjectID="src-seq-main-v" Version="2">
    <Sequence ObjectURef="seq-main"/>
  </VideoSequenceSource>

  <MasterClip ObjectUID="mc-seq-nested" Version="1">
    <Name>Nested Comp</Name>
    <Clips Version="1">
      <Clip Index="0" ObjectRef="clip-seq-nested-v"/>
    </Clips>
  </MasterClip>
  <VideoClip ObjectID="clip-seq-nested-v" Version="9">
    <Clip Version="22">
      <Source ObjectRef="src-seq-nested-v"/>
    </Clip>
  </VideoClip>
  <VideoSequenceSource ObjectID="src-seq-nested-v" Version="2">
    <Sequence ObjectURef="seq-nested"/>
  </VideoSequenceSource>

  <MasterClip ObjectUID="mc-seq-audio-only" Version="1">
    <Name>Audio Only Mix</Name>
    <Clips Version="1">
      <Clip Index="0" ObjectRef="clip-seq-audio-only"/>
    </Clips>
  </MasterClip>
  <AudioClip ObjectID="clip-seq-audio-only" Version="9">
    <Clip Version="22">
      <Source ObjectRef="src-seq-audio-only"/>
    </Clip>
  </AudioClip>
  <AudioSequenceSource ObjectID="src-seq-audio-only" Version="2">
    <Sequence ObjectURef="seq-audio-only"/>
  </AudioSequenceSource>

  <!-- TrackGroups -->
  <VideoTrackGroup ObjectID="tg-v-main" Version="2">
    <Tracks Version="2">
      <Track Index="0" ObjectURef="trk-v-main"/>
    </Tracks>
  </VideoTrackGroup>
  <AudioTrackGroup ObjectID="tg-a-main" Version="2">
    <Tracks Version="2">
      <Track Index="0" ObjectURef="trk-a-main"/>
    </Tracks>
  </AudioTrackGroup>
  <CaptionTrackGroup ObjectID="tg-caption-ignored" Version="1">
    <Tracks Version="1">
      <Track Index="0" ObjectURef="trk-cap-1"/>
    </Tracks>
  </CaptionTrackGroup>

  <VideoTrackGroup ObjectID="tg-v-nested" Version="2">
    <Tracks Version="2">
      <Track Index="0" ObjectURef="trk-v-nested"/>
    </Tracks>
  </VideoTrackGroup>
  <AudioTrackGroup ObjectID="tg-a-only" Version="2">
    <Tracks Version="2">
      <Track Index="0" ObjectURef="trk-a-only"/>
    </Tracks>
  </AudioTrackGroup>

  <!-- ClipTracks -->
  <VideoClipTrack ObjectUID="trk-v-main" Version="4">
    <ClipTrack Version="4">
      <ClipItems Version="5">
        <TrackItems Version="2">
          <TrackItem Index="0" ObjectRef="ti-media-a"/>
          <TrackItem Index="1" ObjectRef="ti-nested-ref"/>
          <TrackItem Index="2" ObjectRef="ti-mogrt-synthetic"/>
          <TrackItem Index="3" ObjectRef="ti-dangling"/>
        </TrackItems>
      </ClipItems>
    </ClipTrack>
    <Track Version="5"/>
  </VideoClipTrack>

  <AudioClipTrack ObjectUID="trk-a-main" Version="4">
    <ClipTrack Version="4">
      <ClipItems Version="5">
        <TrackItems Version="2">
          <TrackItem Index="0" ObjectRef="ti-media-b"/>
        </TrackItems>
      </ClipItems>
    </ClipTrack>
    <AudioTrack Version="14"/>
  </AudioClipTrack>

  <VideoClipTrack ObjectUID="trk-v-nested" Version="4">
    <ClipTrack Version="4">
      <ClipItems Version="5">
        <TrackItems Version="2">
          <TrackItem Index="0" ObjectRef="ti-nested-media"/>
          <!-- 循环嵌套回 Main Edit，验证不会死循环 -->
          <TrackItem Index="1" ObjectRef="ti-cycle-back"/>
        </TrackItems>
      </ClipItems>
    </ClipTrack>
  </VideoClipTrack>

  <AudioClipTrack ObjectUID="trk-a-only" Version="4">
    <ClipTrack Version="4">
      <ClipItems Version="5">
        <TrackItems Version="2">
          <TrackItem Index="0" ObjectRef="ti-audio-only"/>
        </TrackItems>
      </ClipItems>
    </ClipTrack>
  </AudioClipTrack>

  <!-- TrackItems -->
  <VideoClipTrackItem ObjectID="ti-media-a" Version="5">
    <TrackItem Version="5"/>
    <SubClip ObjectRef="sc-media-a"/>
  </VideoClipTrackItem>
  <AudioClipTrackItem ObjectID="ti-media-b" Version="5">
    <TrackItem Version="5"/>
    <SubClip ObjectRef="sc-media-b"/>
  </AudioClipTrackItem>
  <VideoClipTrackItem ObjectID="ti-nested-ref" Version="5">
    <SubClip ObjectRef="sc-nested-ref"/>
  </VideoClipTrackItem>
  <VideoClipTrackItem ObjectID="ti-mogrt-synthetic" Version="5">
    <SubClip ObjectRef="sc-mogrt"/>
  </VideoClipTrackItem>
  <VideoClipTrackItem ObjectID="ti-dangling" Version="5">
    <SubClip ObjectRef="sc-does-not-exist"/>
  </VideoClipTrackItem>
  <VideoClipTrackItem ObjectID="ti-nested-media" Version="5">
    <SubClip ObjectRef="sc-nested-media"/>
  </VideoClipTrackItem>
  <VideoClipTrackItem ObjectID="ti-cycle-back" Version="5">
    <SubClip ObjectRef="sc-cycle-back"/>
  </VideoClipTrackItem>
  <AudioClipTrackItem ObjectID="ti-audio-only" Version="5">
    <SubClip ObjectRef="sc-audio-only"/>
  </AudioClipTrackItem>

  <!-- SubClips -->
  <SubClip ObjectID="sc-media-a" Version="4">
    <Clip ObjectRef="clip-media-a"/>
    <MasterClip ObjectURef="mc-media-a"/>
    <Name>Media A</Name>
  </SubClip>
  <SubClip ObjectID="sc-media-b" Version="4">
    <Clip ObjectRef="clip-media-b"/>
    <MasterClip ObjectURef="mc-media-b"/>
    <Name>Media B</Name>
  </SubClip>
  <SubClip ObjectID="sc-nested-ref" Version="4">
    <Clip ObjectRef="clip-seq-nested-v"/>
    <MasterClip ObjectURef="mc-seq-nested"/>
    <Name>Nested Comp</Name>
  </SubClip>
  <SubClip ObjectID="sc-mogrt" Version="4">
    <Clip ObjectRef="clip-mogrt"/>
    <MasterClip ObjectURef="mc-mogrt"/>
    <Name>Lower Third MOGRT</Name>
  </SubClip>
  <SubClip ObjectID="sc-nested-media" Version="4">
    <Clip ObjectRef="clip-nested-media"/>
    <MasterClip ObjectURef="mc-nested-media"/>
    <Name>Nested Media</Name>
  </SubClip>
  <SubClip ObjectID="sc-cycle-back" Version="4">
    <Clip ObjectRef="clip-seq-main-v"/>
    <MasterClip ObjectURef="mc-seq-main"/>
    <Name>Cycle Back</Name>
  </SubClip>
  <SubClip ObjectID="sc-audio-only" Version="4">
    <Clip ObjectRef="clip-audio-only"/>
    <MasterClip ObjectURef="mc-audio-only"/>
    <Name>Voice Over</Name>
  </SubClip>

  <!-- MasterClips & Clips & Sources & Media -->
  <MasterClip ObjectUID="mc-media-a" Version="1">
    <Name>Media A</Name>
    <Clips Version="1"><Clip Index="0" ObjectRef="clip-media-a"/></Clips>
  </MasterClip>
  <VideoClip ObjectID="clip-media-a" Version="9">
    <Clip Version="23"><Source ObjectRef="src-media-a"/></Clip>
  </VideoClip>
  <VideoMediaSource ObjectID="src-media-a" Version="2">
    <Media ObjectURef="media-a"/>
  </VideoMediaSource>
  <Media ObjectUID="media-a" Version="3">
    <Title>A&amp;B's Shot.mp4</Title>
    <ActualMediaFilePath>{_xml_escape(media_a)}</ActualMediaFilePath>
  </Media>

  <MasterClip ObjectUID="mc-media-b" Version="1">
    <Name>Media B</Name>
    <Clips Version="1"><Clip Index="0" ObjectRef="clip-media-b"/></Clips>
  </MasterClip>
  <AudioClip ObjectID="clip-media-b" Version="9">
    <Clip Version="23"><Source ObjectRef="src-media-b"/></Clip>
  </AudioClip>
  <AudioMediaSource ObjectID="src-media-b" Version="2">
    <Media ObjectURef="media-b"/>
  </AudioMediaSource>
  <Media ObjectUID="media-b" Version="3">
    <Title>SFX.wav</Title>
    <FilePath>{_xml_escape(media_b)}</FilePath>
  </Media>

  <!-- MOGRT / Synthetic source with no real MediaSource -->
  <MasterClip ObjectUID="mc-mogrt" Version="1">
    <Name>Lower Third</Name>
    <Clips Version="1"><Clip Index="0" ObjectRef="clip-mogrt"/></Clips>
  </MasterClip>
  <VideoClip ObjectID="clip-mogrt" Version="9">
    <Clip Version="23"><Source ObjectRef="src-synthetic-ae"/></Clip>
  </VideoClip>
  <SyntheticVideoSource ObjectID="src-synthetic-ae" Version="1"/>

  <MasterClip ObjectUID="mc-nested-media" Version="1">
    <Name>Nested Clip</Name>
    <Clips Version="1"><Clip Index="0" ObjectRef="clip-nested-media"/></Clips>
  </MasterClip>
  <VideoClip ObjectID="clip-nested-media" Version="9">
    <Clip Version="23"><Source ObjectRef="src-nested-media"/></Clip>
  </VideoClip>
  <VideoMediaSource ObjectID="src-nested-media" Version="2">
    <Media ObjectURef="media-nested"/>
  </VideoMediaSource>
  <Media ObjectUID="media-nested" Version="3">
    <Title>Nested.mov</Title>
    <ActualMediaFilePath>{_xml_escape(nested_media)}</ActualMediaFilePath>
  </Media>

  <MasterClip ObjectUID="mc-audio-only" Version="1">
    <Name>VO</Name>
    <Clips Version="1"><Clip Index="0" ObjectRef="clip-audio-only"/></Clips>
  </MasterClip>
  <AudioClip ObjectID="clip-audio-only" Version="9">
    <Clip Version="23"><Source ObjectRef="src-audio-only"/></Clip>
  </AudioClip>
  <AudioMediaSource ObjectID="src-audio-only" Version="2">
    <Media ObjectURef="media-audio-only"/>
  </AudioMediaSource>
  <Media ObjectUID="media-audio-only" Version="3">
    <Title>VO.wav</Title>
    <ActualMediaFilePath>{_xml_escape(audio_only_media)}</ActualMediaFilePath>
  </Media>
</PremiereData>
"""


class TestPrprojParser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="prproj_parse_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gzip_and_uncompressed_bom_multi_version_entities_nested_and_audio_only(self) -> None:
        media_dir = self.tmp / "R&D" / "Bob's \"Clips\""
        media_dir.mkdir(parents=True)
        media_a = media_dir / "A&B's Shot.mp4"
        media_b = self.tmp / "音频" / "SFX.wav"
        media_b.parent.mkdir(parents=True)
        nested_media = self.tmp / "nested_clip.mov"
        audio_only_media = self.tmp / "vo.wav"

        media_a.write_bytes(b"video-a-content")
        media_b.write_bytes(b"audio-b-content")
        nested_media.write_bytes(b"nested-content")
        audio_only_media.write_bytes(b"vo-content")

        xml_text = _build_sample_prproj_xml(
            str(media_a), str(media_b), str(nested_media), str(audio_only_media)
        )

        gz_proj = self.tmp / "project_gz.prproj"
        with gzip.open(gz_proj, "wb") as fh:
            fh.write(xml_text.encode("utf-8"))

        plain_proj = self.tmp / "project_plain_bom.prproj"
        plain_proj.write_bytes(b"\xef\xbb\xbf" + xml_text.encode("utf-8"))

        for proj_path in (gz_proj, plain_proj):
            seqs = core.list_sequences(proj_path)
            seq_uids = {s["uid"] for s in seqs}
            self.assertEqual(seq_uids, {"seq-main", "seq-nested", "seq-audio-only"})

            # 含嵌套序列 + 实体路径 + 循环防死锁 + 忽略 MOGRT / 悬空引用 / 字幕轨
            manifest_nested = core.scan_sequence_media(proj_path, "seq-main", include_nested=True)
            paths = {it["path"] for it in manifest_nested["items"]}
            self.assertEqual(paths, {str(media_a), str(media_b), str(nested_media)})
            self.assertEqual(manifest_nested["totals"]["missing"], 0)
            self.assertGreaterEqual(manifest_nested["skippedNonMedia"], 2)

            # 关闭嵌套序列时不含 nested_media
            manifest_flat = core.scan_sequence_media(proj_path, "seq-main", include_nested=False)
            self.assertEqual({it["path"] for it in manifest_flat["items"]}, {str(media_a), str(media_b)})

            # 纯音频序列（无 VideoTrackGroup）正常解析不报错
            manifest_audio = core.scan_sequence_media(proj_path, "seq-audio-only", include_nested=True)
            self.assertEqual([it["path"] for it in manifest_audio["items"]], [str(audio_only_media)])

    def test_corrupted_gzip_raises_parse_error(self) -> None:
        bad_gz = self.tmp / "corrupt.prproj"
        bad_gz.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xffCORRUPTED_DATA")
        with self.assertRaises(core.ProjectParseError):
            core.list_sequences(bad_gz)

    def test_non_xml_file_raises_parse_error(self) -> None:
        bad_bin = self.tmp / "not_xml.prproj"
        bad_bin.write_bytes(b"NOT A PREMIERE PROJECT FILE")
        with self.assertRaises(core.ProjectParseError):
            core.list_sequences(bad_bin)

    def test_parallel_scandir_manifest_and_progress_events(self) -> None:
        folder = self.tmp / "CardA"
        folder.mkdir()
        f1 = folder / "Clip01.mp4"
        f2 = folder / "Clip02.mp4"
        missing_in_same_folder = folder / "Clip03_missing.mp4"
        missing_dir_file = self.tmp / "NoSuchFolder" / "Clip04.mp4"
        f1.write_bytes(b"a" * 100)
        f2.write_bytes(b"b" * 250)

        xml_text = _build_sample_prproj_xml(
            str(f1), str(f2), str(missing_in_same_folder), str(missing_dir_file)
        )
        proj = self.tmp / "batch.prproj"
        proj.write_text(xml_text, encoding="utf-8")

        events: list[dict] = []
        manifest = core.scan_sequence_media(
            proj,
            "seq-main",
            include_nested=True,
            on_progress=events.append,
        )
        self.assertEqual(manifest["totals"]["discovered"], 3)
        self.assertEqual(manifest["totals"]["selected"], 2)
        self.assertEqual(manifest["totals"]["missing"], 1)
        self.assertEqual(manifest["totals"]["selectedSizeBytes"], 350)
        self.assertTrue(any(ev.get("phase") == "stat" and ev.get("determinate") for ev in events))
        self.assertEqual(events[-1]["percent"], 100.0)


class TestCopySafetyAndConflicts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="prproj_copy_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_p0_copy_failure_never_deletes_existing_target(self) -> None:
        src = self.tmp / "source.mp4"
        src.write_bytes(b"NEW_DATA_" * 1000)

        dest_dir = self.tmp / "out"
        media_dir = dest_dir / core.PACKAGED_MEDIA_DIR_NAME
        media_dir.mkdir(parents=True)
        existing_target = media_dir / "source.mp4"
        original_bytes = b"EXISTING_GOOD_OLD_TARGET_CONTENT"
        existing_target.write_bytes(original_bytes)

        proj = self.tmp / "demo.prproj"
        proj.write_bytes(b"<PremiereData/>")

        # 1) 直接在 copy_file_atomic 中途触发取消 -> 原目标文件必须完好无损，且不留临时文件
        cancel = threading.Event()

        def cancel_after_first_chunk(_delta: int) -> None:
            cancel.set()

        with self.assertRaises(core.CopyCancelledError):
            core.copy_file_atomic(
                str(src),
                str(existing_target),
                cancel_event=cancel,
                on_chunk=cancel_after_first_chunk,
                chunk_size=128,
            )
        self.assertTrue(existing_target.exists())
        self.assertEqual(existing_target.read_bytes(), original_bytes)
        self.assertEqual(list(media_dir.glob(f"*{core.PARTIAL_SUFFIX}")), [])

        # 2) 在 execute_copy_package 外层 except Exception 发生 I/O 失败 -> 严禁删掉 existing_target
        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": [
                {
                    "id": "media-1",
                    "name": "source.mp4",
                    "path": str(src),
                    "sizeBytes": src.stat().st_size,
                    "missing": False,
                    "filteredRename": False,
                    "selected": True,
                }
            ],
        }
        with mock.patch.object(core, "copy_file_atomic", side_effect=OSError("Simulated I/O failure")):
            report = core.execute_copy_package(
                manifest,
                str(dest_dir),
                preserve_structure=False,
                overwrite=True,
                run_preflight=False,
                check_space=False,
            )

        self.assertEqual(report["totals"]["errors"], 1)
        self.assertTrue(existing_target.exists(), "P0 回归失败：拷贝异常时误删了原有目标文件！")
        self.assertEqual(existing_target.read_bytes(), original_bytes)
        self.assertTrue(Path(report["reportPath"]).exists())

    def test_p0_flat_mode_filename_conflicts_detection_and_dedupe(self) -> None:
        card_a = self.tmp / "CardA"
        card_b = self.tmp / "CardB"
        card_c = self.tmp / "Cam2" / "CardA"
        for d in (card_a, card_b, card_c):
            d.mkdir(parents=True)

        f1 = card_a / "C0001.MP4"
        f2 = card_b / "C0001.MP4"
        f3 = card_c / "c0001.mp4"  # 大小写不同但在 APFS 冲突，且父目录也叫 CardA
        f1.write_bytes(b"from-card-a")
        f2.write_bytes(b"from-card-b")
        f3.write_bytes(b"from-cam2-card-a")

        items = [
            {"id": "m1", "name": "C0001.MP4", "path": str(f1), "sizeBytes": 11, "missing": False, "filteredRename": False, "selected": True},
            {"id": "m2", "name": "C0001.MP4", "path": str(f2), "sizeBytes": 11, "missing": False, "filteredRename": False, "selected": True},
            {"id": "m3", "name": "c0001.mp4", "path": str(f3), "sizeBytes": 16, "missing": False, "filteredRename": False, "selected": True},
        ]
        dest_dir = self.tmp / "out"
        media_dir = dest_dir / core.PACKAGED_MEDIA_DIR_NAME

        conflicts = core.detect_target_conflicts(items, str(media_dir), preserve_structure=False)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(len(conflicts[0].items), 3)

        proj = self.tmp / "edit.prproj"
        proj_bytes = b"<PremiereData><Media><FilePath>/Volumes/Original/C0001.MP4</FilePath></Media></PremiereData>"
        proj.write_bytes(proj_bytes)

        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": items,
        }
        report = core.execute_copy_package(
            manifest,
            str(dest_dir),
            preserve_structure=False,
            overwrite=False,
            conflict_resolution="dedupe",
            run_preflight=True,
            check_space=True,
        )

        self.assertEqual(report["totals"]["copied"], 3)
        self.assertEqual(report["totals"]["renamedFromConflict"], 3)
        self.assertEqual(report["totals"]["errors"], 0)
        targets = [c["targetPath"] for c in report["copied"]]
        self.assertEqual(len({t.casefold() for t in targets}), 3)
        contents = {Path(t).read_bytes() for t in targets}
        self.assertEqual(contents, {b"from-card-a", b"from-card-b", b"from-cam2-card-a"})

        # 验证 .prproj 原样拷贝（未重写路径）
        copied_proj = Path(report["projectFile"]["targetPath"])
        self.assertEqual(copied_proj.read_bytes(), proj_bytes)

    def test_p0_preserve_structure_sanitizes_windows_unc_and_traversal(self) -> None:
        root = str(self.tmp / "dest_media")
        samples = [
            r"C:\Footage\Day1\C0001.MP4",
            r"\\?\T:\Project\Clip.mov",
            r"\\?\UNC\NAS01\Media\Shot.mp4",
            "../../etc/passwd",
            "/Volumes/DiskA/../secret/clip.mov",
        ]
        root_abs = os.path.abspath(root)
        for sample in samples:
            target = core.destination_path_for_source(root, sample, preserve_structure=True)
            self.assertEqual(os.path.commonpath([root_abs, target]), root_abs)
            self.assertNotIn("..", Path(target).parts)
            self.assertNotIn(":", os.path.relpath(target, root_abs))

    def test_p0_same_file_guard_and_directory_source_isolation(self) -> None:
        dest_dir = self.tmp / "out"
        media_dir = dest_dir / core.PACKAGED_MEDIA_DIR_NAME
        media_dir.mkdir(parents=True)

        # 源 == 目标
        same_file = media_dir / "already_here.mp4"
        same_file.write_bytes(b"KEEP_ME_SAFE")

        # 目录型素材包
        bundle_dir = self.tmp / "some.bundle"
        bundle_dir.mkdir()

        # 正常文件
        good_file = self.tmp / "good.mp4"
        good_file.write_bytes(b"GOOD_BYTES")

        proj = self.tmp / "p.prproj"
        proj.write_bytes(b"<PremiereData/>")

        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": [
                {"id": "m1", "name": "already_here.mp4", "path": str(same_file), "sizeBytes": 12, "missing": False, "filteredRename": False, "selected": True},
                {"id": "m2", "name": "some.bundle", "path": str(bundle_dir), "sizeBytes": 0, "missing": False, "filteredRename": False, "selected": True},
                {"id": "m3", "name": "good.mp4", "path": str(good_file), "sizeBytes": 10, "missing": False, "filteredRename": False, "selected": True},
            ],
        }
        report = core.execute_copy_package(
            manifest,
            str(dest_dir),
            preserve_structure=False,
            overwrite=True,
            run_preflight=True,
            check_space=True,
        )

        self.assertEqual(report["totals"]["skipped"], 1)
        self.assertEqual(report["skipped"][0]["reason"], "same_file")
        self.assertEqual(same_file.read_bytes(), b"KEEP_ME_SAFE")
        self.assertEqual(report["totals"]["errors"], 1)
        self.assertEqual(report["totals"]["copied"], 1)
        self.assertEqual((media_dir / "good.mp4").read_bytes(), b"GOOD_BYTES")
        self.assertTrue(Path(report["reportPath"]).exists())

    def test_p0_disk_space_check_raises_cleanly(self) -> None:
        src = self.tmp / "big.mov"
        src.write_bytes(b"x" * 2048)
        proj = self.tmp / "p.prproj"
        proj.write_bytes(b"<PremiereData/>")

        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": [
                {"id": "m1", "name": "big.mov", "path": str(src), "sizeBytes": 2048, "missing": False, "filteredRename": False, "selected": True},
            ],
        }
        fake_usage = shutil._ntuple_diskusage(total=10000, used=9500, free=500)
        with mock.patch("shutil.disk_usage", return_value=fake_usage):
            with self.assertRaises(core.InsufficientDiskSpaceError):
                core.execute_copy_package(
                    manifest,
                    str(self.tmp / "out"),
                    preserve_structure=False,
                    overwrite=False,
                    run_preflight=False,
                    check_space=True,
                )

    def test_p0_makedirs_error_isolated_per_file_and_report_written(self) -> None:
        good_src = self.tmp / "good.mp4"
        good_src.write_bytes(b"OK_CONTENT")
        bad_src = self.tmp / "sub" / "bad.mp4"
        bad_src.parent.mkdir()
        bad_src.write_bytes(b"BAD_CONTENT")
        proj = self.tmp / "p.prproj"
        proj.write_bytes(b"<PremiereData/>")

        dest_dir = self.tmp / "out"
        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": [
                {"id": "m1", "name": "bad.mp4", "path": str(bad_src), "sizeBytes": 11, "missing": False, "filteredRename": False, "selected": True},
                {"id": "m2", "name": "good.mp4", "path": str(good_src), "sizeBytes": 10, "missing": False, "filteredRename": False, "selected": True},
            ],
        }

        real_makedirs = os.makedirs

        def flaky_makedirs(path, mode=0o777, exist_ok=False):
            if str(path).endswith(str(bad_src.parent).lstrip("/")):
                raise OSError("Simulated mkdir error")
            return real_makedirs(path, mode=mode, exist_ok=exist_ok)

        with mock.patch("os.makedirs", side_effect=flaky_makedirs):
            report = core.execute_copy_package(
                manifest,
                str(dest_dir),
                preserve_structure=True,
                overwrite=False,
                run_preflight=False,
                check_space=False,
            )

        self.assertEqual(report["totals"]["errors"], 1)
        self.assertEqual(report["totals"]["copied"], 1)
        self.assertTrue(Path(report["reportPath"]).exists())

    def test_dedupe_avoids_existing_non_colliding_target_names(self) -> None:
        # 已有非冲突文件叫 CardA__C0001.MP4，冲突的 CardA/C0001.MP4 去重时不能撞上它
        items = [
            {"id": "m1", "name": "CardA__C0001.MP4", "path": "/vol/Other/CardA__C0001.MP4", "sizeBytes": 10},
            {"id": "m2", "name": "C0001.MP4", "path": "/vol/CardA/C0001.MP4", "sizeBytes": 10},
            {"id": "m3", "name": "C0001.MP4", "path": "/vol/CardB/C0001.MP4", "sizeBytes": 10},
        ]
        planned = core.plan_copy_targets(items, str(self.tmp / "Media"), preserve_structure=False, conflict_resolution="dedupe")
        targets = [p["plannedTargetPath"] for p in planned]
        self.assertEqual(len({t.casefold() for t in targets}), 3)

    def test_preflight_permission_error_aborts_before_copy(self) -> None:
        src = self.tmp / "locked.mp4"
        src.write_bytes(b"SECRET")
        proj = self.tmp / "p.prproj"
        proj.write_bytes(b"<PremiereData/>")
        manifest = {
            "projectPath": str(proj),
            "sequenceUid": "s1",
            "sequenceName": "Seq",
            "includeNested": True,
            "items": [
                {"id": "m1", "name": "locked.mp4", "path": str(src), "sizeBytes": 6, "missing": False, "filteredRename": False, "selected": True},
            ],
        }
        with mock.patch("builtins.open", side_effect=PermissionError(1, "Operation not permitted", str(src))):
            with self.assertRaises(core.PreflightPermissionError):
                core.execute_copy_package(
                    manifest,
                    str(self.tmp / "out"),
                    preserve_structure=False,
                    overwrite=False,
                    run_preflight=True,
                    check_space=False,
                )
        self.assertFalse((self.tmp / "out").exists())


class TestGuiHelpers(unittest.TestCase):
    def test_exclude_keywords_do_not_hide_missing_media(self) -> None:
        items = [
            {"id": "1", "missing": False, "filteredRename": False},
            {"id": "2", "missing": True, "filteredRename": False},
            {"id": "3", "missing": False, "filteredRename": True},
        ]
        # 有排除词但未勾选隐藏离线 -> 离线项必须保留可见！
        visible_keep_missing = filter_visible_manifest_items(items, ["Rename"], hide_missing=False)
        self.assertEqual([it["id"] for it in visible_keep_missing], ["1", "2"])

        # 勾选隐藏离线 -> 才隐藏离线项
        visible_hide_missing = filter_visible_manifest_items(items, ["Rename"], hide_missing=True)
        self.assertEqual([it["id"] for it in visible_hide_missing], ["1"])

    def test_sequence_labels_and_formatters(self) -> None:
        labels = build_sequence_labels(
            [
                {"uid": "11111111-aaaa", "name": "Main"},
                {"uid": "22222222-bbbb", "name": "Main-V2"},
                {"uid": "33333333-cccc", "name": "Cut"},
                {"uid": "44444444-dddd", "name": "Cut"},
            ]
        )
        self.assertIn("[主序列]", labels[0])
        self.assertIn("派生自 Main", labels[1])
        self.assertIn("33333333", labels[2])
        self.assertIn("44444444", labels[3])
        self.assertEqual(core.format_bytes(1024 * 1024), "1.00 MB")
        self.assertEqual(core.format_eta(65), "01:05")
        self.assertEqual(core.normalize_dropped_path("file:///Users/test/a%20b.prproj"), "/Users/test/a b.prproj")


if __name__ == "__main__":
    unittest.main()
