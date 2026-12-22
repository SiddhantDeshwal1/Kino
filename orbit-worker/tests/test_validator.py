from __future__ import annotations

from pathlib import Path
import stat
import tempfile
import unittest

from orbit_worker.validator import compute_size_signature, validate_release


def _make_fake_ffprobe(directory: Path, mode: str = "valid") -> Path:
    script = directory / f"fake_ffprobe_{mode}.sh"
    if mode == "valid":
        body = (
            '#!/bin/sh\n'
            'echo \'{"streams":[{"index":0,"codec_type":"video","codec_name":"h264"},'
            '{"index":1,"codec_type":"audio","codec_name":"aac"}],'
            '"format":{"format_name":"matroska,webm"}}\'\n'
            'exit 0\n'
        )
    elif mode == "audio_only":
        body = (
            '#!/bin/sh\n'
            'echo \'{"streams":[{"index":0,"codec_type":"audio","codec_name":"aac"}],'
            '"format":{"format_name":"mp3"}}\'\n'
            'exit 0\n'
        )
    else:
        body = '#!/bin/sh\necho "Invalid data found when processing input" >&2\nexit 1\n'
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script


class ValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.complete = self.root / "complete"
        self.complete.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(parents=True)
        self.ffprobe_ok = str(_make_fake_ffprobe(self.bin_dir, "valid"))
        self.ffprobe_audio = str(_make_fake_ffprobe(self.bin_dir, "audio_only"))
        self.ffprobe_fail = str(_make_fake_ffprobe(self.bin_dir, "fail"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_accepts_valid_video_with_subtitles_and_metadata(self) -> None:
        rel = self.complete / "movies" / "Example.Movie.2024"
        rel.mkdir(parents=True)
        vid = rel / "Example.Movie.2024.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)
        srt = rel / "Example.Movie.2024.en.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
        srt.chmod(0o644)
        nfo = rel / "release.nfo"
        nfo.write_text("Release notes\n", encoding="utf-8")
        nfo.chmod(0o644)

        res = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertTrue(res.ok, res.errors)
        self.assertEqual(res.video_files, [vid])
        self.assertEqual(res.subtitle_files, [srt])
        self.assertEqual(res.ignored_files, [nfo])

    def test_rejects_symlinks(self) -> None:
        outside = self.root / "secret.mkv"
        outside.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        rel = self.complete / "movies" / "SymlinkRelease"
        rel.mkdir(parents=True)
        link = rel / "movie.mkv"
        link.symlink_to(outside)

        res = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("symlink" in e.lower() for e in res.errors))

    def test_rejects_executable_extension_and_exec_bit(self) -> None:
        rel = self.complete / "movies" / "BadRelease"
        rel.mkdir(parents=True)
        vid = rel / "movie.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o755)
        exe = rel / "codec_installer.exe"
        exe.write_bytes(b"MZpayload")
        exe.chmod(0o644)

        res = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("executable permission bit" in e.lower() for e in res.errors))
        self.assertTrue(any("executable/script extension" in e.lower() for e in res.errors))

    def test_rejects_zero_and_too_small_video(self) -> None:
        rel = self.complete / "movies" / "TinyRelease"
        rel.mkdir(parents=True)
        vid = rel / "tiny.mp4"
        vid.write_bytes(b"\x00" * 64)
        vid.chmod(0o644)

        res = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("too small" in e.lower() for e in res.errors))

    def test_rejects_malformed_and_audio_only_files(self) -> None:
        rel = self.complete / "movies" / "CorruptRelease"
        rel.mkdir(parents=True)
        vid = rel / "corrupt.mkv"
        vid.write_bytes(b"not a real mkv" * 200)
        vid.chmod(0o644)

        res_fail = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_fail
        )
        self.assertFalse(res_fail.ok)
        self.assertFalse(res_fail.unavailable)

        res_audio = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_audio
        )
        self.assertFalse(res_audio.ok)
        self.assertTrue(any("no video stream" in e.lower() for e in res_audio.errors))

    def test_rejects_disguised_elf_subtitle_and_unsupported_ext(self) -> None:
        rel = self.complete / "movies" / "DisguisedRelease"
        rel.mkdir(parents=True)
        vid = rel / "movie.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)
        bad_srt = rel / "movie.en.srt"
        bad_srt.write_bytes(b"\x7fELF\x02\x01\x01\x00fakebinary")
        bad_srt.chmod(0o644)
        bad_iso = rel / "disc.iso"
        bad_iso.write_bytes(b"iso data")
        bad_iso.chmod(0o644)

        res = validate_release(
            rel, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("executable header" in e.lower() for e in res.errors))
        self.assertTrue(any("unsupported file extension" in e.lower() for e in res.errors))

    def test_ffprobe_missing_marks_unavailable_fail_closed(self) -> None:
        rel = self.complete / "movies" / "ValidRelease"
        rel.mkdir(parents=True)
        vid = rel / "movie.mkv"
        vid.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        vid.chmod(0o644)

        res = validate_release(
            rel,
            allowed_root=self.complete,
            min_video_bytes=1024,
            ffprobe_bin=str(self.bin_dir / "nonexistent_ffprobe"),
        )
        self.assertFalse(res.ok)
        self.assertTrue(res.unavailable)

    def test_rejects_path_outside_allowed_root(self) -> None:
        outside = self.root / "escape.mkv"
        outside.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        outside.chmod(0o644)
        res = validate_release(
            outside, allowed_root=self.complete, min_video_bytes=1024, ffprobe_bin=self.ffprobe_ok
        )
        self.assertFalse(res.ok)
        self.assertTrue(any("outside allowed root" in e.lower() for e in res.errors))

    def test_size_signature_changes_when_file_grows(self) -> None:
        rel = self.complete / "movies" / "Growing"
        rel.mkdir(parents=True)
        vid = rel / "movie.mkv"
        vid.write_bytes(b"a" * 100)
        sig1 = compute_size_signature(rel)
        vid.write_bytes(b"a" * 200)
        sig2 = compute_size_signature(rel)
        self.assertNotEqual(sig1, sig2)
        self.assertEqual(sig2, compute_size_signature(rel))


if __name__ == "__main__":
    unittest.main()
