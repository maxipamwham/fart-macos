from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/backend'))
import archive_settings
import media_support as media
import registration
import unified_inbox


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start = self.root / 'frame_001.jpg'
        self.binary = self.root / 'ffmpeg'
        self.binary.write_text('test')
        self.binary.chmod(0o700)
        pref = patch.object(media, 'PREFERENCE', self.root / 'media.json')
        pref.start()
        self.addCleanup(pref.stop)

    def test_optional_decoder_validation_and_removal(self):
        with self.assertRaisesRegex(ValueError, 'ffprobe'):
            media.select(self.binary)
        probe = self.binary.with_name('ffprobe')
        probe.write_text('test')
        probe.chmod(0o700)
        with patch.object(subprocess, 'check_output', return_value='other program'):
            with self.assertRaisesRegex(ValueError, 'verify'):
                media.select(self.binary)
        self.assertIsNone(media.selection())
        with patch.object(subprocess, 'check_output', side_effect=['ffmpeg version 9', 'ffprobe version 9']):
            media.select(self.binary)
        self.assertEqual(media.external(probe=True), str(probe))
        probe.write_text('updated probe')
        with self.assertRaisesRegex(ValueError, 'changed'):
            media.external(probe=True)
        self.assertEqual(media.external(), str(self.binary))
        self.binary.write_text('new version')
        with self.assertRaisesRegex(ValueError, 'changed'):
            media.external()
        media.select(None)
        self.assertIsNone(media.selection())
        self.assertTrue(self.binary.exists())

    def test_native_first(self):
        with patch.object(media, 'native', side_effect=lambda *a, **k: self.start.touch()), \
                patch.object(media, 'external') as external:
            media.sample('clip.mov', self.root, 2)
            external.assert_not_called()

    def test_fallback_clears_partial_frames(self):
        self.start.touch()
        with patch.object(media, 'native', side_effect=OSError), patch.object(subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'Storage & tools'):
                media.sample('clip.mov', self.root, 2)
            self.assertFalse(self.start.exists())
            run.assert_not_called()
            with patch.object(media, 'external', return_value=str(self.binary)):
                media.sample('clip.mov', self.root, 2)
                self.assertEqual(run.call_args.args[0][0], str(self.binary))

    def test_metadata_fallback_requires_authorized_probe(self):
        with patch.object(media, 'native', side_effect=OSError), patch.object(subprocess, 'check_output') as command:
            with self.assertRaisesRegex(ValueError, 'Storage & tools'):
                media.probe('archival.mkv')
            command.assert_not_called()
            with patch.object(media, 'external', return_value='/chosen/ffprobe'):
                command.return_value = '{"streams":[{"codec_type":"video"}]}'
                self.assertEqual(media.probe('archival.mkv')['streams'][0]['codec_type'], 'video')
                self.assertEqual(command.call_args.args[0][0], '/chosen/ffprobe')

    def test_silent_video_skips_transcription(self):
        with patch.object(media, 'native', return_value='{"streams":[{"codec_type":"video"}]}'), \
                patch.object(media, 'external') as external:
            self.assertIsNone(media.audio_samples('silent.mp4'))
            external.assert_not_called()

    def test_native_audio_to_whisper(self):
        def native(action, source, *args, **kwargs):
            if action == 'probe':
                return '{"streams":[{"codec_type":"audio"}]}'
            self.assertEqual(action, 'audio')
            args[0].write_bytes(bytes.fromhex('0080 0000 0040'))
        import video_live_workers
        from unittest.mock import Mock
        whisper = Mock()
        whisper.transcribe.return_value = {"segments":[]}
        with patch.dict(sys.modules, mlx_whisper=whisper), patch.object(media, 'native', native), \
                patch.object(media, 'external') as external:
            video_live_workers.transcribe('recording.m4a')
            samples = whisper.transcribe.call_args.args[0]
            self.assertEqual(samples.tolist(), [-1, 0, 0.5])
            self.assertEqual(str(samples.dtype), 'float32')
            external.assert_not_called()

    def test_external_audio_after_incomplete_decode(self):
        def decode(command, **kwargs):
            self.assertEqual(command[0], '/chosen/ffmpeg')
            command[-1].write_bytes(b'12')
        with patch.object(media, 'probe', return_value={'streams':[{'codec_type':'audio'}]}), \
                patch.object(media, 'native', side_effect=OSError), \
                patch.object(media, 'external', return_value='/chosen/ffmpeg'), \
                patch.object(subprocess, 'run', side_effect=decode):
            with media.speech_pcm('legacy.ogg') as output:
                self.assertEqual(output.read_bytes(), b'12')
            self.assertFalse(output.exists())

    def test_tiled_heic_reports_full_dimensions(self):
        info = b'{"streams":[{"codec_name":"hevc","width":512,"height":512}],"stream_groups":[{"type":"Tile Grid","components":[{"width":1086,"height":1448}]}]}'
        with patch.object(media, 'native', side_effect=OSError), patch.object(media, 'external_probe', return_value=media.json.loads(info)):
            self.assertEqual(media.heif_details('photo.heic'), (1086, 1448))

    def test_heic_registration_without_decoder(self):
        source = self.root / 'Photo.HEIC'
        source.write_bytes(b'fixture')
        self.assertEqual(unified_inbox.kind(source), 'image')
        db = self.root / 'archive.db'
        archive_settings.write_archive(db)
        result = subprocess.CompletedProcess([], 0, b'{"streams":[{"codec_name":"hevc","width":8,"height":12}]}')
        with patch.object(media, 'native', side_effect=OSError), patch.object(media, 'external_probe', return_value=media.json.loads(result.stdout)):
            registration.register(db, source, 'image')
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute('SELECT format,width,height FROM image_details').fetchone(), ('HEIC',8,12))
        conn.close()
        with patch.object(media, 'native', side_effect=OSError):
            with self.assertRaisesRegex(ValueError, 'Storage & tools'):
                with media.image_path(source):
                    self.fail('no decoder')
        self.assertEqual(source.read_bytes(), b'fixture')
