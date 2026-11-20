# Liquiflux Riptide API: a static Go binary (standard library only) on distroless, no shell.
# Base images are pinned by digest; see ../SECURITY.md for how to check and bump them.
FROM golang:1.27.3-trixie@sha256:c65ecfe613b539ac74c62a4c3b2c27e8f8a6076384c8f27e8a3c0f3be17cc385 AS build
ENV GOTOOLCHAIN=local CGO_ENABLED=0 GOFLAGS=-trimpath
WORKDIR /src
COPY go.mod ./
COPY *.go ./
COPY web ./web
RUN go vet ./... && go test -count=1 ./... && go build -ldflags="-s -w -buildid=" -o /out/riptide-api .

FROM gcr.io/distroless/static-debian13:nonroot@sha256:25ac8f0c3b2334a9eb05452266bd4697864a8c8ef0ef71e5e6480d7f92868329
COPY --from=build /out/riptide-api /riptide-api
USER 65532:65532
EXPOSE 8089 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["/riptide-api", "healthcheck"]
ENTRYPOINT ["/riptide-api"]
