"""Standalone Kokoro TTS worker.

Runs under a full system Python (3.10-3.12) with the optional TTS packages on
PYTHONPATH. The packaged Distillery app uses this because its embedded Python
is frozen by PyInstaller and cannot reliably import runtime-installed deps.

Usage: python tts_worker.py <output.mp3>
Article text is read from stdin. Progress is emitted as JSON lines on stderr.
"""
import json
import re
import sys

SPLIT_PATTERN = r"\n+"


def count_segments(text):
    parts = re.split(SPLIT_PATTERN, text)
    return max(1, sum(1 for p in parts if p.strip()))


def generate_to_file(text, output_path, progress_cb=None):
    import io

    import numpy as np
    import soundfile as sf
    from kokoro import KPipeline

    pipeline = KPipeline(lang_code="a")
    total = count_segments(text)

    audio_chunks = []
    done = 0
    for _, _, audio in pipeline(text, voice="af_heart", speed=1.0, split_pattern=SPLIT_PATTERN):
        if audio is not None and len(audio) > 0:
            audio_chunks.append(audio)
            done += 1
            if progress_cb:
                progress_cb(done, total)

    if not audio_chunks:
        raise RuntimeError("TTS pipeline produced no audio output.")

    combined = np.concatenate(audio_chunks)

    buf = io.BytesIO()
    sf.write(buf, combined, samplerate=24000, format="MP3")
    buf.seek(0)

    with open(output_path, "wb") as f:
        f.write(buf.read())


def main():
    if len(sys.argv) != 2:
        print("usage: tts_worker.py <output.mp3>", file=sys.stderr)
        return 2

    output_path = sys.argv[1]
    text = sys.stdin.read()

    def progress(done, total):
        print(json.dumps({"done": done, "total": total}), file=sys.stderr, flush=True)

    try:
        generate_to_file(text, output_path, progress)
    except Exception as e:  # surfaced to the parent process as the request error
        print(f"error: {e}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
