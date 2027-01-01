ARG BUILD_FROM
FROM $BUILD_FROM

# Python's standard library is all the tracker needs; tzdata so "today" is Berlin time
RUN apk add --no-cache python3 tzdata ca-certificates

COPY app /app
CMD ["python3", "-u", "/app/server.py"]
