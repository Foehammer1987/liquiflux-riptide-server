package main

import (
	"context"
	"embed"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"
)

//go:embed web/index.html web/app.js web/style.css
var webFS embed.FS

type Server struct {
	cfg      Config
	plex     *Plex
	sessions *Sessions
	pins     *Pins
	timeline *Timelines
	imports  *Imports

	perIP   map[bool]*Limiter // by lan
	auth    *Limiter          // sign-in attempts and new PINs per visitor
	pinPoll *Limiter
	strikes *Strikes
}

func NewServer(cfg Config, plex *Plex) *Server {
	return &Server{
		cfg:      cfg,
		plex:     plex,
		sessions: NewSessions(cfg.SessionTTL),
		pins:     NewPins(),
		timeline: &Timelines{dir: cfg.Timelines},
		imports:  &Imports{dir: cfg.ImportDir},
		perIP:    map[bool]*Limiter{true: NewLimiter(50, 100, 10000), false: NewLimiter(20, 40, 20000)},
		auth:     NewLimiter(10.0/60, 10, 20000),
		pinPoll:  NewLimiter(1, 5, 20000),
		strikes:  NewStrikes(10, 15*time.Minute),
	}
}

type ctxKey int

const (
	keyIP ctxKey = iota
	keyHTTPS
)

func clientIP(r *http.Request) string { s, _ := r.Context().Value(keyIP).(string); return s }
func isHTTPS(r *http.Request) bool    { b, _ := r.Context().Value(keyHTTPS).(bool); return b }
func remoteAddr(r *http.Request) netip.Addr {
	ap, err := netip.ParseAddrPort(r.RemoteAddr)
	if err != nil {
		return netip.Addr{}
	}
	return ap.Addr().Unmap()
}

// Handler builds one listener's handler. The LAN one has everything; the public one (what
// Cloudflare Tunnel points at) has no admin routes at all.
func (s *Server) Handler(lan bool) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("ok\n")) })
	mux.HandleFunc("GET /{$}", s.static("web/index.html", "text/html; charset=utf-8"))
	mux.HandleFunc("GET /app.js", s.static("web/app.js", "text/javascript; charset=utf-8"))
	mux.HandleFunc("GET /style.css", s.static("web/style.css", "text/css; charset=utf-8"))
	mux.HandleFunc("POST /api/v1/auth/plex", s.signIn)
	mux.HandleFunc("POST /api/v1/auth/pin", s.newPin)
	mux.HandleFunc("POST /api/v1/auth/pin/check", s.checkPin)
	mux.HandleFunc("POST /api/v1/auth/logout", s.signOut)
	mux.HandleFunc("GET /api/v1/me", s.me)
	mux.HandleFunc("GET /api/v1/timeline/{key}", s.getTimeline)
	if lan {
		mux.HandleFunc("GET /api/v1/status", s.owner(s.status))
		mux.HandleFunc("POST /api/v1/admin/import", s.owner(s.upload))
		mux.HandleFunc("GET /api/v1/admin/import/{id}", s.owner(s.importState))
		mux.HandleFunc("POST /api/v1/admin/settings", s.owner(s.saveSettings))
	}
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { fail(w, 404, "not found") })
	return s.wrap(lan, mux)
}

var tunnelHeaders = []string{"Cf-Connecting-Ip", "Cf-Ray", "Cf-Visitor", "Cf-Ipcountry", "Cf-Warp-Tag-Id", "Cf-Access-Jwt-Assertion"}

func (s *Server) wrap(lan bool, next http.Handler) http.Handler {
	slots := make(chan struct{}, 128)
	name := map[bool]string{true: "lan", false: "public"}[lan]
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &recorder{ResponseWriter: w, status: 200}
		defer func() {
			if v := recover(); v != nil {
				slog.Error("panic", "listener", name, "path", r.URL.Path, "err", v)
				if !rec.wrote {
					fail(rec, 500, "internal error")
				}
			}
		}()
		securityHeaders(rec.Header())

		remote := remoteAddr(r)
		ip, https := remote.String(), false
		if lan {
			// The LAN port must never be what a tunnel points at: Cloudflare always adds these.
			for _, h := range tunnelHeaders {
				if r.Header.Get(h) != "" {
					fail(rec, 421, "this is the LAN port; point Cloudflare Tunnel at the public port (8090)")
					s.log(name, r, rec, start, ip)
					return
				}
			}
			if !inAny(remote, s.cfg.LANNets) && r.URL.Path != "/healthz" {
				fail(rec, 403, "the LAN port only answers local addresses")
				s.log(name, r, rec, start, ip)
				return
			}
		} else if inAny(remote, s.cfg.TrustedProxy) {
			if v, err := netip.ParseAddr(strings.TrimSpace(r.Header.Get("Cf-Connecting-Ip"))); err == nil {
				ip = v.Unmap().String()
			}
			https = r.Header.Get("X-Forwarded-Proto") == "https" || strings.Contains(r.Header.Get("Cf-Visitor"), `"https"`)
		}
		if https {
			rec.Header().Set("Strict-Transport-Security", "max-age=31536000")
		}
		ctx := context.WithValue(context.WithValue(r.Context(), keyIP, ip), keyHTTPS, https)
		r = r.WithContext(ctx)

		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			fail(rec, 503, "busy")
			s.log(name, r, rec, start, ip)
			return
		}
		if !s.perIP[lan].Allow(ip) {
			rec.Header().Set("Retry-After", "5")
			fail(rec, 429, "too many requests")
			s.log(name, r, rec, start, ip)
			return
		}
		if r.Method != http.MethodPost {
			r.Body = http.NoBody
		}
		next.ServeHTTP(rec, r)
		s.log(name, r, rec, start, ip)
	})
}

func (s *Server) log(listener string, r *http.Request, rec *recorder, start time.Time, ip string) {
	// Paths here never hold secrets (tokens only travel in headers and bodies); query strings
	// aren't logged at all.
	path := r.URL.Path
	if len(path) > 120 {
		path = path[:120] + "..."
	}
	slog.Info("req", "l", listener, "ip", ip, "m", r.Method, "path", path, "st", rec.status, "ms", time.Since(start).Milliseconds(), "user", rec.user)
}

func securityHeaders(h http.Header) {
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Frame-Options", "DENY")
	h.Set("Cross-Origin-Opener-Policy", "same-origin")
	h.Set("Cross-Origin-Resource-Policy", "same-origin")
	h.Set("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
	h.Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
	h.Set("Cache-Control", "no-store")
}

type recorder struct {
	http.ResponseWriter
	status int
	wrote  bool
	user   string
}

func (r *recorder) WriteHeader(code int) {
	if !r.wrote {
		r.status, r.wrote = code, true
		r.ResponseWriter.WriteHeader(code)
	}
}
func (r *recorder) Write(b []byte) (int, error) {
	r.wrote = true
	return r.ResponseWriter.Write(b)
}
func (r *recorder) Unwrap() http.ResponseWriter { return r.ResponseWriter }

func setUser(w http.ResponseWriter, id string) {
	if rec, ok := w.(*recorder); ok {
		rec.user = id
	}
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]string{"error": msg})
}

func (s *Server) static(name, ctype string) http.HandlerFunc {
	b, err := webFS.ReadFile(name)
	if err != nil {
		panic(err)
	}
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", ctype)
		w.Header().Set("Cache-Control", "no-cache")
		w.Write(b)
	}
}

// ---- sign-in ----

const sessionCookie = "riptide_session"
const pinCookie = "riptide_pin"

// The X-Ray era's cookie names, still read so a browser signed in before the rename stays
// signed in. New cookies only use the names above; signing out clears both.
const legacySessionCookie = "xray_session"
const legacyPinCookie = "xray_pin"

// readCookie returns the cookie by its name, or by its X-Ray era name.
func readCookie(r *http.Request, name, legacy string) (*http.Cookie, error) {
	if c, err := r.Cookie(name); err == nil {
		return c, nil
	}
	return r.Cookie(legacy)
}

// readJSON decodes a small JSON body strictly (one object, known fields only).
func readJSON(w http.ResponseWriter, r *http.Request, max int64, v any) bool {
	if ct := r.Header.Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		fail(w, 415, "send JSON")
		return false
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, max))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil || dec.More() {
		fail(w, 400, "bad request")
		return false
	}
	return true
}

// sameOrigin guards cookie-authenticated POSTs from other sites (on top of SameSite=Strict).
func sameOrigin(r *http.Request) bool {
	if site := r.Header.Get("Sec-Fetch-Site"); site != "" {
		return site == "same-origin"
	}
	o := r.Header.Get("Origin")
	if o == "" {
		return false
	}
	u, err := url.Parse(o)
	return err == nil && u.Host != "" && strings.EqualFold(u.Host, r.Host)
}

func (s *Server) gate(w http.ResponseWriter, r *http.Request, l *Limiter) bool {
	ip := clientIP(r)
	if s.strikes.Locked(ip) {
		w.Header().Set("Retry-After", "900")
		fail(w, 429, "too many failed sign-ins; try again in 15 minutes")
		return false
	}
	if !l.Allow(ip) {
		w.Header().Set("Retry-After", "30")
		fail(w, 429, "too many sign-in attempts; wait a little")
		return false
	}
	return true
}

func (s *Server) verifyFail(w http.ResponseWriter, r *http.Request, err error) {
	switch {
	case errors.Is(err, errPlexDown):
		fail(w, 503, errPlexDown.Error())
	case errors.Is(err, errNoAccess), errors.Is(err, errNotAllowd):
		s.strikes.Add(clientIP(r))
		fail(w, 403, err.Error())
	default:
		s.strikes.Add(clientIP(r))
		fail(w, 401, errBadToken.Error())
	}
}

// signIn is for apps (Liquiflux, Riptide Desktop): they already hold the person's Plex token and
// swap it for a Riptide session. The Plex token is checked and then forgotten.
func (s *Server) signIn(w http.ResponseWriter, r *http.Request) {
	if !s.gate(w, r, s.auth) {
		return
	}
	var body struct {
		PlexToken string `json:"plexToken"`
	}
	if !readJSON(w, r, 4096, &body) {
		return
	}
	u, err := s.plex.Verify(r.Context(), body.PlexToken)
	body.PlexToken = ""
	if err != nil {
		s.verifyFail(w, r, err)
		return
	}
	setUser(w, u.ID)
	tok, exp := s.sessions.Issue(u)
	slog.Info("signed in", "user", u.ID, "name", u.Username, "owner", u.Owner, "via", "app", "ip", clientIP(r))
	writeJSON(w, 200, map[string]any{"token": tok, "expiresAt": exp.UTC().Format(time.RFC3339), "user": u})
}

func (s *Server) cookie(w http.ResponseWriter, r *http.Request, name, value string, maxAge int) {
	http.SetCookie(w, &http.Cookie{Name: name, Value: value, Path: "/", MaxAge: maxAge, HttpOnly: true, Secure: isHTTPS(r), SameSite: http.SameSiteStrictMode})
}

// clearPin drops the PIN cookie under both names.
func (s *Server) clearPin(w http.ResponseWriter, r *http.Request) {
	s.cookie(w, r, pinCookie, "", -1)
	s.cookie(w, r, legacyPinCookie, "", -1)
}

func (s *Server) newPin(w http.ResponseWriter, r *http.Request) {
	if !sameOrigin(r) {
		fail(w, 403, "cross-site request")
		return
	}
	if !s.gate(w, r, s.auth) {
		return
	}
	pin, err := s.plex.NewPin(r.Context())
	if err != nil {
		fail(w, 503, err.Error())
		return
	}
	if !s.pins.Add(pin.ID, 10*time.Minute) {
		fail(w, 503, "busy; try again shortly")
		return
	}
	s.cookie(w, r, pinCookie, s.sessions.SignValue("pin", strconv.FormatInt(pin.ID, 10), 10*time.Minute), 600)
	writeJSON(w, 200, map[string]any{"authUrl": s.plex.AuthURL(pin)})
}

func (s *Server) checkPin(w http.ResponseWriter, r *http.Request) {
	if !sameOrigin(r) {
		fail(w, 403, "cross-site request")
		return
	}
	if !s.pinPoll.Allow(clientIP(r)) {
		fail(w, 429, "slow down")
		return
	}
	c, err := readCookie(r, pinCookie, legacyPinCookie)
	if err != nil {
		fail(w, 400, "start the sign-in again")
		return
	}
	v, ok := s.sessions.CheckValue("pin", c.Value)
	id, perr := strconv.ParseInt(v, 10, 64)
	if !ok || perr != nil || !s.pins.Open(id) {
		fail(w, 400, "start the sign-in again")
		return
	}
	// Per PIN too, so copies of one cookie polled from many addresses cost Plex no more calls.
	if !s.pinPoll.Allow("pin:" + v) {
		fail(w, 429, "slow down")
		return
	}
	tok, err := s.plex.PinToken(r.Context(), id)
	if err != nil {
		if errors.Is(err, errPlexDown) {
			fail(w, 503, err.Error())
		} else {
			s.pins.Take(id)
			s.clearPin(w, r)
			fail(w, 410, "that sign-in expired; start again")
		}
		return
	}
	if tok == "" {
		writeJSON(w, 200, map[string]any{"done": false})
		return
	}
	s.clearPin(w, r)
	if !s.pins.Take(id) { // a copy of this cookie got here first
		fail(w, 400, "start the sign-in again")
		return
	}
	u, err := s.plex.Verify(r.Context(), tok)
	tok = ""
	if err != nil {
		s.verifyFail(w, r, err)
		return
	}
	setUser(w, u.ID)
	sess, exp := s.sessions.Issue(u)
	s.cookie(w, r, sessionCookie, sess, int(time.Until(exp).Seconds()))
	slog.Info("signed in", "user", u.ID, "name", u.Username, "owner", u.Owner, "via", "web", "ip", clientIP(r))
	writeJSON(w, 200, map[string]any{"done": true, "user": u})
}

// session finds the caller's session: a Bearer token (apps) or the cookie (the web page).
// Cookie sessions only count on POSTs that come from our own page.
func (s *Server) session(r *http.Request) (claims, bool) {
	if h := r.Header.Get("Authorization"); h != "" {
		tok, ok := strings.CutPrefix(h, "Bearer ")
		if !ok {
			return claims{}, false
		}
		c, err := s.sessions.Check(strings.TrimSpace(tok))
		return c, err == nil
	}
	ck, err := readCookie(r, sessionCookie, legacySessionCookie)
	if err != nil {
		return claims{}, false
	}
	if r.Method != http.MethodGet && !sameOrigin(r) {
		return claims{}, false
	}
	c, err := s.sessions.Check(ck.Value)
	return c, err == nil
}

func (s *Server) signOut(w http.ResponseWriter, r *http.Request) {
	// Signing a browser out from another site is refused outright: no cookies are touched.
	if r.Header.Get("Authorization") == "" && !sameOrigin(r) {
		fail(w, 403, "cross-site request")
		return
	}
	if c, ok := s.session(r); ok {
		s.sessions.Revoke(c)
	}
	s.cookie(w, r, sessionCookie, "", -1)
	s.cookie(w, r, legacySessionCookie, "", -1)
	writeJSON(w, 200, map[string]any{"ok": true})
}

func (s *Server) me(w http.ResponseWriter, r *http.Request) {
	c, ok := s.session(r)
	if !ok {
		fail(w, 401, "not signed in")
		return
	}
	setUser(w, c.ID)
	writeJSON(w, 200, map[string]any{"user": c.User, "expiresAt": time.Unix(c.Exp, 0).UTC().Format(time.RFC3339), "server": s.plex.ServerID(), "version": Version})
}

func (s *Server) owner(h func(http.ResponseWriter, *http.Request, claims)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		c, ok := s.session(r)
		if !ok {
			fail(w, 401, "not signed in")
			return
		}
		setUser(w, c.ID)
		if !c.Owner {
			fail(w, 403, "only the Plex server's owner can do that")
			return
		}
		// Unpinned, "owner" means the owner of whatever answered at PLEX_URL when the API started.
		if s.cfg.ServerID == "" {
			fail(w, 403, "set PLEX_SERVER_ID on the Riptide server (its log shows the id) to use owner features")
			return
		}
		h(w, r, c)
	}
}

// ---- timelines ----

func (s *Server) getTimeline(w http.ResponseWriter, r *http.Request) {
	c, ok := s.session(r)
	if !ok {
		fail(w, 401, "not signed in")
		return
	}
	setUser(w, c.ID)
	key := r.PathValue("key")
	if !validRatingKey(key) {
		fail(w, 404, "not found")
		return
	}
	b, err := s.timeline.Get(key)
	if err != nil {
		if errors.Is(err, errNotFound) {
			fail(w, 404, "not scanned")
		} else {
			slog.Warn("timeline", "key", key, "err", err.Error())
			fail(w, 500, "couldn't read that timeline")
		}
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "private, max-age=300")
	w.Write(b)
}

// ---- owner: status and pack import ----

func (s *Server) status(w http.ResponseWriter, r *http.Request, _ claims) {
	b, err := readSmall(s.cfg.StatusFile, 1<<20)
	if err != nil || !json.Valid(b) {
		writeJSON(w, 200, map[string]any{"scanner": nil, "timelines": s.timeline.Count()})
		return
	}
	writeJSON(w, 200, map[string]any{"scanner": json.RawMessage(b), "timelines": s.timeline.Count()})
}

func (s *Server) upload(w http.ResponseWriter, r *http.Request, c claims) {
	if s.cfg.ImportDir == "" {
		fail(w, 404, "pack uploads are off on this server")
		return
	}
	if ct := r.Header.Get("Content-Type"); ct != "application/zip" && ct != "application/octet-stream" {
		fail(w, 415, "send the .xrpack as application/zip")
		return
	}
	if r.ContentLength <= 0 {
		fail(w, 411, "Content-Length required")
		return
	}
	if r.ContentLength > maxPack {
		fail(w, 413, "a pack can be at most 1 GiB")
		return
	}
	// Big uploads take a while on Wi-Fi.
	rc := http.NewResponseController(w)
	_ = rc.SetReadDeadline(time.Now().Add(30 * time.Minute))
	_ = rc.SetWriteDeadline(time.Now().Add(31 * time.Minute))
	id, err := s.imports.Save(http.MaxBytesReader(w, r.Body, maxPack), r.ContentLength)
	switch {
	case errors.Is(err, errBusy):
		fail(w, 429, err.Error())
	case errors.Is(err, errNotZip):
		fail(w, 400, err.Error())
	case err != nil:
		var mbe *http.MaxBytesError
		if errors.As(err, &mbe) {
			fail(w, 413, "too big")
		} else if errors.Is(err, io.ErrUnexpectedEOF) {
			fail(w, 400, "upload cut short")
		} else {
			slog.Warn("upload", "err", err.Error())
			fail(w, 500, "couldn't save the pack")
		}
	default:
		slog.Info("pack uploaded", "id", id, "bytes", r.ContentLength, "user", c.ID)
		writeJSON(w, 202, map[string]any{"id": id})
	}
}

func (s *Server) importState(w http.ResponseWriter, r *http.Request, _ claims) {
	id := r.PathValue("id")
	if s.cfg.ImportDir == "" || !validImportID(id) {
		fail(w, 404, "not found")
		return
	}
	st, err := s.imports.State(id)
	if err != nil {
		fail(w, 404, "not found")
		return
	}
	writeJSON(w, 200, st)
}

// listen runs one listener with conservative timeouts.
func listen(ctx context.Context, addr string, h http.Handler) error {
	srv := &http.Server{
		Addr:              addr,
		Handler:           h,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      60 * time.Second,
		IdleTimeout:       90 * time.Second,
		MaxHeaderBytes:    16 << 10,
		ErrorLog:          nil,
		BaseContext:       func(net.Listener) context.Context { return ctx },
	}
	go func() {
		<-ctx.Done()
		sh, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(sh)
	}()
	err := srv.ListenAndServe()
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
