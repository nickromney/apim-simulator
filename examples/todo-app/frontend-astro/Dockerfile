# syntax=docker/dockerfile:1.7
ARG NGINX_RUNTIME_IMAGE=dhi.io/nginx:1.29.5-debian13@sha256:9683af47feae3bab0031b489ed85f93f340a0f8b83a2edccc9f761dbfce1bffd
# Node 22.24.0 is a security release. This Node image is build-only; Nginx serves
# static output. Release notes: https://nodejs.org/en/blog/release/v22.24.0/
# The official Alpine tag was published 2026-12-09T21:36:21Z.
ARG TODO_FRONTEND_BUILD_IMAGE=node:22.24.0-alpine3.24@sha256:c61d3350ca158f233d0089b94230c2225bbad04cf25d7c7b9f7dd1a113ff8a75
FROM ${TODO_FRONTEND_BUILD_IMAGE} AS builder

# Node is build-only; the served artifact runs in the nginx stage below.
WORKDIR /app

COPY package.json package-lock.json .npmrc ./
COPY scripts/check-node-security-floor.mjs ./scripts/check-node-security-floor.mjs
RUN ["node", "scripts/check-node-security-floor.mjs"]
# The cache mount keeps downloaded tarballs between builds, so a lockfile change
# re-downloads only what changed.
RUN --mount=type=cache,target=/root/.npm npm ci

COPY . .
RUN npm run build

FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS runtime-config-builder

WORKDIR /src
ARG TARGETOS
ARG TARGETARCH
COPY scripts/runtime-config-entrypoint.go ./
RUN CGO_ENABLED=0 GOOS=${TARGETOS:-linux} GOARCH=${TARGETARCH} go build -trimpath -ldflags='-s -w' -o /out/runtime-config-entrypoint runtime-config-entrypoint.go

FROM ${NGINX_RUNTIME_IMAGE}

ARG NGINX_UID=101
ARG NGINX_GID=101

# Root-owned: nginx reads its config and site but cannot rewrite them.
COPY nginx-main.conf /etc/nginx/nginx.conf
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html
COPY --from=runtime-config-builder /out/runtime-config-entrypoint /usr/local/bin/runtime-config-entrypoint

EXPOSE 8080

USER ${NGINX_UID}:${NGINX_GID}

ENTRYPOINT ["/usr/local/bin/runtime-config-entrypoint"]
CMD ["nginx", "-g", "daemon off;"]
