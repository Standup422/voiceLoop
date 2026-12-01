"""Tests for voice-kokoro.py's pure helpers (no model, no audio). The kokoro imports
live inside main(), so the module loads under any Python."""

import importlib.util
import os
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
_ROOT = Path(__file__).resolve().parent.parent
_DEV = os.environ.get("VOICELOOP_SRC") or ((_ROOT / ".dev-source").read_text().strip()
                                           if (_ROOT / ".dev-source").exists() else "")
_DEV_COPY = Path(_DEV).expanduser() / "voice-kokoro.py" if _DEV else None
SCRIPT = Path(os.environ.get("VOICE_KOKORO") or   # a developer's canonical copy if set, else scripts/
              (_DEV_COPY if _DEV_COPY and _DEV_COPY.exists() else _ROOT / "scripts" / "voice-kokoro.py"))
spec = importlib.util.spec_from_file_location("voice_kokoro", SCRIPT)
vk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vk)


class Helpers(unittest.TestCase):
    def test_to_dir_fails_loudly_without_kokoro(self):
        """voice benchmark needs a clear failure (exit 1), never the `say` fallback that
        playback uses: a benchmark speaker must be the voice it claims to be."""
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        old = vk.MODELS
        vk.MODELS = Path(d.name) / "missing"
        try:
            self.assertEqual(vk.to_dir(d.name, ["Hello there."], "af_heart", 1.0), 1)
        finally:
            vk.MODELS = old
        self.assertEqual(os.listdir(d.name), [])

    def test_sentences_keep_punctuation(self):
        self.assertEqual(vk.sentences("Yes, I see it. Say switch to Acme! Ready?  "),
                         ["Yes, I see it.", "Say switch to Acme!", "Ready?"])
        self.assertEqual(vk.sentences(""), [])
        self.assertEqual(vk.sentences("No end punctuation"), ["No end punctuation"])

    # First sound waits for the whole FIRST chunk to be synthesized (measured 2026-11-25:
    # 1.34 s for a short first sentence, 2.47 s for a 26-word one). So a long first
    # sentence is split at its first comma; everything after is synthesized while it plays.
    LONG = ("I looked at the listener log, and the problem was that the shared file made every "
            "session's reply look like yours. The rest is on screen.")

    def test_long_first_sentence_splits_at_first_comma(self):
        self.assertEqual(vk.chunks(self.LONG), [
            "I looked at the listener log,",
            "and the problem was that the shared file made every session's reply look like yours.",
            "The rest is on screen."])

    def test_short_first_sentence_is_not_split(self):
        self.assertEqual(vk.chunks("Yes, I see it. Ready?"), ["Yes, I see it.", "Ready?"])

    def test_only_the_first_sentence_is_split(self):
        later = "Done. " + self.LONG
        self.assertEqual(vk.chunks(later), ["Done."] + vk.sentences(self.LONG))

    def test_no_comma_or_comma_too_early_stays_whole(self):
        no_comma = "This sentence is long enough to count but it has no comma anywhere in it at all."
        self.assertEqual(vk.chunks(no_comma), [no_comma])
        early = "Yes, this sentence is long enough to count and its only comma comes after one word."
        self.assertEqual(vk.chunks(early), [early])

    def test_chunks_lose_no_words(self):
        for t in (self.LONG, "Yes, I see it.", "", "a, b, c d e f g h i j k l m n o p, q."):
            self.assertEqual(" ".join(vk.chunks(t)).split(), t.split())

    def test_lang_from_voice_prefix(self):
        self.assertEqual(vk.lang_for("bf_emma"), "en-gb")
        self.assertEqual(vk.lang_for("bm_george"), "en-gb")
        self.assertEqual(vk.lang_for("af_heart"), "en-us")



class Serve(unittest.TestCase):
    """--serve, the warm worker voice-talk.py keeps running. A fake model: no Kokoro needed."""

    class FakeModel:
        def create(self, text, voice, speed, lang):
            if text == "FAIL.":
                raise RuntimeError("synthesis failed")
            return text, 24000

    class FakeSF:
        @staticmethod
        def write(path, samples, rate):
            Path(path).write_text(samples)

    def run_serve(self, *requests, load=None):
        import io
        import json
        out = io.StringIO()
        inp = io.StringIO("".join(json.dumps(r) + "\n" if isinstance(r, dict) else r for r in requests))
        code = vk.serve(inp, out, load=load or (lambda: (self.FakeModel(), self.FakeSF)))
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def folder(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name

    def test_ready_then_one_answer_per_request(self):
        a, b = self.folder(), self.folder()
        code, msgs = self.run_serve({"dir": a, "lines": ["One.", "Two."]}, "not json\n",
                                    {"dir": b, "lines": ["Three."], "voice": "af_heart"})
        self.assertEqual((code, msgs), (0, [{"ready": True}, {"done": 2}, {"error": "bad request"}, {"done": 1}]))
        self.assertEqual(Path(a, "1.wav").read_text(), "Two.")
        self.assertEqual(sorted(os.listdir(a)), ["0.wav", "1.wav"])   # no .part files left behind

    def test_a_failed_line_is_skipped(self):
        d = self.folder()
        _, msgs = self.run_serve({"dir": d, "lines": ["One.", "FAIL.", "Three."]})
        self.assertEqual(msgs[1], {"done": 2})
        self.assertEqual(sorted(os.listdir(d)), ["0.wav", "2.wav"])   # voice-talk.py says the gap

    def test_a_gone_folder_stops_the_work(self):
        _, msgs = self.run_serve({"dir": "/nonexistent/voiceloop", "lines": ["One."]})
        self.assertEqual(msgs[1], {"done": 0})

    def test_no_model_says_so_and_exits(self):
        def broken():
            raise FileNotFoundError("kokoro-v1.0.onnx")
        code, msgs = self.run_serve(load=broken)
        self.assertEqual(code, 1)
        self.assertIn("kokoro-v1.0.onnx", msgs[0]["error"])


MODEL = vk.MODELS / "kokoro-v1.0.onnx"


@unittest.skipUnless(MODEL.exists() and os.environ.get("VOICELOOP_SLOW"), "set VOICELOOP_SLOW=1 (needs the Kokoro model)")
class ServeReal(unittest.TestCase):
    def test_the_real_worker_makes_wavs(self):
        import json
        import subprocess
        import tempfile
        import time
        import wave
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen([str(SCRIPT), "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
            try:
                self.assertEqual(json.loads(p.stdout.readline()), {"ready": True})
                t0 = time.time()
                p.stdin.write(json.dumps({"dir": d, "lines": ["Sure, I can do that."]}) + "\n")
                p.stdin.flush()
                self.assertEqual(json.loads(p.stdout.readline()), {"done": 1})
                warm = time.time() - t0
                with wave.open(os.path.join(d, "0.wav")) as w:
                    self.assertGreater(w.getnframes() / w.getframerate(), 0.5)
                self.assertLess(warm, 1.5, f"warm sentence took {warm:.2f}s")
            finally:
                p.stdin.close()
                p.wait(10)
                p.stdout.close()


if __name__ == "__main__":
    unittest.main()
