# One image for every Python service; compose.yaml picks the command.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Libraries layer: rebuilt only when requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# A user without root rights. /data is where the volumes are mounted.
RUN useradd --uid 10001 --create-home app && mkdir /data && chown app:app /data

# Only the files needed to run.
COPY messaging.py notifier.py timetable.py stress_rooms.py ./
COPY room-booking-service/main.py room-booking-service/
COPY exam-scheduler-service/main.py exam-scheduler-service/
COPY exams-client/exams.py exams-client/
COPY data/exams.csv data/

USER app
