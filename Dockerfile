FROM python:3.13-alpine
LABEL org.opencontainers.image.source="https://github.com/BronSkien/arylic-keeper"
LABEL org.opencontainers.image.description="Keeps Arylic speakers playing on schedule, with a web control page"
WORKDIR /app
COPY arylic_keeper.py /app/arylic_keeper.py
# US Eastern with daylight saving, written so no timezone files are needed in the image.
ENV TZ="EST5EDT,M3.2.0,M11.1.0" \
    ARYLIC_KEEPER_CONFIG=/data/config.json \
    ARYLIC_KEEPER_PORT=8090 \
    PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "/app/arylic_keeper.py"]
