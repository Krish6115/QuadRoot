FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY attacker.py defense.py fanwatch.py ./
COPY tests ./tests

# Listen on all interfaces inside the container; compose publishes to host loopback only
ENV CANARY_HOST=0.0.0.0

HEALTHCHECK --interval=5s --timeout=3s --retries=5 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/state')"]

CMD ["python", "defense.py"]
