import io
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import subtitle_fallback as fallback


PUT = (
    "DEBUG - Request: [192.0.2.1:49468 (Subnet)] PUT /library/metadata/1018/subtitles?"
    "key=%2Flibrary%2Fstreams%2F174183&codec=srt&language=ell&providerTitle=OpenSubtitles"
    "&hearingImpaired=0&forced=0 (4 live) #fb84 TLS GZIP Signed-in Token (test)"
)
ERROR = (
    "WARN - [Req#fb84/RemoteAssetFetcher] Fetch of https://metadata.provider.plex.tv/"
    "library/streams/1115255?X-Plex-Api-Token=not-a-secret failed with code 500"
)
EMPTY = "DEBUG - [Req#fb84] Got a subtitle of 0 bytes."
REQUEST = fallback.Request("192.0.2.1", "1018", "el", "")
EVENT = fallback.Failure(REQUEST, "1115255")
SRT = "1\r\n00:00:02,300 --> 00:00:03,120\r\n\u0393\u03b5\u03b9\u03b1\r\n".encode()


def parse(*lines):
    parser = fallback.Parser()
    return [result for line in lines if (result := parser.feed(line))]


class LogTests(unittest.TestCase):
    def test_exact_provider_id_despite_interleaved_requests_and_accepted_put(self):
        actions = parse(
            PUT, PUT.replace("fb84", "f100").replace("ell", "eng"),
            "Completed: [192.0.2.1:49468] 200 PUT /library/metadata/1018/subtitles?key=17 #fb84",
            ERROR, EMPTY.replace("fb84", "f100"), EMPTY, EMPTY,
        )
        self.assertEqual(actions, [EVENT])
        self.assertNotIn("not-a-secret", repr(actions))

    def test_ignores_success_partial_events_and_other_origins(self):
        for lines in [
            (PUT, ERROR, EMPTY.replace("0 bytes", "200 bytes")),
            (PUT, EMPTY), (ERROR, EMPTY), (PUT, ERROR),
            (PUT, ERROR.replace("fb84", "ab12"), EMPTY),
            (PUT, ERROR.replace("500", "403"), EMPTY),
            (PUT, ERROR.replace("plex.tv", "example.com"), EMPTY),
            (PUT.replace("OpenSubtitles", "Other"), ERROR, EMPTY),
            (PUT.replace("Signed-in Token", "Anonymous"), ERROR, EMPTY),
        ]:
            with self.subTest(lines=lines):
                self.assertEqual(parse(*lines), [])

    def test_expires_and_preserves_flags(self):
        with patch.object(fallback.time, "monotonic", side_effect=[0, 121, 122]):
            self.assertEqual(parse(PUT, ERROR, EMPTY), [])
        result = parse(PUT.replace("forced=0", "forced=1").replace("ell", "eng"), ERROR, EMPTY)
        self.assertEqual(result[0].request, fallback.Request("192.0.2.1", "1018", "en", ".forced"))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.video = self.root / "film.mp4"
        self.video.write_bytes(b"video")
        self.target = self.root / "film.el.opensubtitles-1115255.srt"
        self.session = ET.fromstring("""
            <MediaContainer><Video ratingKey="1018">
             <Player platform="tvOS" address="192.0.2.1" product="Plex for Apple TV" userID="1" local="1"/>
             <Media><Part id="33"/></Media><Media><Part id="44" selected="1"/></Media>
            </Video></MediaContainer>""")
        self.item = ET.fromstring("""
            <Video type="movie" ratingKey="1018" librarySectionID="6">
              <Media><Part id="33" file="/other" size="5"/></Media>
              <Media><Part id="44" size="5"/></Media>
            </Video>""")
        self.part = self.item.find(".//Part[@id='44']")
        self.part.set("file", str(self.video))
        self.sections = ET.fromstring('<MediaContainer><Directory key="6"><Location/></Directory></MediaContainer>')
        self.sections.find(".//Location").set("path", str(self.root))
        self.plex = self.mock("PLEX")
        self.plex.xml.side_effect = {
            "/status/sessions": self.session, "/library/sections": self.sections,
        }.__getitem__
        self.metadata = self.mock("metadata_item_element")
        self.metadata.return_value = self.item
        self.download = self.mock("download_opensubtitles_file")
        self.download.return_value = (SRT, "srt", "ignored.srt", {})
        self.worker = fallback.Fallback()

    def mock(self, name):
        mocker = patch.object(fallback.server, name)
        self.addCleanup(mocker.stop)
        return mocker.start()

    def test_recovers_exact_part_once_and_verifies_plex_bytes(self):
        ET.SubElement(self.part, "Stream", streamType="3", key="/library/streams/55")
        self.plex.open.return_value = io.BytesIO(SRT)
        self.assertEqual(self.worker.recover(EVENT), "indexed")
        self.assertEqual(self.target.read_bytes(), SRT)
        self.assertEqual(self.video.read_bytes(), b"video")
        self.assertEqual(self.worker.recover(EVENT), "already saved")
        self.download.assert_called_once_with("1115255")
        self.plex.open.assert_called_once_with("/library/streams/55", timeout=5)

    def test_no_other_device_user_or_title(self):
        player = self.session.find(".//Player")
        for key, value in [
            ("platform", "iOS"), ("address", "192.0.2.5"), ("userID", "2"),
            ("product", "Plex Web"), ("local", "0"), ("relayed", "1")
        ]:
            original = player.attrib.copy()
            player.set(key, value)
            self.worker.recover(EVENT)
            player.attrib = original
        self.session.find("Video").set("ratingKey", "77")
        self.worker.recover(EVENT)
        self.download.assert_not_called()

    def test_skips_existing_or_unverified_media(self):
        self.target.write_bytes(b"original")
        self.worker.recover(EVENT)
        self.assertEqual(self.target.read_bytes(), b"original")
        self.target.unlink()
        self.part.set("deletedAt", "1")
        self.worker.recover(EVENT)
        self.part.set("deletedAt", "0")
        self.sections.find(".//Location").set("path", str(self.root / "outside"))
        self.worker.recover(EVENT)
        self.download.assert_not_called()

    def test_invalid_data_and_throttled_retries(self):
        for invalid in [b"", b"<html>failure</html>", b"00:02:00 -->", b"WEBVTT\n", b"\x00" + SRT]:
            self.assertFalse(fallback.valid_srt(invalid, "el"))
        self.download.return_value = (b"not a subtitle", "srt", None, {})
        self.assertIn("invalid", self.worker.recover(EVENT))
        self.assertIn("rate limit", self.worker.recover(EVENT))
        self.assertFalse(self.target.exists())
        self.download.assert_called_once()

    def test_video_replaced_during_download(self):
        def replace(file_id):
            self.video.write_bytes(b"new")
            return SRT, "srt", None, {}
        self.download.side_effect = replace
        self.assertIn("changed", self.worker.recover(EVENT))
        self.assertFalse(self.target.exists())

    def test_no_overwrite_at_publish_and_no_partial_files(self):
        self.target.write_bytes(b"existing")
        self.assertFalse(fallback.publish(self.target, SRT))
        self.assertEqual(self.target.read_bytes(), b"existing")
        with patch.object(fallback.os, "fsync", side_effect=OSError):
            with self.assertRaises(OSError):
                fallback.publish(self.target, SRT)
        self.assertEqual(list(self.root.glob(".subtitle-*")), [])

    @patch.object(fallback.time, "sleep")
    @patch.object(fallback, "indexed", side_effect=[False, False, False, True])
    def test_scans_only_the_movie_folder_when_not_already_indexed(self, indexed, sleep):
        self.assertEqual(self.worker.recover(EVENT), "indexed")
        self.plex.open.assert_called_once_with("/library/sections/6/refresh", params={"path": str(self.root)})
