# Wolf Detection System

Ubiquitous Computing project at University of Siegen.

The goal is to build an energy-efficient system on a Raspberry Pi 4B (4 GB) with a Raspberry Pi Camera Module 3 that detects wolves and plays human talking sounds to scare them away. The idea is based on Suraci et al. (2017) and Zanette et al. (2023), which show that wildlife reacts much more strongly to normal human speech than to dog barking or gunshots.

## How it works

1. The system stays idle until motion is detected (PIR sensor on the Pi, or frame differencing on a PC).
2. Once triggered, it runs YOLO at 2 FPS (stepping up to 5 FPS if a wolf appears) and exits early if the scene stays empty.
3. Non-target animals like deer, foxes, or dogs are ignored. If a person is detected, nothing is triggered or saved for privacy.
4. If a wolf is detected in 3 frames in a row, the script waits a short pre-playback delay, picks a random `.wav` clip from `sounds/`, plays it, logs the event to a CSV file, and waits 30 seconds before triggering again.

## Files

- `main.py` - main script for motion check, YOLO detection, audio playback, power saving, web preview, and CSV logging
- `power_calc.py` - rough battery life estimates for different power setups
- `train.py` - script to train YOLOv8n on a custom wolf dataset and export to NCNN for the Pi
- `test_main.py` - unit tests for detection, delay ordering, active hours, and audio logic
- `sounds/` - `.wav` clips of people talking (currently includes two sample clips)
- `power-saving-notes.txt` - summary of all energy-saving options and how to test them
- `benchmark-notes.txt` - notes on measuring PIR motion-to-detection latency
- `docs/HARDWARE_LIST.md` - parts list and GPIO wiring notes
- `docs/MIDTERM_PRESENTATION.md` - notes and slide plan for the midterm presentation

## Setup and usage

Install dependencies if you want to run with a real camera or video:

```bash
pip install -r requirements.txt
```

### Demo mode (no camera or packages needed)

```bash
python main.py --demo
```

### Speaker test

From the project directory, play one bundled WAV through the default audio
output without opening the camera or loading a model:

```bash
python3 main.py --test-speaker
```

For the MAX98357A amplifier wired to the Pi's BCM GPIO 27 shutdown pin,
use `python3 main.py --test-speaker --pi` to enable it during playback.
Use the first command for a USB or powered analog speaker. On Raspberry Pi
OS, the audio test uses `aplay` from the `alsa-utils` package.

The command reports missing clips and playback errors and exits with a
nonzero status on failure. Listen for the clip on the intended speaker to
confirm the physical setup.

### Webcam or video file on PC

If you only have stock COCO weights (`yolov8n.pt`), you can pass `--proxy-wolf` to treat `dog` detections as `wolf` while testing:

```bash
python main.py --source 0 --model yolov8n.pt --proxy-wolf
```

### Raspberry Pi 4B with Camera Module 3 and PIR sensor

```bash
python3 main.py --pi --model best_ncnn_model
```

### Raspberry Pi 4B live demo (without PIR sensor, with web preview)

If you want to test on the Pi using only Camera Module 3 (using frame-difference motion detection instead of the PIR sensor) and view the live feed in a browser on port `8080`:

```bash
python3 main.py --pi --no-pir --proxy-wolf --silent --web
```

Then open `http://wolfpi.local:8080` (or `http://<pi-ip>:8080`) on another device on the same network. Use `--web-port` to change the port.

### Energy-saving modes on the Pi

```bash
# Stop camera stream when idle/cooldown (requires PIR, web preview off):
python3 main.py --pi --model best_ncnn_model --power-save

# Also turn off HDMI/Bluetooth/LED, scale CPU governor in idle, and limit to dusk-dawn hours:
sudo python3 main.py --pi --model best_ncnn_model --power-save --eco-os --active-hours 18-7
```

See [power-saving-notes.txt](power-saving-notes.txt) for details on all power-saving techniques (PIR gating, camera stop, adaptive FPS, early exit, amplifier shutdown pin, OS power tuning, and active-hours scheduling).

### Benchmark detection timing

On the Pi, connect the PIR sensor and leave the web preview off. Run both commands with the same model and repeat the same crossings in each mode:

```bash
python3 main.py --pi --model best_ncnn_model --silent --benchmark timing.csv
python3 main.py --pi --model best_ncnn_model --silent --benchmark timing.csv --power-save
```

Both runs append to `timing.csv`. See [benchmark-notes.txt](benchmark-notes.txt) for CSV columns and comparison steps.

### Logging events to an external SSD

Mount the SSD first and replace `/mnt/wolfdet` with your mount path. You can test logging without a camera or speaker like this:

```bash
python3 main.py --demo --silent --log-file /mnt/wolfdet/demo-events.csv
```

And with the Pi camera:

```bash
python3 main.py --pi --model best_ncnn_model --log-file /mnt/wolfdet/events.csv
```

Make sure the target folder already exists and the drive is mounted before starting. Without `--log-file`, events go to `events.csv` in the project directory.

For a confirmed wolf detection, the CSV's `event` field records the audio outcome.

- `WOLF_DETERRENT` means the audio player reported successful playback.
- `WOLF_AUDIO_FAILED` means the clip was missing or playback failed.
- `WOLF_AUDIO_SKIPPED` means playback was skipped because `--silent` was set.

All three events count as confirmed detections. Earlier versions also used
`WOLF_DETERRENT` for playback attempts, so older rows with that label cannot
confirm playback.

### Power estimate and tests

```bash
python power_calc.py
python -m unittest test_main.py -v
```
