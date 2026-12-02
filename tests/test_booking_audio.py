import base64
import io
from pathlib import Path
import tempfile
import unittest
import wave

class BookingAudioTests(unittest.TestCase):
    def test_all_rooms_have_distinct_complete_recordings(self):
        from app import server

        bank = server.booking_recordings()
        performances = set()
        for number, name in enumerate(server.ROOM_NAMES, 1):
            for voice in ("male", "female"):
                with self.subTest(room=number, voice=voice):
                    phrase = bank[f"{voice}/{number:02}.pcm"]
                    self.assertGreater(len(phrase), 24000)
                    self.assertNotIn(phrase, performances)
                    performances.add(phrase)
                    clip = server.order_alert_wav(str(number), voice)
                    self.assertEqual(server.order_alert_wav(name, voice), clip)
                    self.assertEqual(server.order_alert_wav(f"{number:02}", voice), clip)
                    with wave.open(io.BytesIO(clip)) as audio:
                        self.assertEqual(audio.getparams()[:3], (1, 2, 24000))
                        raw = audio.readframes(audio.getnframes())
                    self.assertEqual(raw, bytes(9600) + bytes(14400).join([phrase] * 3))
                    with wave.open(io.BytesIO(server.order_alert_wav(str(number), voice, True))) as combined:
                        self.assertEqual(combined.readframes(combined.getnframes()), server.radar_samples(24000, 1).tobytes() + raw)
        self.assertEqual(len(performances), 30)

    def test_host_verified_release_includes_the_same_voice_bank(self):
        from scripts.deploy.build_application import build_application
        from scripts.deploy.release import verify_release

        source = Path(__file__).resolve().parents[1]
        revision = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "app.tar.gz"
            build_application(source, revision, archive)
            content = verify_release(archive, revision)
        marker = b'BUNDLED_BOOKING_AUDIO = b"' + base64.b64encode((source / "app/booking-voices.zip").read_bytes()) + b'"'
        self.assertIn(marker, content["app/server.py"])
