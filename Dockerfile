FROM python:3.12-alpine

RUN apk add --no-cache rsync tzdata && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    FN115_DATA_DIR=/data \
    FN115_PORT=8379 \
    FN115_BIND_HOST=0.0.0.0

COPY app/server/app.py /opt/fn115backup/server/app.py
COPY app/www/index.html /opt/fn115backup/www/index.html

EXPOSE 8379
VOLUME ["/data"]
CMD ["python", "-u", "/opt/fn115backup/server/app.py"]
