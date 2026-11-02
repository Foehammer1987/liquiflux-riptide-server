package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"regexp"
)

// Scan settings from the owner's status page. The API can't touch the scanner, so it drops a
// small, validated request file in the import folder; the scanner checks it again (same limits,
// scanner/daemon.py LIMITS) and applies it within a minute.

type settingsReq struct {
	Scanning    *bool   `json:"scanning,omitempty"`
	Workers     *int    `json:"workers,omitempty"`
	Readers     *int    `json:"readers,omitempty"`
	Batch       *int    `json:"batch,omitempty"`
	IntervalMin *int    `json:"intervalMin,omitempty"`
	Hours       *string `json:"hours,omitempty"`
}

var hoursRE = regexp.MustCompile(`^$|^([01]\d|2[0-3])-([01]\d|2[0-3])$`)

func inRange(p *int, lo, hi int) bool { return p == nil || (*p >= lo && *p <= hi) }

func (r settingsReq) valid() error {
	switch {
	case !inRange(r.Workers, 1, 8):
		return errors.New("workers must be 1-8")
	case !inRange(r.Readers, 1, 8):
		return errors.New("readers must be 1-8")
	case !inRange(r.Batch, 1, 500):
		return errors.New("batch must be 1-500")
	case !inRange(r.IntervalMin, 5, 1440):
		return errors.New("interval must be 5-1440 minutes")
	case r.Hours != nil && !hoursRE.MatchString(*r.Hours):
		return errors.New(`hours must be empty or like "01-07"`)
	}
	return nil
}

const settingsRequestFile = "settings.request.json"

func (im *Imports) SaveSettings(req settingsReq) error {
	b, err := json.Marshal(req)
	if err != nil {
		return err
	}
	im.mu.Lock()
	defer im.mu.Unlock()
	root, err := os.OpenRoot(im.dir)
	if err != nil {
		return err
	}
	defer root.Close()
	tmp := ".settings.request.tmp"
	f, err := root.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o640)
	if err != nil {
		return err
	}
	if _, err := f.Write(b); err != nil {
		f.Close()
		_ = root.Remove(tmp)
		return err
	}
	if err := f.Close(); err != nil {
		_ = root.Remove(tmp)
		return err
	}
	return root.Rename(tmp, settingsRequestFile)
}

func (s *Server) saveSettings(w http.ResponseWriter, r *http.Request, c claims) {
	if s.cfg.ImportDir == "" {
		fail(w, 404, "settings are off on this server")
		return
	}
	var req settingsReq
	if !readJSON(w, r, 4<<10, &req) {
		return
	}
	if err := req.valid(); err != nil {
		fail(w, 400, err.Error())
		return
	}
	if err := s.imports.SaveSettings(req); err != nil {
		fail(w, 500, "couldn't pass the settings to the scanner")
		return
	}
	writeJSON(w, 202, map[string]any{"ok": true, "note": "the scanner applies this within a minute"})
}
