# Pi Zero 2 W face-alert Telegram bot

This bot watches the camera at about 1 fps using a 320x240 grayscale frame. When OpenCV's
Haar cascade finds a face, it takes a full-resolution photo and sends it to
every user in `allowed_users.json`.

## Files

| File | Purpose |
|------|---------|
| `face_bot.py` | The bot. Paste your token into `BOT_TOKEN = ""` at the top. |
| `allowed_users.json` | Registered user ids. Read on every reply or send, so edits apply immediately. |
| `face-bot.service` | systemd unit that starts the bot at boot and restarts it if it crashes. |

## 1. Copy the folder to the Pi

Run this on **your computer**, from the folder that contains `pi_camera_bot`:

```bash
scp -r pi_camera_bot pi@raspberrypi.local:~/
```

## 2. Install dependencies (on the Pi)

```bash
sudo apt update
```

```bash
sudo apt install -y python3-picamera2 python3-opencv opencv-data python3-requests
```

## 3. Bot token

Put your token in `BOT_TOKEN = ""` at the top of `face_bot.py`:

```bash
nano ~/pi_camera_bot/face_bot.py
```

Save with Ctrl+O, Enter, and exit with Ctrl+X.

## 4. Test it by hand first

```bash
python3 ~/pi_camera_bot/face_bot.py
```

Send `/start` to your bot in Telegram. It replies with your user id. Stop the
script with Ctrl+C.

## 5. Register yourself

```bash
nano ~/pi_camera_bot/allowed_users.json
```

```json
{
  "allowed_users": [123456789]
}
```

To add more people, separate the ids with commas: `[123456789, 987654321]`.
You don't need to restart the bot.

## 6. Make it start at boot and restart itself

These commands put your username into the service file, install it, and enable it:

```bash
sed "s/PI_USER/$USER/g" ~/pi_camera_bot/face-bot.service | sudo tee /etc/systemd/system/face-bot.service
```

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl enable --now face-bot.service
```

The bot now starts at every boot. If it crashes, it restarts 10 seconds later.

## Managing the service

Check whether it is running:

```bash
systemctl status face-bot
```

Watch the live log:

```bash
journalctl -u face-bot -f
```

Restart it after editing `face_bot.py`:

```bash
sudo systemctl restart face-bot
```

Stop it, and stop it from starting at boot:

```bash
sudo systemctl disable --now face-bot
```

## Bot commands (registered users)

- `/photo`: take a full-resolution photo now
- `/status`: CPU temperature, uptime, and last face time
- `/help`: list the commands
- `/id`: show your user id

Unregistered users who send anything get their user id and instructions
for registering.

## Tuning (top of `face_bot.py`)

- `CAMERA_FPS` / `DETECT_INTERVAL`: lower values run cooler. The default is 1 fps.
- `ALERT_COOLDOWN`: minimum time between two face alerts. The default is 60 s.
- `HOT_TEMP_C` / `HOT_INTERVAL`: when the CPU is at or above 75 °C, detection slows to every 5 s.
- `MIN_NEIGHBORS`: raise it to get fewer false alarms, lower it to catch more faces.
- `SEND_AS_DOCUMENT`: `True` sends the real full-resolution JPEG. `False` sends it
  as a normal Telegram photo, which Telegram recompresses to a smaller size.
