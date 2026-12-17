import argparse
import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import platform
import random
import subprocess
import sys
import threading
import time

# Detection and timing settings
CONF_THRESHOLD = 0.60
CONFIRM_FRAMES = 3      # require 3 hits in a row to cut down false positives
SCAN_FPS = 2            # slower scan rate saves Pi 4 CPU until a wolf is seen
CONFIRM_FPS = 5         # faster rate once a wolf candidate appears
DETECT_WINDOW_SEC = 15
EMPTY_EXIT_FRAMES = 6   # exit DETECTING early if scene stays empty and PIR clears
COOLDOWN_SEC = 30
PRE_PLAY_DELAY_SEC = 2  # short delay before playback (Suraci 2017 / Zanette 2023)

# Raspberry Pi BCM pins
PIR_PIN = 17            # HC-SR501 output
AMP_PIN = 27            # MAX98357A shutdown pin (LOW turns amp off)

SOUNDS_DIR = Path("sounds")
LOG_FILE = Path("events.csv")

FALLBACK_SOUNDS = [
    "human_voice_1.wav",
    "human_voice_2.wav",
    "human_voice_3.wav",
    "human_voice_4.wav",
    "human_voice_5.wav",
]


def parse_active_hours(spec):
    """Parse an hour range like '18-7' (overnight) or '6-20'."""
    parts = spec.split("-")
    if len(parts) != 2:
        raise ValueError("Use START-END format, for example 18-7")
    start_h, end_h = int(parts[0]), int(parts[1])
    if not (0 <= start_h <= 23 and 0 <= end_h <= 23) or start_h == end_h:
        raise ValueError("Hours must be 0-23 and start != end")
    return start_h, end_h


def is_within_active_hours(hour, active_hours):
    if active_hours is None:
        return True
    start_h, end_h = active_hours
    if start_h < end_h:
        return start_h <= hour < end_h
    return hour >= start_h or hour < end_h


def set_cpu_governor(governor):
    """Switch Linux CPU frequency governor (e.g. powersave vs ondemand) if permitted."""
    if platform.system() != "Linux":
        return False
    changed = False
    for path in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor"):
        try:
            path.write_text(governor + "\n", encoding="ascii")
            changed = True
        except OSError:
            pass
    return changed


def enable_pi_eco_mode():
    """Disable unused Pi peripherals (HDMI, Bluetooth, ACT LED) to lower idle watts."""
    if platform.system() != "Linux":
        return
    for cmd in (["vcgencmd", "display_power", "0"], ["rfkill", "block", "bluetooth"]):
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except FileNotFoundError:
            pass
    for led in ("/sys/class/leds/ACT/brightness", "/sys/class/leds/led0/brightness"):
        try:
            Path(led).write_text("0\n", encoding="ascii")
        except OSError:
            pass
    set_cpu_governor("powersave")


def pick_random_sound(last_sound=None):
    files = sorted(p.name for p in SOUNDS_DIR.glob("*.wav")) if SOUNDS_DIR.exists() else []
    pool = files if files else FALLBACK_SOUNDS
    if len(pool) > 1 and last_sound in pool:
        pool = [s for s in pool if s != last_sound]
    return random.choice(pool)


def play_sound(sound_name, amp_device=None, silent=False):
    sound_path = SOUNDS_DIR / sound_name
    if silent:
        print(f"  [audio] {sound_name}")
        return False
    if not sound_path.is_file():
        print(f"Audio file not found: {sound_path}", file=sys.stderr)
        return False

    try:
        if amp_device is not None:
            amp_device.on()
        if platform.system() == "Windows":
            import winsound
            winsound.PlaySound(str(sound_path), winsound.SND_FILENAME | winsound.SND_NODEFAULT)
        else:
            subprocess.run(["aplay", "-q", str(sound_path)], check=True)
        return True
    except FileNotFoundError as exc:
        if exc.filename == "aplay":
            print("Audio player 'aplay' not found. On Raspberry Pi OS, install alsa-utils.",
                  file=sys.stderr)
        else:
            print(f"Could not play {sound_path}: {exc}", file=sys.stderr)
        return False
    except subprocess.CalledProcessError as exc:
        print(f"aplay failed for {sound_path} (exit status {exc.returncode}).", file=sys.stderr)
        return False
    except (OSError, RuntimeError) as exc:
        print(f"Could not play {sound_path}: {exc}", file=sys.stderr)
        return False
    finally:
        if amp_device is not None:
            amp_device.off()


def run_speaker_test(use_gpio_amp=False):
    clip = next(iter(sorted(SOUNDS_DIR.glob("*.wav"))), None)
    if clip is None:
        print(f"No WAV files found in {SOUNDS_DIR}. Add a WAV file and try again.",
              file=sys.stderr)
        return 1

    amp = None
    if use_gpio_amp:
        try:
            from gpiozero import OutputDevice

            amp = OutputDevice(AMP_PIN, initial_value=False)
        except (ImportError, OSError, RuntimeError) as exc:
            print(f"Could not initialize the GPIO amplifier on BCM {AMP_PIN}: {exc}",
                  file=sys.stderr)
            return 1

    try:
        print(f"Playing {clip} through the default audio output...", flush=True)
        if not play_sound(clip.name, amp_device=amp):
            return 1
        print("Playback completed. Check that you heard the clip through the intended speaker.")
        return 0
    finally:
        if amp is not None:
            amp.close()


def log_event(event_type, label, confidence, sound_name="", log_file=LOG_FILE):
    with log_file.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if f.tell() == 0:
            writer.writerow(["time", "event", "label", "confidence", "sound"])
        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            event_type,
            label,
            round(confidence, 2),
            sound_name,
        ])


def check_frame_motion(prev_gray, frame):
    import cv2

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (15, 15), 0)
    if prev_gray is None:
        return True, gray
    diff = cv2.absdiff(prev_gray, gray)
    _, thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)
    moved_ratio = cv2.countNonZero(thresh) / thresh.size
    return moved_ratio > 0.01, gray


def process_labels(labels, wolf_streak, last_sound=None, amp_device=None,
                   silent=False, log_file=LOG_FILE, before_playback=None,
                   pre_play_delay=0.0):
    # Skip immediately if a person is in frame (privacy)
    for name, conf in labels:
        if name == "person" and conf >= CONF_THRESHOLD:
            log_event("PERSON_IGNORED", "person", conf, log_file=log_file)
            return "PERSON_IGNORED", 0, None

    wolf_confs = [conf for name, conf in labels if name == "wolf" and conf >= CONF_THRESHOLD]
    if wolf_confs:
        wolf_streak += 1
        best_conf = max(wolf_confs)
        if wolf_streak >= CONFIRM_FRAMES:
            sound = pick_random_sound(last_sound)
            if before_playback is not None:
                before_playback()
            if pre_play_delay > 0 and not silent:
                time.sleep(pre_play_delay)
            playback_ok = play_sound(sound, amp_device=amp_device, silent=silent)
            if silent:
                event_type = "WOLF_AUDIO_SKIPPED"
            elif playback_ok:
                event_type = "WOLF_DETERRENT"
            else:
                event_type = "WOLF_AUDIO_FAILED"
            log_event(event_type, "wolf", best_conf, sound, log_file=log_file)
            return "WOLF_TRIGGERED", 0, sound
        return f"WOLF_CHECK ({wolf_streak}/{CONFIRM_FRAMES})", wolf_streak, None

    return "NO_WOLF", 0, None


def run_demo(silent=False, log_file=LOG_FILE):
    print("Running demo (deer -> person -> wolf)...\n")

    steps = [
        ("IDLE", []),
        ("DEER_PASSING", [("deer", 0.88)]),
        ("DEER_PASSING", [("deer", 0.85)]),
        ("HUMAN_HIKER", [("person", 0.93)]),
        ("WOLF_FRAME_1", [("wolf", 0.82)]),
        ("WOLF_FRAME_2", [("wolf", 0.86)]),
        ("WOLF_FRAME_3", [("wolf", 0.91)]),
    ]

    wolf_streak = 0
    last_sound = None
    for i, (step_name, labels) in enumerate(steps, start=1):
        if not labels:
            print(f"[{i}] {step_name:<14} -> idle (~2.1 W)")
            continue
        action, wolf_streak, played = process_labels(
            labels, wolf_streak, last_sound=last_sound, silent=silent, log_file=log_file
        )
        if played:
            last_sound = played
            print(f"[{i}] {step_name:<14} -> {action} (selected {played}, cooldown {COOLDOWN_SEC}s)")
        else:
            print(f"[{i}] {step_name:<14} -> {action} {labels}")

    print(f"\nLogged events to {log_file}")


WEB_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Wolf Detection - Live Preview</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #111827; color: #f3f4f6; margin: 0; padding: 20px; }
    .wrap { max-width: 960px; margin: 0 auto; }
    h1 { margin: 0 0 14px; font-size: 1.5rem; }
    .grid { display: grid; grid-template-columns: 2fr 1fr; gap: 16px; align-items: start; }
    @media (max-width: 800px) { .grid { grid-template-columns: 1fr; } }
    .card { background: #1f2937; border-radius: 10px; padding: 14px; box-shadow: 0 4px 14px rgba(0,0,0,0.3); }
    img { width: 100%; border-radius: 8px; display: block; background: #000; }
    .badge { display: inline-block; padding: 6px 12px; border-radius: 999px; font-weight: 700; font-size: 0.95rem; margin-bottom: 12px; }
    .b-idle { background: #374151; color: #e5e7eb; }
    .b-detect { background: #2563eb; color: #fff; }
    .b-wolf { background: #dc2626; color: #fff; }
    .b-person { background: #d97706; color: #fff; }
    .b-cool { background: #7c3aed; color: #fff; }
    .label { font-size: 0.8rem; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.04em; margin-top: 10px; }
    .val { font-size: 1rem; margin-top: 4px; word-break: break-word; }
    .pill { display: inline-block; background: #374151; padding: 3px 9px; border-radius: 6px; margin: 3px 4px 0 0; font-size: 0.9rem; }
    .pill-wolf { background: #991b1b; color: #fecaca; font-weight: 700; }
    .pill-person { background: #92400e; color: #fde68a; }
    ul { list-style: none; padding: 0; margin: 6px 0 0; font-size: 0.85rem; }
    li { padding: 5px 0; border-bottom: 1px solid #374151; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Wolf Detection System - Live Camera Preview</h1>
    <div class="grid">
      <div class="card">
        <img src="/stream.mjpg" alt="Live camera feed">
      </div>
      <div class="card">
        <div id="badge" class="badge b-idle">CONNECTING...</div>
        <div class="label">What the camera sees</div>
        <div id="seen" class="val">Waiting for frames...</div>
        <div class="label">Wolf confirmation streak</div>
        <div id="streak" class="val">0 / 3</div>
        <div class="label">Last triggered audio</div>
        <div id="audio" class="val">None yet</div>
        <div class="label">Recent events</div>
        <ul id="events"><li>No events yet</li></ul>
      </div>
    </div>
  </div>
  <script>
    async function refresh() {
      try {
        const res = await fetch('/status.json', { cache: 'no-store' });
        const d = await res.json();
        const badge = document.getElementById('badge');
        badge.textContent = d.status;
        badge.className = 'badge ' + (
          d.status.includes('WOLF_TRIGGERED') || d.status.includes('WOLF_CHECK') ? 'b-wolf' :
          d.status.includes('PERSON_IGNORED') ? 'b-person' :
          d.state === 'COOLDOWN' ? 'b-cool' :
          d.state === 'DETECTING' ? 'b-detect' : 'b-idle'
        );
        const seen = document.getElementById('seen');
        if (d.detections && d.detections.length) {
          seen.innerHTML = d.detections.map(x => {
            const cls = x.name === 'wolf' ? 'pill pill-wolf' : (x.name === 'person' ? 'pill pill-person' : 'pill');
            return `<span class="${cls}">${x.name} ${(x.conf * 100).toFixed(0)}%</span>`;
          }).join('');
        } else {
          seen.textContent = d.state === 'IDLE' ? 'Idle (waiting for motion)' : 'Nothing above threshold';
        }
        document.getElementById('streak').textContent = `${d.wolf_streak} / ${d.confirm_frames}`;
        document.getElementById('audio').textContent = d.last_sound || 'None yet';
        const ev = document.getElementById('events');
        if (d.recent_events && d.recent_events.length) {
          ev.innerHTML = d.recent_events.map(e => `<li>${e}</li>`).join('');
        }
      } catch (e) {}
    }
    setInterval(refresh, 400);
    refresh();
  </script>
</body>
</html>
"""


class WebPreviewServer:
    def __init__(self, host="0.0.0.0", port=8080):
        self._cond = threading.Condition()
        self._frame = None
        self._frame_id = 0
        self._stopped = False
        self._status = {
            "state": "IDLE",
            "status": "STARTING",
            "detections": [],
            "wolf_streak": 0,
            "confirm_frames": CONFIRM_FRAMES,
            "last_sound": None,
            "recent_events": [],
        }

        preview = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    body = WEB_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/status.json":
                    with preview._cond:
                        body = json.dumps(preview._status).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/stream.mjpg":
                    self.send_response(200)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.end_headers()
                    last_id = -1
                    try:
                        while True:
                            with preview._cond:
                                preview._cond.wait_for(
                                    lambda: preview._stopped or (preview._frame is not None and preview._frame_id != last_id),
                                    timeout=1.0,
                                )
                                if preview._stopped:
                                    break
                                if preview._frame is None or preview._frame_id == last_id:
                                    continue
                                data = preview._frame
                                last_id = preview._frame_id
                            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                            self.wfile.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii"))
                            self.wfile.write(data)
                            self.wfile.write(b"\r\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                else:
                    self.send_error(404)

            def log_message(self, format, *args):
                pass

        class ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = ReusableThreadingHTTPServer((host, port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def update(self, jpeg_bytes, status_dict):
        with self._cond:
            self._frame = jpeg_bytes
            self._frame_id += 1
            self._status = status_dict
            self._cond.notify_all()

    def stop(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        self._server.shutdown()
        self._server.server_close()


def draw_overlay(frame, status, labels, last_sound=None):
    import cv2

    seen_text = ", ".join(f"{name} {conf:.0%}" for name, conf in labels) if labels else "none"
    cv2.rectangle(frame, (0, 0), (frame.shape[1], 62), (20, 20, 20), -1)
    cv2.putText(frame, status, (12, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (0, 255, 255), 2)
    bottom_line = f"Seen: {seen_text}"
    if last_sound:
        bottom_line += f" | Last selected clip: {last_sound}"
    cv2.putText(frame, bottom_line[:78], (12, 52), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (230, 230, 230), 1)


def log_benchmark(path, power_save, outcome, motion_at, first_frame_at, confirmed_at):
    with path.open("a", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        if stream.tell() == 0:
            writer.writerow(["mode", "outcome", "motion_to_first_frame_ms",
                             "motion_to_confirmation_ms"])
        writer.writerow([
            "power_save" if power_save else "baseline",
            outcome,
            round((first_frame_at - motion_at) * 1000, 1),
            "" if confirmed_at is None else round((confirmed_at - motion_at) * 1000, 1),
        ])


def run_camera(source="0", model_path="yolov8n.pt", use_pi=False, no_pir=False,
               proxy_wolf=False, silent=False, log_file=LOG_FILE, web_port=None,
               power_save=False, eco_os=False, active_hours=None, benchmark_file=None):
    import cv2
    from ultralytics import YOLO

    model = YOLO(model_path)

    pir = None
    amp = None
    picam = None
    camera_running = False
    cap = None
    web = None

    if use_pi:
        from picamera2 import Picamera2

        if eco_os:
            enable_pi_eco_mode()

        if not no_pir:
            from gpiozero import MotionSensor, OutputDevice

            pir = MotionSensor(PIR_PIN)
            amp = OutputDevice(AMP_PIN, initial_value=False)

        picam = Picamera2()
        picam.configure(picam.create_video_configuration(main={"size": (640, 480), "format": "RGB888"}))
        try:
            from libcamera import controls
            picam.set_controls({"AfMode": controls.AfModeEnum.Continuous})
        except Exception:
            pass
        if not power_save:
            picam.start()
            camera_running = True
    else:
        src = int(source) if source.isdigit() else source
        cap = cv2.VideoCapture(src)
        if not cap.isOpened():
            raise RuntimeError(f"Could not open video source: {source}")

    if web_port is not None:
        web = WebPreviewServer(port=web_port)
        print(f"Web preview running at http://wolfpi.local:{web_port} (or http://<pi-ip>:{web_port})")

    state = "IDLE"
    detect_until = 0.0
    cooldown_until = 0.0
    wolf_streak = 0
    empty_streak = 0
    last_sound = None
    prev_gray = None
    last_printed = None
    recent_events = []
    show_overlay = (not use_pi) or (web is not None)
    motion_at = first_frame_at = confirmed_at = None

    def stop_camera_stream():
        nonlocal camera_running
        if camera_running:
            picam.stop()
            camera_running = False

    def on_confirmation():
        nonlocal confirmed_at
        if benchmark_file is not None:
            confirmed_at = time.monotonic()
        if power_save:
            stop_camera_stream()

    before_playback = on_confirmation if power_save or benchmark_file is not None else None
    pre_play_delay = PRE_PLAY_DELAY_SEC if use_pi else 0.0

    print(
        f"Started camera mode (pi={use_pi}, no_pir={no_pir}, power_save={power_save}, "
        f"eco_os={eco_os}, model={model_path}). Press Ctrl+C to quit."
    )
    try:
        while True:
            # Optional active-hours schedule (e.g. 18-7 for dusk-to-dawn wolf hours)
            if active_hours is not None and not is_within_active_hours(datetime.now().hour, active_hours):
                if state != "IDLE":
                    state = "IDLE"
                    wolf_streak = 0
                    empty_streak = 0
                if use_pi and power_save:
                    stop_camera_stream()
                if use_pi and eco_os:
                    set_cpu_governor("powersave")
                time.sleep(30)
                continue

            if power_save:
                if state == "COOLDOWN":
                    if eco_os:
                        set_cpu_governor("powersave")
                    time.sleep(max(0, cooldown_until - time.monotonic()))
                    state = "IDLE"
                if state == "IDLE":
                    if eco_os:
                        set_cpu_governor("powersave")
                    pir.wait_for_motion()
                    motion_at = time.monotonic()
                    first_frame_at = confirmed_at = None
                    if eco_os:
                        set_cpu_governor("ondemand")
                    picam.start()
                    camera_running = True
                    state = "DETECTING"
                    detect_until = time.monotonic() + DETECT_WINDOW_SEC
                    wolf_streak = 0
                    empty_streak = 0

            now = time.monotonic()

            if use_pi:
                frame = picam.capture_array()
                if no_pir:
                    motion, prev_gray = check_frame_motion(prev_gray, frame)
                else:
                    motion = pir.motion_detected
            else:
                ok, frame = cap.read()
                if not ok:
                    break
                motion, prev_gray = check_frame_motion(prev_gray, frame)

            display_frame = frame.copy() if show_overlay else frame
            labels = []
            played = None
            status = state

            if state == "COOLDOWN":
                if now >= cooldown_until:
                    state = "IDLE"
                status = f"COOLDOWN ({max(0, cooldown_until - now):.0f}s)"
            elif state == "IDLE":
                if motion:
                    motion_at = time.monotonic()
                    first_frame_at = confirmed_at = None
                    if use_pi and eco_os:
                        set_cpu_governor("ondemand")
                    state = "DETECTING"
                    detect_until = now + DETECT_WINDOW_SEC
                    wolf_streak = 0
                    empty_streak = 0
                else:
                    status = "IDLE"

            # Run inference right away on the trigger frame (no wasted sleep before first frame)
            if state == "DETECTING":
                if benchmark_file is not None and first_frame_at is None:
                    first_frame_at = time.monotonic()
                results = model.predict(frame, conf=CONF_THRESHOLD, imgsz=416, verbose=False)
                for box in results[0].boxes:
                    cls_name = str(results[0].names[int(box.cls[0])]).lower()
                    if proxy_wolf and cls_name == "dog":
                        cls_name = "wolf"
                    conf = float(box.conf[0])
                    labels.append((cls_name, conf))

                    if show_overlay:
                        x1, y1, x2, y2 = map(int, box.xyxy[0])
                        if cls_name == "wolf":
                            color = (0, 0, 255)
                        elif cls_name == "person":
                            color = (0, 165, 255)
                        else:
                            color = (0, 200, 0)
                        cv2.rectangle(display_frame, (x1, y1), (x2, y2), color, 2)
                        cv2.putText(display_frame, f"{cls_name} {conf:.2f}", (x1, max(78, y1 - 8)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)

                action, wolf_streak, played = process_labels(
                    labels, wolf_streak, last_sound=last_sound, amp_device=amp,
                    silent=silent, log_file=log_file,
                    before_playback=before_playback,
                    pre_play_delay=pre_play_delay,
                )
                status = f"DETECTING | {action}"

                if labels:
                    empty_streak = 0
                else:
                    empty_streak += 1

                if played:
                    last_sound = played
                    recent_events.insert(0, f"{datetime.now().strftime('%H:%M:%S')} WOLF_TRIGGERED ({played})")
                    recent_events = recent_events[:10]
                elif action == "PERSON_IGNORED":
                    recent_events.insert(0, f"{datetime.now().strftime('%H:%M:%S')} PERSON_IGNORED")
                    recent_events = recent_events[:10]

            if show_overlay:
                draw_overlay(display_frame, status, labels, last_sound=last_sound)

            if web is not None:
                ok_jpg, encoded = cv2.imencode(".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                if ok_jpg:
                    web.update(encoded.tobytes(), {
                        "state": state,
                        "status": status,
                        "detections": [{"name": n, "conf": round(c, 2)} for n, c in labels],
                        "wolf_streak": wolf_streak,
                        "confirm_frames": CONFIRM_FRAMES,
                        "last_sound": last_sound,
                        "recent_events": recent_events,
                    })

            if use_pi:
                seen_str = ", ".join(f"{n} ({c:.2f})" for n, c in labels)
                log_line = f"{status} | seen: {seen_str}" if seen_str else status
                if log_line != last_printed or labels:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] {log_line}", flush=True)
                    last_printed = log_line

            if played:
                state = "COOLDOWN"
                cooldown_until = time.monotonic() + COOLDOWN_SEC
                if use_pi and eco_os:
                    set_cpu_governor("powersave")
            elif state == "DETECTING":
                # Early exit saves CPU when wind/branches triggered motion and nothing is in view
                pir_still_active = (pir is not None and pir.motion_detected)
                if now >= detect_until or (empty_streak >= EMPTY_EXIT_FRAMES and not pir_still_active):
                    state = "IDLE"
                    empty_streak = 0
                    if use_pi and eco_os:
                        set_cpu_governor("powersave")

            if benchmark_file is not None and first_frame_at is not None and state != "DETECTING":
                log_benchmark(benchmark_file, power_save, "confirmed" if played else "timeout",
                              motion_at, first_frame_at, confirmed_at)
                first_frame_at = None

            if power_save and state != "DETECTING":
                stop_camera_stream()
                continue

            if not use_pi:
                cv2.imshow("Wolf Detection", display_frame)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break

            # Adaptive FPS: faster once a wolf is seen, slower during normal scanning/idle
            target_fps = CONFIRM_FPS if wolf_streak > 0 else SCAN_FPS
            time.sleep(1.0 / target_fps)
    except KeyboardInterrupt:
        print("\nStopping camera mode...")
    finally:
        if web is not None:
            web.stop()
        if cap is not None:
            cap.release()
            cv2.destroyAllWindows()
        stop_camera_stream()
        if amp is not None:
            amp.off()
        if use_pi and eco_os:
            set_cpu_governor("ondemand")


def main():
    parser = argparse.ArgumentParser(description="Wolf detection and audio deterrent")
    parser.add_argument("--demo", action="store_true", help="Run the offline demo")
    parser.add_argument("--test-speaker", action="store_true",
                        help="Play one WAV file without starting detection")
    parser.add_argument("--source", default=None, help="Webcam index (0) or video path")
    parser.add_argument("--model", default="yolov8n.pt", help="YOLO weights path")
    parser.add_argument("--pi", action="store_true", help="Use Raspberry Pi Camera Module 3 and PIR")
    parser.add_argument("--no-pir", action="store_true", help="Use camera motion detection instead of PIR GPIO on Pi")
    parser.add_argument("--proxy-wolf", action="store_true", help="Map COCO dog class to wolf for testing")
    parser.add_argument("--silent", action="store_true", help="Skip audio playback")
    parser.add_argument("--web", action="store_true", help="Start live web preview on port 8080")
    parser.add_argument("--web-port", type=int, default=8080, help="Port for live web preview (default: 8080)")
    parser.add_argument("--power-save", action="store_true",
                        help="Stop camera streaming between PIR-triggered detection windows")
    parser.add_argument("--eco-os", action="store_true",
                        help="Turn off HDMI/Bluetooth/LED and scale Pi CPU governor down during idle")
    parser.add_argument("--active-hours", default=None, metavar="START-END",
                        help="Only monitor during these hours, e.g. 18-7 for dusk to dawn")
    parser.add_argument("--benchmark", type=Path, metavar="CSV",
                        help="Append per-window PIR timing to a CSV file")
    parser.add_argument("--log-file", type=Path, default=LOG_FILE, help="Path for event CSV file")
    args = parser.parse_args()

    if args.test_speaker:
        if args.silent:
            parser.error("--test-speaker requires audio playback. Remove --silent.")
        return run_speaker_test(use_gpio_amp=args.pi)

    active_hours = None
    if args.active_hours is not None:
        try:
            active_hours = parse_active_hours(args.active_hours)
        except ValueError as exc:
            parser.error(f"Invalid --active-hours value: {exc}")

    if args.power_save and (not args.pi or args.no_pir or args.web):
        parser.error("--power-save requires --pi with a PIR sensor and web preview disabled")
    if args.benchmark is not None:
        if not args.pi or args.no_pir or args.web:
            parser.error("--benchmark requires --pi with a PIR sensor and web preview disabled")
        if not args.benchmark.parent.is_dir() or args.benchmark.is_dir():
            parser.error("--benchmark requires a file path in an existing directory")
        if args.benchmark.resolve() == args.log_file.resolve():
            parser.error("--benchmark and --log-file require different paths")

    if not args.log_file.parent.is_dir():
        parser.error(f"Log directory does not exist: {args.log_file.parent}")
    if args.log_file.is_dir():
        parser.error(f"Log path is a directory: {args.log_file}")

    web_port = args.web_port if args.web else None

    if args.pi:
        run_camera(model_path=args.model, use_pi=True, no_pir=args.no_pir,
                   proxy_wolf=args.proxy_wolf, silent=args.silent,
                   log_file=args.log_file, web_port=web_port, power_save=args.power_save,
                   eco_os=args.eco_os, active_hours=active_hours, benchmark_file=args.benchmark)
    elif args.source is not None:
        run_camera(source=args.source, model_path=args.model, use_pi=False,
                   proxy_wolf=args.proxy_wolf, silent=args.silent,
                   log_file=args.log_file, web_port=web_port, active_hours=active_hours)
    else:
        run_demo(silent=args.silent, log_file=args.log_file)


if __name__ == "__main__":
    raise SystemExit(main())
