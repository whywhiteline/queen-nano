FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git cmake g++ make curl
RUN git clone --depth 1 --branch b13721 https://github.com/ggml-org/llama.cpp /src
RUN cmake -S /src -B /src/build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=OFF -DBUILD_SHARED_LIBS=OFF \
      -DLLAMA_CURL=OFF -DLLAMA_BUILD_UI=OFF \
 && cmake --build /src/build -j2 --target llama-server
# Ваші ваги Queen Nano з релізу цього репозиторію
ARG MODEL_URL=https://github.com/whywhiteline/queen-nano/releases/download/v1/queen-nano.gguf
RUN test -n "$MODEL_URL" || { echo "ПОМИЛКА: не задано MODEL_URL (ваші ваги Queen Nano, GGUF)"; exit 1; }
RUN curl -fL --retry 5 -o /queen-nano.gguf "$MODEL_URL" && test "$(stat -c %s /queen-nano.gguf)" = 532517120

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/*
COPY server/requirements.txt /tmp/
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY --from=build /src/build/bin/llama-server /usr/local/bin/
COPY --from=build /queen-nano.gguf /models/queen-nano.gguf
COPY server /app/server
COPY web /app/web
COPY start.sh /app/start.sh
RUN useradd --system queen
USER queen
ENV WEB_DIR=/app/web
CMD ["bash", "/app/start.sh"]
