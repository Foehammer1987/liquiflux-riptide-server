# Liquiflux Riptide API: a static Go binary (standard library only) on distroless, no shell.
# Base images are pinned by digest; see ../SECURITY.md for how to check and bump them.
FROM golang:1.27.4-trixie@sha256:0265811751813d84b20ece57dc7af6c2f9832595c5e8dc3d138f05aca9f9bf28 AS build
ENV GOTOOLCHAIN=local CGO_ENABLED=0 GOFLAGS=-trimpath
WORKDIR /src
COPY go.mod ./
COPY *.go ./
COPY web ./web
RUN go vet ./... && go test -count=1 ./... && go build -ldflags="-s -w -buildid=" -o /out/riptide-api .

FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5
COPY --from=build /out/riptide-api /riptide-api
USER 65532:65532
EXPOSE 8089 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["/riptide-api", "healthcheck"]
ENTRYPOINT ["/riptide-api"]
