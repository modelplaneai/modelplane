# syntax=docker/dockerfile:1.6
# Copyright 2026 The Modelplane Authors.
# SPDX-License-Identifier: Apache-2.0

FROM rust:1.96.1-slim-bookworm AS build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates clang cmake curl git libclang-dev libssl-dev pkg-config protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*

# Match the published frontend/sidecar snapshot used by compose-model-replica.
ARG DYNAMO_REV=8d8c6cf864e9e361cbb82e9c879a99119069ee4d
WORKDIR /build
RUN curl --fail --location --retry 3 "https://github.com/ai-dynamo/dynamo/archive/${DYNAMO_REV}.tar.gz" \
    | tar --extract --gzip --strip-components=1

ENV CARGO_BUILD_JOBS=4 CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_PROFILE_RELEASE_LTO=false
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=shared \
    --mount=type=cache,target=/build/target,sharing=locked \
    cargo build --locked --release -p dynamo-vllm-mocker -p dynamo-sglang-mocker \
    && mkdir /out \
    && cp target/release/dynamo-vllm-mocker-server target/release/dynamo-sglang-mocker-server /out/

FROM debian:bookworm-slim

# SGLang readiness uses its own HealthCheck RPC via Python's gRPC client.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates python3 python3-grpcio \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/ /usr/local/bin/
