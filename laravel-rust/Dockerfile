# syntax=docker/dockerfile:1.7
# Prototype image: the release binary on a distroless base, to compare size
# and start time with the Python image.
FROM rust:1.100-slim-trixie@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/target \
    cargo build --release --locked --bin apim-gateway \
    && cp target/release/apim-gateway /apim-gateway

FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
WORKDIR /app
COPY --from=build /apim-gateway /app/apim-gateway
COPY bench/config.json /app/bench/config.json
ENV APP_ENV=production \
    SERVER_HOST=0.0.0.0 \
    SERVER_PORT=8000 \
    CACHE_STORE=memory \
    LOG_LEVEL=warn \
    APIM_CONFIG_PATH=/app/bench/config.json
EXPOSE 8000
CMD ["/app/apim-gateway", "serve"]
