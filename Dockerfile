# 閱卷台 GradeDesk：雲端部署（Render、AWS 等）用的映像
FROM python:3.12-slim

# 要讀舊版 .doc／.xls／.ppt 時用 --build-arg WITH_LIBREOFFICE=1（映像會大約多 500 MB）
ARG WITH_LIBREOFFICE=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRADING_DATA_DIR=/data \
    PORT=8000

# fonts-noto-cjk：批改檔 PDF 的中文字型
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-noto-cjk \
 && if [ "$WITH_LIBREOFFICE" = "1" ]; then \
      apt-get install -y --no-install-recommends libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui; \
    fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 不用 root 執行；資料庫和上傳檔放 /data（雲端平台可以掛永久硬碟到這裡）
RUN useradd --create-home --uid 10001 grader \
 && mkdir -p /data && chown grader:grader /data
USER grader

EXPOSE 8000
# 只開一個 worker：背景評分和 SQLite 都假設只有一個程式在跑
CMD ["sh", "-c", "exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
