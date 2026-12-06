package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const serverID = "abcdef0123456789abcdef0123456789abcdef01"

// fakePlex plays plex.tv and the owner's Plex server.
type fakePlex struct {
	tv, pms      *httptest.Server
	bypass       atomic.Bool
	pmsDown      atomic.Bool
	pinApproved  atomic.Bool
	sawTokenInQS atomic.Bool
}

func newFakePlex(t *testing.T) *fakePlex {
	f := &fakePlex{}
	users := map[string]struct {
		id    int64
		name  string
		owned *bool
	}{
		"ownertoken0001": {1, "serverowner", ptr(true)},
		"friendtoken001": {2, "friend", ptr(false)},
		"strangertok001": {3, "stranger", nil},
		"impostortok001": {4, "impostor", ptr(false)}, // display name "friend", see below
		"homekidtoken01": {5, "", ptr(false)},         // a Plex Home member: no username, title "kid"
	}
	titles := map[string]string{"impostortok001": "friend", "homekidtoken01": "kid"}
	f.tv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("X-Plex-Token") != "" {
			f.sawTokenInQS.Store(true)
		}
		tok := r.Header.Get("X-Plex-Token")
		switch {
		case r.URL.Path == "/api/v2/user":
			u, ok := users[tok]
			if !ok {
				w.WriteHeader(401)
				return
			}
			json.NewEncoder(w).Encode(map[string]any{"id": u.id, "username": u.name, "title": titles[tok], "uuid": "x"})
		case r.URL.Path == "/api/v2/resources":
			u, ok := users[tok]
			if !ok {
				w.WriteHeader(401)
				return
			}
			res := []map[string]any{{"clientIdentifier": "someone-elses-server-000", "provides": "server", "owned": true}}
			if u.owned != nil {
				res = append(res, map[string]any{"clientIdentifier": serverID, "provides": "server", "owned": *u.owned})
			}
			json.NewEncoder(w).Encode(res)
		case r.URL.Path == "/api/v2/pins" && r.Method == "POST":
			w.WriteHeader(201)
			json.NewEncoder(w).Encode(map[string]any{"id": 77, "code": "abcd1234"})
		case r.URL.Path == "/api/v2/pins/77":
			if f.pinApproved.Load() {
				json.NewEncoder(w).Encode(map[string]any{"id": 77, "authToken": "friendtoken001"})
			} else {
				json.NewEncoder(w).Encode(map[string]any{"id": 77, "authToken": nil})
			}
		default:
			w.WriteHeader(404)
		}
	}))
	f.pms = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if f.pmsDown.Load() {
			w.WriteHeader(503)
			return
		}
		switch r.URL.Path {
		case "/identity":
			json.NewEncoder(w).Encode(map[string]any{"MediaContainer": map[string]any{"machineIdentifier": serverID}})
		case "/library/sections":
			if f.bypass.Load() || r.Header.Get("X-Plex-Token") == "servertoken001" || r.Header.Get("X-Plex-Token") == "ownertoken0001" {
				w.Write([]byte(`{"MediaContainer":{}}`))
				return
			}
			w.WriteHeader(401)
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(func() { f.tv.Close(); f.pms.Close() })
	plexTV = f.tv.URL
	return f
}

func ptr[T any](v T) *T { return &v }

type env struct {
	t        *testing.T
	f        *fakePlex
	s        *Server
	lan, pub http.Handler
	dir      string
}

func newEnv(t *testing.T, extra map[string]string) *env {
	f := newFakePlex(t)
	dir := t.TempDir()
	for _, d := range []string{"timelines", "import", "status"} {
		os.MkdirAll(filepath.Join(dir, d), 0o755)
	}
	vars := map[string]string{
		"PLEX_URL":          f.pms.URL,
		"PLEX_SERVER_ID":    serverID,
		"RIPTIDE_TIMELINES": filepath.Join(dir, "timelines"),
		"RIPTIDE_IMPORT":    filepath.Join(dir, "import"),
		"RIPTIDE_STATUS":    filepath.Join(dir, "status", "status.json"),
	}
	for k, v := range extra {
		vars[k] = v
	}
	cfg, err := loadConfig(func(k string) string { return vars[k] })
	if err != nil {
		t.Fatal(err)
	}
	p := NewPlex(cfg)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if err := p.Start(ctx); err != nil {
		t.Fatal(err)
	}
	s := NewServer(cfg, p)
	return &env{t: t, f: f, s: s, lan: s.Handler(true), pub: s.Handler(false), dir: dir}
}

type req struct {
	method, path, body, remote, token string
	headers                           map[string]string
	cookies                           []*http.Cookie
}

func (e *env) do(h http.Handler, q req) *httptest.ResponseRecorder {
	var body io.Reader
	if q.body != "" {
		body = strings.NewReader(q.body)
	}
	r := httptest.NewRequest(q.method, q.path, body)
	r.RemoteAddr = q.remote
	if r.RemoteAddr == "" {
		r.RemoteAddr = "192.168.1.20:5000"
	}
	if q.body != "" {
		r.Header.Set("Content-Type", "application/json")
	}
	if q.token != "" {
		r.Header.Set("Authorization", "Bearer "+q.token)
	}
	for k, v := range q.headers {
		r.Header.Set(k, v)
	}
	for _, c := range q.cookies {
		r.AddCookie(c)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func (e *env) signIn(h http.Handler, plexToken string) (string, int) {
	w := e.do(h, req{method: "POST", path: "/api/v1/auth/plex", body: `{"plexToken":"` + plexToken + `"}`})
	var j struct {
		Token string `json:"token"`
	}
	json.Unmarshal(w.Body.Bytes(), &j)
	return j.Token, w.Code
}

func (e *env) writeTimeline(key string, v map[string]any) {
	b, _ := json.Marshal(v)
	os.WriteFile(filepath.Join(e.dir, "timelines", key+".json"), b, 0o644)
}

var sample = map[string]any{
	"v": 1, "scanner": "liquiflux-xray 1", "ratingKey": "4242", "guid": "plex://movie/secret", "title": "Secret Title",
	"animated": false, "quality": 0.7, "castIds": []int{5, 6},
	"people":   []map[string]any{{"tag": "A", "id": 5, "role": "R", "alike": []int{1, 99}}, {"tag": "B", "id": 6}},
	"spans":    [][]float64{{1, 2, 0, 0.9}, {3, 4, 7, 0.9}, {5, 4, 1, 0.9}},
	"chapters": []map[string]any{{"start": 0, "end": 600, "confidence": 0.7, "faces": 3, "title": "Ch 1"}},
	"probe":    map[string]any{"x": 1}, "stats": map[string]any{"y": 2},
}

func TestOwnerSignInAndTimeline(t *testing.T) {
	e := newEnv(t, nil)
	e.writeTimeline("4242", sample)
	tok, code := e.signIn(e.pub, "ownertoken0001")
	if code != 200 || tok == "" {
		t.Fatalf("sign in: %d", code)
	}
	w := e.do(e.pub, req{method: "GET", path: "/api/v1/timeline/4242", token: tok})
	if w.Code != 200 {
		t.Fatalf("timeline %d %s", w.Code, w.Body)
	}
	b := w.Body.String()
	for _, leak := range []string{"Secret Title", "plex://", "probe", "stats", "Ch 1", "faces"} {
		if strings.Contains(b, leak) {
			t.Errorf("timeline leaks %q: %s", leak, b)
		}
	}
	var got tlFile
	json.Unmarshal(w.Body.Bytes(), &got)
	if len(got.Spans) != 1 || len(got.People) != 2 || len(got.People[0].Alike) != 1 || *got.Quality != 0.7 {
		t.Errorf("sanitized wrong: %s", b)
	}
	if e.f.sawTokenInQS.Load() {
		t.Error("a Plex token went in a URL")
	}
	w = e.do(e.pub, req{method: "GET", path: "/api/v1/me", token: tok})
	if !strings.Contains(w.Body.String(), `"owner":true`) {
		t.Errorf("me: %s", w.Body)
	}
}

func TestTimelineNeedsSession(t *testing.T) {
	e := newEnv(t, nil)
	e.writeTimeline("4242", sample)
	for _, tok := range []string{"", "xr1.abc.def", "garbage"} {
		if w := e.do(e.pub, req{method: "GET", path: "/api/v1/timeline/4242", token: tok}); w.Code != 401 {
			t.Errorf("token %q: %d", tok, w.Code)
		}
	}
}

func TestSharedAndStrangers(t *testing.T) {
	e := newEnv(t, nil)
	if tok, code := e.signIn(e.pub, "friendtoken001"); code != 200 || tok == "" {
		t.Errorf("friend: %d", code)
	} else if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", token: tok}); !strings.Contains(w.Body.String(), `"owner":false`) {
		t.Errorf("friend is owner? %s", w.Body)
	}
	if _, code := e.signIn(e.pub, "strangertok001"); code != 403 {
		t.Errorf("stranger: %d", code)
	}
	if _, code := e.signIn(e.pub, "made-up-token-01"); code != 401 {
		t.Errorf("made up: %d", code)
	}
	if _, code := e.signIn(e.pub, `bad"token`); code != 400 && code != 401 {
		t.Errorf("bad charset: %d", code)
	}
}

func TestServerTokenViaPlex(t *testing.T) {
	e := newEnv(t, nil)
	if _, code := e.signIn(e.pub, "servertoken001"); code != 200 {
		t.Fatalf("server token: %d", code)
	}
	// With an allow list, a token without an account can't be checked against it.
	e2 := newEnv(t, map[string]string{"RIPTIDE_ALLOWED_USERS": "friend"})
	if _, code := e2.signIn(e2.pub, "servertoken001"); code != 403 {
		t.Errorf("server token with allow list: %d", code)
	}
	if _, code := e2.signIn(e2.pub, "friendtoken001"); code != 200 {
		t.Errorf("allowed friend: %d", code)
	}
	if _, code := e2.signIn(e2.pub, "ownertoken0001"); code != 200 {
		t.Errorf("owner with allow list: %d", code)
	}
	// A display name is the user's to change, so it can't stand in for a username.
	if _, code := e2.signIn(e2.pub, "impostortok001"); code != 403 {
		t.Errorf("display name matched the allow list: %d", code)
	}
	// A Plex Home member has no username; the owner picked their name, so it counts.
	e4 := newEnv(t, map[string]string{"RIPTIDE_ALLOWED_USERS": "kid"})
	if _, code := e4.signIn(e4.pub, "homekidtoken01"); code != 200 {
		t.Errorf("home member by name: %d", code)
	}
	e3 := newEnv(t, map[string]string{"RIPTIDE_OWNER_ONLY": "1"})
	if _, code := e3.signIn(e3.pub, "friendtoken001"); code != 403 {
		t.Errorf("owner only, friend: %d", code)
	}
}

func TestBypassDisablesServerTokens(t *testing.T) {
	f := newFakePlex(t)
	f.bypass.Store(true)
	dir := t.TempDir()
	cfg, _ := loadConfig(func(k string) string {
		return map[string]string{"PLEX_URL": f.pms.URL, "PLEX_SERVER_ID": serverID, "RIPTIDE_TIMELINES": dir}[k]
	})
	p := NewPlex(cfg)
	if err := p.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !p.bypass.Load() {
		t.Fatal("bypass not noticed")
	}
	if _, err := p.Verify(context.Background(), "anything-at-all"); err == nil {
		t.Error("bypass let a made-up token in")
	}
	if u, err := p.Verify(context.Background(), "ownertoken0001"); err != nil || !u.Owner {
		t.Errorf("owner via plex.tv still works: %v", err)
	}
}

// Plex unreachable when the API starts (an Unraid reboot), then up and waving the container
// through: a made-up token must not get in during the gap before the next periodic check.
func TestBypassFailsClosedWhenPlexWasDownAtStart(t *testing.T) {
	f := newFakePlex(t)
	f.pmsDown.Store(true)
	cfg, _ := loadConfig(func(k string) string {
		return map[string]string{"PLEX_URL": f.pms.URL, "PLEX_SERVER_ID": serverID, "RIPTIDE_TIMELINES": t.TempDir()}[k]
	})
	p := NewPlex(cfg)
	if err := p.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !p.bypass.Load() {
		t.Fatal("bypass should start as assumed until Plex answers")
	}
	if _, err := p.Verify(context.Background(), "servertoken001"); err == nil {
		t.Error("server token trusted while Plex couldn't be asked")
	}
	f.pmsDown.Store(false)
	f.bypass.Store(true)
	if _, err := p.Verify(context.Background(), "madeuptoken0001"); err == nil {
		t.Error("made-up token got in while Plex waves the container through")
	}
	f.bypass.Store(false)
	if u, err := p.Verify(context.Background(), "servertoken002"); err == nil {
		t.Errorf("unknown server token accepted: %+v", u)
	}
	if u, err := p.Verify(context.Background(), "servertoken001"); err != nil || u.Owner {
		t.Errorf("shared user's server token once Plex requires tokens: %+v %v", u, err)
	}
}

// Plex starts waving the container through after a clean start check: the very next
// sign-in must notice, not the next 10-minute check.
func TestBypassNoticedAtSignIn(t *testing.T) {
	f := newFakePlex(t)
	cfg, _ := loadConfig(func(k string) string {
		return map[string]string{"PLEX_URL": f.pms.URL, "PLEX_SERVER_ID": serverID, "RIPTIDE_TIMELINES": t.TempDir()}[k]
	})
	p := NewPlex(cfg)
	if err := p.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	if p.bypass.Load() {
		t.Fatal("clean start reported a bypass")
	}
	f.bypass.Store(true)
	if _, err := p.Verify(context.Background(), "madeuptoken0002"); err == nil {
		t.Error("made-up token got in right after Plex started waving the container through")
	}
	if !p.bypass.Load() {
		t.Error("bypass not recorded")
	}
}

func TestLANPortRefusesTunnelAndOutsiders(t *testing.T) {
	e := newEnv(t, nil)
	if w := e.do(e.lan, req{method: "GET", path: "/api/v1/me", headers: map[string]string{"Cf-Ray": "abc"}}); w.Code != 421 {
		t.Errorf("tunnel on LAN port: %d", w.Code)
	}
	if w := e.do(e.lan, req{method: "GET", path: "/", remote: "8.8.8.8:1234"}); w.Code != 403 {
		t.Errorf("internet address on LAN port: %d", w.Code)
	}
	if w := e.do(e.lan, req{method: "GET", path: "/healthz", remote: "127.0.0.1:1"}); w.Code != 200 {
		t.Errorf("healthz: %d", w.Code)
	}
}

func TestPublicPortHasNoAdmin(t *testing.T) {
	e := newEnv(t, nil)
	tok, _ := e.signIn(e.pub, "ownertoken0001")
	for _, p := range []string{"/api/v1/status", "/api/v1/admin/import/0123456789abcdef0123456789abcdef"} {
		if w := e.do(e.pub, req{method: "GET", path: p, token: tok}); w.Code != 404 {
			t.Errorf("public %s: %d", p, w.Code)
		}
	}
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/admin/import", token: tok, body: "PK\x03\x04"}); w.Code != 404 && w.Code != 405 {
		t.Errorf("public import: %d", w.Code)
	}
	if w := e.do(e.lan, req{method: "GET", path: "/api/v1/status", token: tok}); w.Code != 200 {
		t.Errorf("LAN status: %d", w.Code)
	}
	friend, _ := e.signIn(e.lan, "friendtoken001")
	if w := e.do(e.lan, req{method: "GET", path: "/api/v1/status", token: friend}); w.Code != 403 {
		t.Errorf("friend status: %d", w.Code)
	}
}

func TestPathsCantEscape(t *testing.T) {
	e := newEnv(t, nil)
	os.WriteFile(filepath.Join(e.dir, "secret.json"), []byte(`{"v":1,"ratingKey":"1"}`), 0o644)
	os.Symlink(filepath.Join(e.dir, "secret.json"), filepath.Join(e.dir, "timelines", "1.json"))
	tok, _ := e.signIn(e.pub, "ownertoken0001")
	for _, p := range []string{"/api/v1/timeline/..%2fsecret", "/api/v1/timeline/1", "/api/v1/timeline/4242.json", "/api/v1/timeline/-1", "/api/v1/timeline/1234567890123"} {
		if w := e.do(e.pub, req{method: "GET", path: p, token: tok}); w.Code == 200 {
			t.Errorf("%s answered 200: %s", p, w.Body)
		}
	}
	// A file whose ratingKey doesn't match its name isn't served.
	e.writeTimeline("5", map[string]any{"v": 1, "ratingKey": "6", "people": []any{}, "spans": []any{}})
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/timeline/5", token: tok}); w.Code == 200 {
		t.Error("mismatched ratingKey served")
	}
}

func TestSessionTampering(t *testing.T) {
	s := NewSessions(time.Hour)
	tok, _ := s.Issue(User{ID: "2", Username: "friend"})
	if _, err := s.Check(tok); err != nil {
		t.Fatal(err)
	}
	p := strings.Split(strings.TrimPrefix(tok, tokenPrefix), ".")
	forged := b64.EncodeToString([]byte(`{"id":"1","username":"x","owner":true,"exp":9999999999,"sid":"aa"}`))
	if _, err := s.Check(tokenPrefix + forged + "." + p[1]); err == nil {
		t.Error("forged payload accepted")
	}
	other := NewSessions(time.Hour)
	if _, err := other.Check(tok); err == nil {
		t.Error("token from another key (a restart) accepted")
	}
	c, _ := s.Check(tok)
	s.Revoke(c)
	if _, err := s.Check(tok); err == nil {
		t.Error("revoked accepted")
	}
	s2 := NewSessions(time.Hour)
	tok2, _ := s2.Issue(User{ID: "2"})
	s2.now = func() time.Time { return time.Now().Add(2 * time.Hour) }
	if _, err := s2.Check(tok2); err == nil {
		t.Error("expired accepted")
	}
}

func TestStrikesLockOut(t *testing.T) {
	e := newEnv(t, nil)
	e.s.auth = NewLimiter(1000, 1000, 100)
	for i := 0; i < 10; i++ {
		e.signIn(e.pub, "made-up-token-"+string(rune('a'+i))+"x")
	}
	if _, code := e.signIn(e.pub, "ownertoken0001"); code != 429 {
		t.Errorf("after 10 failures: %d", code)
	}
	// Another visitor isn't affected.
	w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", remote: "192.168.1.99:1", body: `{"plexToken":"ownertoken0001"}`})
	if w.Code != 200 {
		t.Errorf("other visitor: %d", w.Code)
	}
}

func TestVisitorAddressOnlyFromTrustedProxy(t *testing.T) {
	e := newEnv(t, map[string]string{"RIPTIDE_TRUSTED_PROXIES": "172.18.0.5"})
	e.s.auth = NewLimiter(1000, 1000, 100)
	for i := 0; i < 10; i++ {
		// Through cloudflared: the visitor's address counts.
		e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", remote: "172.18.0.5:1", headers: map[string]string{"Cf-Connecting-Ip": "203.0.113.9"}, body: `{"plexToken":"nopenopenope"}`})
	}
	w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", remote: "172.18.0.5:1", headers: map[string]string{"Cf-Connecting-Ip": "203.0.113.10"}, body: `{"plexToken":"ownertoken0001"}`})
	if w.Code != 200 {
		t.Errorf("a different visitor through the tunnel was locked out: %d", w.Code)
	}
	// Anyone else can't pick their own address.
	for i := 0; i < 10; i++ {
		e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", remote: "192.168.1.7:1", headers: map[string]string{"Cf-Connecting-Ip": "198.51.100." + string(rune('0'+i))}, body: `{"plexToken":"nopenopenope"}`})
	}
	w = e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", remote: "192.168.1.7:1", body: `{"plexToken":"ownertoken0001"}`})
	if w.Code != 429 {
		t.Errorf("spoofed Cf-Connecting-Ip dodged the lockout: %d", w.Code)
	}
}

func TestPinFlowAndCookies(t *testing.T) {
	e := newEnv(t, nil)
	same := map[string]string{"Sec-Fetch-Site": "same-origin"}
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin", body: "{}"}); w.Code != 403 {
		t.Errorf("pin without same-origin: %d", w.Code)
	}
	w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin", body: "{}", headers: same})
	if w.Code != 200 || !strings.Contains(w.Body.String(), "app.plex.tv/auth") {
		t.Fatalf("pin: %d %s", w.Code, w.Body)
	}
	pc := w.Result().Cookies()
	if len(pc) != 1 || pc[0].Name != pinCookie || !pc[0].HttpOnly || pc[0].SameSite != http.SameSiteStrictMode || pc[0].MaxAge != 600 {
		t.Fatalf("pin cookie: %+v", pc)
	}
	w = e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: pc})
	if !strings.Contains(w.Body.String(), `"done":false`) {
		t.Fatalf("check before approval: %s", w.Body)
	}
	e.f.pinApproved.Store(true)
	w = e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: pc})
	if !strings.Contains(w.Body.String(), `"done":true`) {
		t.Fatalf("check after approval: %s", w.Body)
	}
	var sess *http.Cookie
	for _, c := range w.Result().Cookies() {
		if c.Name == sessionCookie {
			sess = c
		}
	}
	if sess == nil || !sess.HttpOnly || sess.SameSite != http.SameSiteStrictMode {
		t.Fatalf("session cookie: %+v", sess)
	}
	if strings.Contains(w.Body.String(), "friendtoken001") {
		t.Error("Plex token reached the browser")
	}
	// The PIN is used up: a saved copy of its cookie signs nobody in.
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: pc, remote: "192.168.1.99:5000"}); w.Code != 400 {
		t.Errorf("replayed pin cookie: %d %s", w.Code, w.Body)
	}
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", cookies: []*http.Cookie{sess}}); w.Code != 200 {
		t.Errorf("me with cookie: %d", w.Code)
	}
	// A cookie POST from another site doesn't count, and clears no cookies.
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/logout", body: "{}", cookies: []*http.Cookie{sess}, headers: map[string]string{"Sec-Fetch-Site": "cross-site"}}); w.Code != 403 || len(w.Result().Cookies()) != 0 {
		t.Errorf("cross-site logout: %d %v", w.Code, w.Result().Cookies())
	}
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", cookies: []*http.Cookie{sess}}); w.Code != 200 {
		t.Error("cross-site logout revoked the session")
	}
	// An app's sign-out (Bearer, no browser headers) still works.
	tok, _ := e.signIn(e.pub, "friendtoken001")
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/logout", body: "{}", token: tok}); w.Code != 200 {
		t.Errorf("app logout: %d", w.Code)
	}
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", token: tok}); w.Code != 401 {
		t.Errorf("session after app logout: %d", w.Code)
	}
	// A forged PIN cookie is refused.
	bad := &http.Cookie{Name: pinCookie, Value: "eA.eA"}
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: []*http.Cookie{bad}}); w.Code != 400 {
		t.Errorf("forged pin cookie: %d", w.Code)
	}
}

func TestUpload(t *testing.T) {
	e := newEnv(t, nil)
	owner, _ := e.signIn(e.lan, "ownertoken0001")
	friend, _ := e.signIn(e.lan, "friendtoken001")
	up := func(tok, body, ctype string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/api/v1/admin/import", bytes.NewReader([]byte(body)))
		r.RemoteAddr = "192.168.1.20:1"
		r.Header.Set("Authorization", "Bearer "+tok)
		r.Header.Set("Content-Type", ctype)
		w := httptest.NewRecorder()
		e.lan.ServeHTTP(w, r)
		return w
	}
	if w := up(friend, "PK\x03\x04rest", "application/zip"); w.Code != 403 {
		t.Errorf("friend upload: %d", w.Code)
	}
	if w := up(owner, "not a zip", "application/zip"); w.Code != 400 {
		t.Errorf("non-zip: %d", w.Code)
	}
	if w := up(owner, "PK\x03\x04rest", "text/plain"); w.Code != 415 {
		t.Errorf("wrong type: %d", w.Code)
	}
	w := up(owner, "PK\x03\x04rest", "application/zip")
	if w.Code != 202 {
		t.Fatalf("upload: %d %s", w.Code, w.Body)
	}
	var j struct{ ID string }
	json.Unmarshal(w.Body.Bytes(), &j)
	if _, err := os.Stat(filepath.Join(e.dir, "import", "upload-"+j.ID+".xrpack")); err != nil {
		t.Fatal(err)
	}
	st := e.do(e.lan, req{method: "GET", path: "/api/v1/admin/import/" + j.ID, token: owner})
	if !strings.Contains(st.Body.String(), "queued") {
		t.Errorf("state: %s", st.Body)
	}
	up(owner, "PK\x03\x04rest", "application/zip")
	up(owner, "PK\x03\x04rest", "application/zip")
	if w := up(owner, "PK\x03\x04rest", "application/zip"); w.Code != 429 {
		t.Errorf("fourth waiting pack: %d", w.Code)
	}
	if es, _ := os.ReadDir(filepath.Join(e.dir, "import")); len(es) != 3 {
		t.Errorf("import folder has %d entries (leftover .part?)", len(es))
	}
}

func TestStrictJSON(t *testing.T) {
	e := newEnv(t, nil)
	for _, b := range []string{`{"plexToken":"ownertoken0001","x":1}`, `{"plexToken":"ownertoken0001"}{}`, `[]`, strings.Repeat(" ", 5000) + `{}`} {
		w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/plex", body: b})
		if w.Code != 400 {
			t.Errorf("%.40q: %d", b, w.Code)
		}
	}
}

func TestSecurityHeaders(t *testing.T) {
	e := newEnv(t, nil)
	w := e.do(e.pub, req{method: "GET", path: "/"})
	if w.Code != 200 {
		t.Fatal(w.Code)
	}
	for _, h := range []string{"Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy"} {
		if w.Header().Get(h) == "" {
			t.Errorf("missing %s", h)
		}
	}
	w = e.do(e.pub, req{method: "GET", path: "/", remote: "192.168.1.2:1", headers: map[string]string{"Cf-Connecting-Ip": "1.2.3.4", "X-Forwarded-Proto": "https"}})
	if w.Header().Get("Strict-Transport-Security") == "" {
		t.Error("no HSTS through the tunnel")
	}
}

func TestSettings(t *testing.T) {
	e := newEnv(t, nil)
	owner, _ := e.signIn(e.lan, "ownertoken0001")
	friend, _ := e.signIn(e.lan, "friendtoken001")
	path := filepath.Join(e.s.cfg.ImportDir, settingsRequestFile)
	if w := e.do(e.pub, req{method: "POST", path: "/api/v1/admin/settings", token: owner, body: `{"scanning":true}`}); w.Code != 404 && w.Code != 405 {
		t.Fatalf("public port has settings: %d", w.Code)
	}
	if w := e.do(e.lan, req{method: "POST", path: "/api/v1/admin/settings", token: friend, body: `{"scanning":true}`}); w.Code != 403 {
		t.Fatalf("non-owner: %d", w.Code)
	}
	for _, bad := range []string{`{"workers":9}`, `{"batch":0}`, `{"intervalMin":4}`, `{"hours":"25-01"}`, `{"hours":"1-7"}`, `{"evil":1}`, `{"workers":"2"}`} {
		if w := e.do(e.lan, req{method: "POST", path: "/api/v1/admin/settings", token: owner, body: bad}); w.Code != 400 {
			t.Fatalf("%s: %d", bad, w.Code)
		}
	}
	if _, err := os.Stat(path); err == nil {
		t.Fatal("rejected settings were written")
	}
	w := e.do(e.lan, req{method: "POST", path: "/api/v1/admin/settings", token: owner, body: `{"scanning":true,"workers":2,"hours":"01-07"}`})
	if w.Code != 202 {
		t.Fatalf("owner: %d %s", w.Code, w.Body)
	}
	b, err := os.ReadFile(path)
	if err != nil || string(b) != `{"scanning":true,"workers":2,"hours":"01-07"}` {
		t.Fatalf("request file: %q %v", b, err)
	}
}

// Copies of one PIN cookie polled from many addresses share one PIN's poll budget.
func TestPinPollLimitedPerPin(t *testing.T) {
	e := newEnv(t, nil)
	same := map[string]string{"Sec-Fetch-Site": "same-origin"}
	pc := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin", body: "{}", headers: same}).Result().Cookies()
	codes := []int{}
	for i := 0; i < 8; i++ {
		w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: pc, remote: "10.0.0." + strconv.Itoa(i+1) + ":5000"})
		codes = append(codes, w.Code)
	}
	if codes[4] != 200 || codes[5] != 429 {
		t.Errorf("polls from 8 addresses: %v", codes)
	}
}

func TestPinsSingleUse(t *testing.T) {
	p := NewPins()
	now := time.Unix(1000, 0)
	p.now = func() time.Time { return now }
	if p.Open(1) || p.Take(1) {
		t.Error("unknown PIN is open")
	}
	p.Add(1, time.Minute)
	if !p.Open(1) || !p.Take(1) || p.Open(1) || p.Take(1) {
		t.Error("PIN not single-use")
	}
	p.Add(2, time.Minute)
	now = now.Add(time.Minute)
	if p.Open(2) || p.Take(2) {
		t.Error("expired PIN is open")
	}
}

// Without PLEX_SERVER_ID, the server id comes from whatever answers at PLEX_URL, so the PMS
// fallback (which believes that answer about tokens) is off unless asked for.
func TestPMSFallbackNeedsPinnedServer(t *testing.T) {
	unpinned := newEnv(t, map[string]string{"PLEX_SERVER_ID": ""})
	if _, code := unpinned.signIn(unpinned.pub, "servertoken001"); code != 401 {
		t.Errorf("server token, unpinned: %d", code)
	}
	if _, code := unpinned.signIn(unpinned.pub, "friendtoken001"); code != 200 {
		t.Errorf("plex.tv sign-in, unpinned: %d", code)
	}
	optIn := newEnv(t, map[string]string{"PLEX_SERVER_ID": "", "RIPTIDE_PMS_FALLBACK": "1"})
	if _, code := optIn.signIn(optIn.pub, "servertoken001"); code != 200 {
		t.Errorf("server token, unpinned with RIPTIDE_PMS_FALLBACK=1: %d", code)
	}
	off := newEnv(t, map[string]string{"RIPTIDE_PMS_FALLBACK": "0"})
	if _, code := off.signIn(off.pub, "servertoken001"); code != 401 {
		t.Errorf("server token, pinned with RIPTIDE_PMS_FALLBACK=0: %d", code)
	}
	// Pinned, but PLEX_URL answers as another server: its word on tokens isn't taken.
	other := newEnv(t, map[string]string{"PLEX_SERVER_ID": "someone-elses-server-000"})
	if _, code := other.signIn(other.pub, "servertoken001"); code != 401 {
		t.Errorf("server token, PLEX_URL is another server: %d", code)
	}
	// Plex down at start, so the pinned id couldn't be checked then: it's checked before the
	// first server token is trusted.
	f := newFakePlex(t)
	f.pmsDown.Store(true)
	cfg, _ := loadConfig(func(k string) string {
		return map[string]string{"PLEX_URL": f.pms.URL, "PLEX_SERVER_ID": "someone-elses-server-000", "RIPTIDE_TIMELINES": t.TempDir()}[k]
	})
	p := NewPlex(cfg)
	if err := p.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	f.pmsDown.Store(false)
	if _, err := p.Verify(context.Background(), "servertoken001"); err == nil {
		t.Error("server token trusted from an unchecked PLEX_URL that is another server")
	}
}

// Unpinned, the owner signs in as before but gets no admin routes.
func TestOwnerFeaturesNeedPinnedServer(t *testing.T) {
	e := newEnv(t, map[string]string{"PLEX_SERVER_ID": ""})
	tok, code := e.signIn(e.lan, "ownertoken0001")
	if code != 200 {
		t.Fatalf("owner sign-in, unpinned: %d", code)
	}
	if w := e.do(e.lan, req{method: "GET", path: "/api/v1/status", token: tok}); w.Code != 403 || !strings.Contains(w.Body.String(), "PLEX_SERVER_ID") {
		t.Errorf("status, unpinned: %d %s", w.Code, w.Body)
	}
	if w := e.do(e.lan, req{method: "POST", path: "/api/v1/admin/import", token: tok, body: "x", headers: map[string]string{"Content-Type": "application/zip"}}); w.Code != 403 {
		t.Errorf("import, unpinned: %d", w.Code)
	}
	if w := e.do(e.lan, req{method: "GET", path: "/api/v1/me", token: tok}); w.Code != 200 {
		t.Errorf("me, unpinned: %d", w.Code)
	}
}
