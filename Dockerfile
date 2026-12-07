FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg: optional raid alarm sound in voice (RAID_ALARM_SOUND)
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, so code-only changes rebuild in seconds
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# The bot writes users.json, devices.json, timers, logs, ... to its working
# directory. Run it from /state (a mounted volume) so they survive rebuilds.
WORKDIR /state
CMD ["python", "/app/main.py"]
