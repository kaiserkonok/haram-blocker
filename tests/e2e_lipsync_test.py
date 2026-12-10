#!/usr/bin/env python3
"""Lip-sync test: are lips and voice in step, as the viewer sees and hears them?

Usage: python tests/e2e_lipsync_test.py speech_file [--webaudio | --early]

Builds a test video: a black screen that flashes white every 2 s, and at
the very same moments a spoken word starts (silence in between). Like a
clapperboard. Plays it with the extension and the GPU helper, and measures:
  * when each white flash is drawn on the lip-sync picture
  * when each word reaches the speakers (the audio clock's own timestamp,
    which includes the browser's and the sound card's buffering)
The two must match within a frame or so, and the voice must come about 1 s
after the original (the cleaning delay).

--webaudio: the page takes the video into its own Web Audio graph on first
            play (like YouTube's "Stable Volume").
--busy:     the video starts by itself while the page is still loading and
            keeps the browser busy for 3 s (like YouTube); can be combined.
--late:     the page's own Web Audio graph exists from the start but only
            starts running 3 s after the video starts (YouTube on a fresh load).
--cold:     the page opens and the video starts by itself before the GPU
            helper is ready (like right after Chrome starts). The video must
            wait for its sound: every word heard, in step, nothing skipped,
            and the page must not see it paused or slowed.
--early:    the page makes the video element in script and takes it into its
            own Web Audio graph before putting it on the page.
"""

import functools
import http.server
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np
import wave
from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(ROOT, "extension")
DURATION = 18.0
FLASHES = [5, 7, 9, 11, 13, 15]
WORD_AT = 27.16  # a loud half second in the test speech recording
# Each page load gets its own small fixed offset: measured -50..+47 ms over
# repeated loads (it comes from how Chrome starts feeding the video's sound
# into Web Audio and stays the same for the whole video). That is about 1.5
# video frames, at the edge of what people notice (~45 ms voice early,
# ~125 ms voice late). Anything wrong in our own timing is 90 ms or more.
TOLERANCE_MS = 60

WEBAUDIO_ON_PLAY = """
document.getElementById('v').addEventListener('play', () => {
  if (window.__ac) return;
  const ac = (window.__ac = new AudioContext());
  const src = ac.createMediaElementSource(document.getElementById('v'));
  const comp = ac.createDynamicsCompressor();
  src.connect(comp); comp.connect(ac.destination);
});
"""
WEBAUDIO_EARLY = """
(() => {
  const old = document.getElementById('v');
  const v = document.createElement('video');
  for (const a of ['id', 'width', 'height', 'playsinline']) v.setAttribute(a, old.getAttribute(a) ?? '');
  const ac = (window.__ac = new AudioContext());
  const src = ac.createMediaElementSource(v);  // before it is on the page
  src.connect(ac.destination);
  v.src = 'test.webm';
  old.replaceWith(v);
})();
"""

# Like YouTube on a fresh page load: its own Web Audio graph ("Stable
# Volume") is created at once but stays suspended for a few seconds while the
# video already plays.
WEBAUDIO_LATE_START = """
(() => {
  const ac = (window.__ac = new AudioContext());
  ac.suspend();
  const src = ac.createMediaElementSource(document.getElementById('v'));
  const comp = ac.createDynamicsCompressor();
  src.connect(comp); comp.connect(ac.destination);
  document.getElementById('v').addEventListener('play', () => setTimeout(() => ac.resume(), 3000), { once: true });
})();
"""

# Like YouTube while its page is still loading: the video starts playing by
# itself while the page keeps the browser busy for a few seconds.
BUSY_LOAD = """
document.getElementById('v').play();
const until = performance.now() + 3000;
while (performance.now() < until) {}
"""

# Starts by itself at once; records what the page itself sees meanwhile.
COLD_START = """
const v = document.getElementById('v');
window.__seen = { pauses: 0, ratechanges: 0, rates: [], moved: null, t0: performance.now() };
v.addEventListener('pause', () => { if (!v.ended) __seen.pauses++; });  // a video that ends also reports a pause
v.addEventListener('ratechange', () => __seen.ratechanges++);
setInterval(() => {
  if (!__seen.rates.includes(v.playbackRate)) __seen.rates.push(v.playbackRate);
  if (__seen.moved === null && v.currentTime > 0.1) __seen.moved = performance.now() - __seen.t0;
}, 20);
v.play();
"""

# Records, on every screen refresh, whether the lip-sync picture is white.
WATCH_JS = """() => {
  window.__flashes = [];
  let was = false;
  const loop = (t) => {
    const c = document.querySelector('canvas[data-haram-blocker]');
    if (c && c.width && getComputedStyle(c).display === 'block') {
      const d = c.getContext('2d').getImageData(c.width >> 1, c.height >> 1, 1, 1).data;
      const white = d[0] > 200 && d[1] > 200 && d[2] > 200;
      if (white && !was) window.__flashes.push(t);
      was = white;
    }
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
}"""


def make_media(speech: str, out_dir: str, mode: str, busy: bool = False, flashes=FLASHES, cold=False) -> None:
    # The sound: silence, with the same half-second word starting exactly at
    # each flash (short fades, so each word has a crisp start).
    sr = 48000
    raw = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-nostdin", "-i", speech, "-f", "f32le", "-ac", "1", "-ar", str(sr), "-"],
        check=True, capture_output=True, timeout=60,
    ).stdout
    x = np.frombuffer(raw, dtype="<f4")
    word = x[int(WORD_AT * sr):int((WORD_AT + 0.5) * sr)] * 4
    ramp = int(0.002 * sr)
    word[:ramp] *= np.linspace(0, 1, ramp)
    word[-ramp * 10:] *= np.linspace(1, 0, ramp * 10)
    track = np.zeros(int(DURATION * sr), dtype="float32")
    for f in flashes:
        track[int(f * sr):int(f * sr) + len(word)] = word
    wav = os.path.join(out_dir, "words.wav")
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(track, -1, 1) * 32767).astype("<i2").tobytes())
    flash = "+".join(f"between(t,{f},{f}+0.1)" for f in flashes)
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-y", "-nostdin",
            "-f", "lavfi", "-i", f"color=black:size=640x360:rate=30:duration={DURATION}",
            "-i", wav,
            "-vf", f"drawbox=c=white:t=fill:enable='{flash}'",
            "-af", "aresample=48000,pan=stereo|c0=c0|c1=c0",
            "-c:v", "libvpx", "-b:v", "300k", "-c:a", "libopus",
            "-t", str(DURATION), os.path.join(out_dir, "test.webm"),
        ],
        check=True, timeout=120,
    )
    script = {"webaudio": WEBAUDIO_ON_PLAY, "early": WEBAUDIO_EARLY, "late": WEBAUDIO_LATE_START}.get(mode, "")
    if busy:
        script += BUSY_LOAD
    if cold:
        script += COLD_START
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write(
            "<!doctype html><html data-haram-blocker-test><body style='margin:0;background:#222'>"
            "<div style='position:relative;width:640px;height:360px'>"
            "<video id=v src=test.webm width=640 height=360 playsinline></video></div>"
            + (f"<script>{script}</script>" if script else "")
            + "</body></html>"
        )


def serve(directory: str) -> int:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


def main() -> int:
    speech = sys.argv[1]
    mode = next((m[2:] for m in sys.argv if m in ("--webaudio", "--early", "--late")), "plain")
    busy = "--busy" in sys.argv
    print("page:", mode, "(video starts while the page is busy loading)" if busy else "")
    work = tempfile.mkdtemp(prefix="hb-lips-")
    cold = "--cold" in sys.argv
    # Cold start: one more flash and word right at the start, which must not
    # be skipped while the video waits for its sound.
    expected = [0.5] + FLASHES if cold else FLASHES
    make_media(speech, work, mode, busy, expected, cold)
    port = serve(work)

    profile = os.path.join(work, "profile")
    os.makedirs(os.path.join(profile, "NativeMessagingHosts"))
    with open(os.path.join(profile, "NativeMessagingHosts", "com.haram_blocker.cleaner.json"), "w") as f:
        json.dump({
            "name": "com.haram_blocker.cleaner",
            "description": "Haram Blocker GPU helper (test)",
            "path": os.path.join(ROOT, "helper", "run.sh"),
            "type": "stdio",
            "allowed_origins": ["chrome-extension://dlhalfnkadcmncbhilghjipnpjmaaocb/"],
        }, f)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            profile,
            headless=True,
            executable_path=os.environ.get("HB_CHROMIUM") or None,
            env={**os.environ, "HB_LOG_DIR": os.path.join(work, "logs")},
            args=[
                f"--disable-extensions-except={EXT}",
                f"--load-extension={EXT}",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )
        sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
        t0 = time.time()
        while not cold and sw.evaluate("helper").get("state") != "ready":
            if time.time() - t0 > 60:
                print("helper failed")
                return 1
            time.sleep(0.5)
        # Like the user's saved settings from when lip sync was a switch that
        # got turned off: it must have no effect now.
        sw.evaluate("chrome.storage.local.set({ lipSync: false })")

        page = ctx.new_page()
        page.on("console", lambda m: m.text.startswith("[haram") and print("  page:", m.text))
        if cold:
            page.add_init_script(WATCH_JS.replace("() => {", "(() => { addEventListener('DOMContentLoaded', () => {", 1) + "); })();")
        page.goto(f"http://127.0.0.1:{port}/index.html")
        if cold:
            helper_at = sw.evaluate("helper.state")
            print("helper when the video started:", helper_at)
        page.wait_for_function("document.querySelector('video').readyState >= 2")
        if not cold:
            page.evaluate(WATCH_JS)
        if not busy and not cold:
            page.mouse.click(10, 10)
            page.evaluate("document.getElementById('v').play()")
        time.sleep(DURATION + (12 if cold else 2))
        seen = page.evaluate("window.__seen || null")
        flashes = page.evaluate("window.__flashes")
        onsets = page.evaluate("window.__haramBlockerOnsets || []")
        latency = page.evaluate(
            "(() => { const c = window.__ac; return c ? [c.baseLatency, c.outputLatency] : null; })()"
        )
        ctx.close()

    # Onsets from the cleaner that carried the sound.
    by_id = {}
    for o in onsets:
        by_id.setdefault(o["id"], []).append(o["speaker"])
    words = max(by_id.values(), key=len) if by_id else []
    print(f"flashes shown: {len(flashes)}, words heard: {len(words)}  (expected {len(expected)} each)")
    if mode != "plain":
        print(f"page audio context latency (base, output): {latency}")

    offsets = []
    for w in words:
        near = [f for f in flashes if abs(w - f) < 500]
        if near:
            f = min(near, key=lambda f: abs(w - f))
            offsets.append(w - f)
    for o in offsets:
        print(f"  voice minus picture: {o:+6.1f} ms")
    gaps = [b - a for a, b in zip(words, words[1:])]
    spacing = [(b - a) * 1000 for a, b in zip(expected, expected[1:])]
    if cold:
        # Nothing may be skipped, and the page must not notice the wait.
        print(f"video started moving {seen['moved']:.0f} ms after it was told to play; "
              f"page saw pauses={seen['pauses']} speed changes={seen['ratechanges']} speeds={seen['rates']}")
        ok = len(flashes) == len(expected) and len(words) == len(expected) and len(offsets) == len(expected)
        ok &= seen["pauses"] == 0 and seen["ratechanges"] == 0 and seen["rates"] == [1]
    else:
        ok = len(flashes) >= len(expected) - 1 and len(offsets) >= len(expected) - 1
    if offsets:
        med = statistics.median(offsets)
        print(f"median: {med:+.1f} ms (positive = voice late)")
        ok &= -TOLERANCE_MS < med < TOLERANCE_MS
    if len(gaps) == len(spacing):
        ok &= all(abs(g - e) < 30 for g, e in zip(gaps, spacing))  # the words keep their rhythm
    else:
        ok &= all(abs(g - 2000) < 30 for g in gaps if g < 3000)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
