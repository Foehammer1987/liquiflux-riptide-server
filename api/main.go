// Liquiflux Riptide server: shares the Riptide scanner's timelines with Liquiflux, to people who
// sign in with a Plex account that has access to this Plex server.
package main

import (
	"context"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
)

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo})))
	if len(os.Args) > 1 && os.Args[1] == "healthcheck" {
		os.Exit(healthcheck())
	}
	cfg, err := loadConfig(osGetenv)
	if err != nil {
		slog.Error("config", "err", err.Error())
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	plex := NewPlex(cfg)
	if err := plex.Start(ctx); err != nil {
		slog.Error("plex", "err", err.Error())
		os.Exit(1)
	}
	s := NewServer(cfg, plex)
	errs := make(chan error, 2)
	n := 0
	for _, l := range []struct {
		addr string
		lan  bool
	}{{cfg.LANAddr, true}, {cfg.PublicAddr, false}} {
		if l.addr == "" {
			continue
		}
		n++
		slog.Info("listening", "addr", l.addr, "lan", l.lan, "version", Version)
		go func() { errs <- listen(ctx, l.addr, s.Handler(l.lan)) }()
	}
	for i := 0; i < n; i++ {
		if err := <-errs; err != nil {
			slog.Error("listener", "err", err.Error())
			stop()
			os.Exit(1)
		}
	}
}
