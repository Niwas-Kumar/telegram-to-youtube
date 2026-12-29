FROM python:3.13-slim
# FFmpeg converts the videos. The Noto fonts draw the Hindi words on the thumbnails.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-noto-core \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Telegram downloads need a fast decryption library: cryptg, or else OpenSSL.
RUN pip install --no-cache-dir --only-binary=:all: cryptg || echo "cryptg is not available"
RUN python -c "from telethon.crypto import aes, libssl; assert aes.cryptg or libssl.decrypt_ige, 'no fast decryption'"
COPY tg_to_youtube.py dashboard.html ./
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1
CMD ["python", "tg_to_youtube.py"]
