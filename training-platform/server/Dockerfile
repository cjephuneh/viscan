# VIScan training API + job runner. Build from training-platform/:
#   docker compose build api
FROM python:3.12-slim AS wheels
COPY sdk /src/sdk
RUN pip wheel --no-deps --no-cache-dir -w /wheels /src/sdk

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 VT_WHEELS_DIR=/app/wheels
WORKDIR /app
COPY server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server/viscan_train_server /app/viscan_train_server
COPY --from=wheels /wheels /app/wheels
EXPOSE 8700
CMD ["uvicorn", "--factory", "viscan_train_server.main:create_app", "--host", "0.0.0.0", "--port", "8700"]
