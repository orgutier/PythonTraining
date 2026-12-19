#!/usr/bin/env python3
"""Telegram face-alert camera bot for a Raspberry Pi Zero 2 W.

- Watches the camera at a very low frame rate using a tiny grayscale frame.
- Detects faces with OpenCV's Haar cascade (the lightest detector that runs
  well on a Pi Zero 2 W; fast, but not very reliable).
- When a face is found, takes a FULL-RESOLUTION photo and sends it to every
  user listed in allowed_users.json.
- allowed_users.json is re-read every time the bot replies or sends a photo,
  so you can add or remove users while the bot is running.

Commands (only for registered users):
  /photo   take a full-resolution photo right now
  /status  temperature, uptime, last detection
  /help    list commands
Anyone can send /start or /id to get their user id.
"""

import io
import json
import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import requests
from picamera2 import Picamera2

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

BOT_TOKEN = ""  # <-- paste the token from @BotFather here

BASE_DIR = Path(__file__).resolve().parent
USERS_FILE = BASE_DIR / "allowed_users.json"

DETECT_SIZE = (320, 240)      # small frame used only for face detection
CAMERA_FPS = 1                # sensor frame rate (lower = cooler; the sensor may clamp it)
DETECT_INTERVAL = 1.0         # seconds between detection attempts
ALERT_COOLDOWN = 60           # seconds between two face alerts
HOT_TEMP_C = 75.0             # above this CPU temperature, slow down
HOT_INTERVAL = 5.0            # detection interval while hot

# Telegram recompresses anything sent with sendPhoto down to ~2560 px.
# Sending as a document keeps the real full-resolution JPEG.
SEND_AS_DOCUMENT = True

# Haar cascade tuning for a 320x240 frame
SCALE_FACTOR = 1.2
MIN_NEIGHBORS = 5
MIN_FACE_SIZE = (24, 24)

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("face_bot")


# --------------------------------------------------------------------------
# Allowed users (re-read on every use)
# --------------------------------------------------------------------------

def load_allowed_users():
    """Return the set of allowed user ids from allowed_users.json.

    Read fresh every call, so edits take effect without restarting.
    A missing or broken file means "nobody allowed" instead of a crash.
    """
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return {int(uid) for uid in data.get("allowed_users", [])}
    except FileNotFoundError:
        log.warning("%s not found; no users are allowed", USERS_FILE)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError) as e:
        log.warning("%s is invalid (%s); no users are allowed", USERS_FILE, e)
    return set()


# --------------------------------------------------------------------------
# Telegram helpers (plain HTTP, no heavy bot library)
# --------------------------------------------------------------------------

def tg_send_message(chat_id, text):
    try:
        requests.post(
            f"{API_URL}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=30,
        )
    except requests.RequestException as e:
        log.error("sendMessage to %s failed: %s", chat_id, e)


def tg_send_image(chat_id, jpeg_bytes, caption):
    method, field = ("sendDocument", "document") if SEND_AS_DOCUMENT else ("sendPhoto", "photo")
    filename = datetime.now().strftime("capture_%Y%m%d_%H%M%S.jpg")
    try:
        r = requests.post(
            f"{API_URL}/{method}",
            data={"chat_id": chat_id, "caption": caption},
            files={field: (filename, jpeg_bytes, "image/jpeg")},
            timeout=120,
        )
        if not r.ok:
            log.error("%s to %s failed: %s", method, chat_id, r.text)
    except requests.RequestException as e:
        log.error("%s to %s failed: %s", method, chat_id, e)


def broadcast_image(jpeg_bytes, caption):
    users = load_allowed_users()
    if not users:
        log.info("Face detected but no users in %s", USERS_FILE.name)
    for uid in users:
        tg_send_image(uid, jpeg_bytes, caption)


# --------------------------------------------------------------------------
# System helpers
# --------------------------------------------------------------------------

def cpu_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def find_haar_cascade():
    """Locate haarcascade_frontalface_default.xml (pip and apt put it in different places)."""
    name = "haarcascade_frontalface_default.xml"
    candidates = [BASE_DIR / name]
    data_dir = getattr(getattr(cv2, "data", None), "haarcascades", None)
    if data_dir:
        candidates.append(Path(data_dir) / name)
    candidates += [
        Path("/usr/share/opencv4/haarcascades") / name,
        Path("/usr/share/opencv/haarcascades") / name,
        Path("/usr/local/share/opencv4/haarcascades") / name,
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    raise FileNotFoundError(
        f"{name} not found. Install it with: sudo apt install opencv-data "
        f"(or copy the file next to face_bot.py)"
    )


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

class FaceBot:
    def __init__(self):
        self.started = time.time()
        self.last_alert = 0.0
        self.last_detection = None
        # Photo requests from Telegram are queued and handled by the camera loop,
        # so only one thread ever touches the camera.
        self.photo_requests = queue.Queue()

        if not hasattr(cv2, "CascadeClassifier"):
            raise RuntimeError(
                f"OpenCV {cv2.__version__} has no CascadeClassifier (removed in OpenCV 5). "
                "Use the apt package: sudo apt install python3-opencv"
            )
        self.detector = cv2.CascadeClassifier(find_haar_cascade())
        if self.detector.empty():
            raise RuntimeError("Could not load the Haar cascade")

        self.picam2 = Picamera2()
        frame_us = int(1_000_000 / CAMERA_FPS)
        # Low-resolution YUV stream for detection: the Y plane is already grayscale.
        self.detect_config = self.picam2.create_preview_configuration(
            main={"size": DETECT_SIZE, "format": "YUV420"},
            buffer_count=2,
            controls={"FrameDurationLimits": (frame_us, frame_us)},
        )
        # Full sensor resolution, used only for the photo that gets sent.
        self.still_config = self.picam2.create_still_configuration()
        self.picam2.configure(self.detect_config)

    # ---- camera ---------------------------------------------------------

    def grab_gray(self):
        frame = self.picam2.capture_array("main")
        w, h = self.detect_config["main"]["size"]
        return frame[:h, :w]  # Y plane only

    def capture_full_jpeg(self):
        buf = io.BytesIO()
        self.picam2.switch_mode_and_capture_file(self.still_config, buf, format="jpeg")
        return buf.getvalue()

    def detect_faces(self, gray):
        return self.detector.detectMultiScale(
            gray,
            scaleFactor=SCALE_FACTOR,
            minNeighbors=MIN_NEIGHBORS,
            minSize=MIN_FACE_SIZE,
        )

    def camera_loop(self):
        self.picam2.start()
        time.sleep(2)  # let exposure settle
        log.info("Camera running; watching for faces")
        while True:
            loop_start = time.time()

            # Manual /photo requests
            while not self.photo_requests.empty():
                chat_id = self.photo_requests.get()
                jpeg = self.capture_full_jpeg()
                tg_send_image(chat_id, jpeg, datetime.now().strftime("Photo %Y-%m-%d %H:%M:%S"))

            faces = self.detect_faces(self.grab_gray())
            now = time.time()
            if len(faces) > 0:
                self.last_detection = datetime.now()
                if now - self.last_alert >= ALERT_COOLDOWN:
                    self.last_alert = now
                    log.info("%d face(s) detected; sending photo", len(faces))
                    jpeg = self.capture_full_jpeg()
                    caption = self.last_detection.strftime(
                        f"Face detected ({len(faces)}) %Y-%m-%d %H:%M:%S"
                    )
                    broadcast_image(jpeg, caption)

            temp = cpu_temp_c()
            interval = HOT_INTERVAL if temp is not None and temp >= HOT_TEMP_C else DETECT_INTERVAL
            time.sleep(max(0.0, interval - (time.time() - loop_start)))

    # ---- telegram -------------------------------------------------------

    def handle_message(self, msg):
        chat_id = msg["chat"]["id"]
        user_id = msg.get("from", {}).get("id", chat_id)
        text = (msg.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text else ""

        if user_id not in load_allowed_users():
            tg_send_message(
                chat_id,
                f"You are not registered.\n\nYour user id is: {user_id}\n\n"
                f"Ask the owner to add it to {USERS_FILE.name} on the Raspberry Pi, like this:\n"
                f'{{"allowed_users": [{user_id}]}}\n\n'
                "No restart is needed.",
            )
            return

        if command == "/photo":
            tg_send_message(chat_id, "Taking a photo...")
            self.photo_requests.put(chat_id)
        elif command == "/status":
            temp = cpu_temp_c()
            temp_text = f"{temp:.1f} °C" if temp is not None else "unknown"
            uptime_min = int((time.time() - self.started) / 60)
            last = self.last_detection.strftime("%Y-%m-%d %H:%M:%S") if self.last_detection else "never"
            tg_send_message(
                chat_id,
                f"Running for {uptime_min} min\nCPU temp: {temp_text}\nLast face: {last}",
            )
        elif command in ("/help", "/start"):
            tg_send_message(
                chat_id,
                "You are registered. You will get a photo when a face is detected.\n"
                "/photo - take a photo now\n/status - bot status\n/help - this message",
            )
        elif command == "/id":
            tg_send_message(chat_id, f"Your user id is: {user_id}")
        else:
            tg_send_message(chat_id, "Unknown command. Send /help.")

    def telegram_loop(self):
        offset = None
        while True:
            try:
                r = requests.get(
                    f"{API_URL}/getUpdates",
                    params={"timeout": 50, "offset": offset, "allowed_updates": '["message"]'},
                    timeout=60,
                )
                for update in r.json().get("result", []):
                    offset = update["update_id"] + 1
                    if "message" in update:
                        try:
                            self.handle_message(update["message"])
                        except Exception:
                            log.exception("Error handling message")
            except (requests.RequestException, ValueError) as e:
                log.warning("Telegram polling error: %s; retrying in 10 s", e)
                time.sleep(10)


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is empty. Paste your bot token at the top of face_bot.py.")
    os.chdir(BASE_DIR)
    bot = FaceBot()
    threading.Thread(target=bot.telegram_loop, daemon=True).start()
    bot.camera_loop()


if __name__ == "__main__":
    main()
