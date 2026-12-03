FROM python:3.11-slim

WORKDIR /app

# Build dependencies for wheels that have no prebuilt package.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libffi-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Runtime directories and an unprivileged user.
RUN mkdir -p /app/data /app/logs \
    && useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin vpnbot \
    && chown -R vpnbot:vpnbot /app/data /app/logs

USER vpnbot

EXPOSE 8080
CMD ["python", "-m", "bot.main"]
