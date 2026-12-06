package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// plexTV is a var only so the tests can point it at a fake.
var plexTV = "https://plex.tv"

const product = "Liquiflux Riptide"

var (
	errNoAccess  = errors.New("this Plex account has no access to this server")
	errNotAllowd = errors.New("this Plex account isn't allowed on this Riptide server")
	errBadToken  = errors.New("Plex didn't accept that sign-in")
	errPlexDown  = errors.New("couldn't reach Plex to check the sign-in; try again shortly")
)

// Plex checks sign-ins. A token is only ever sent to plex.tv or to this owner's own Plex
// server, in a header, and is forgotten after the check (only its SHA-256 is cached).
type Plex struct {
	cfg      Config
	clientID string
	tv       *http.Client
	pms      *http.Client
	serverID atomic.Value // string
	bypass   atomic.Bool  // Plex lets this container in without a token: the PMS check is off
	idOK     atomic.Bool  // PLEX_URL has said it is ServerID (guards a mistyped PLEX_URL, not a spoofer)
	probeMu  sync.Mutex   // one bypass probe at a time
	calls    *Bucket      // all calls out to Plex, so nobody can use us to hammer plex.tv

	mu    sync.Mutex
	cache map[string]cached
}

type cached struct {
	u   User
	err error
	exp time.Time
}

func noRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

func NewPlex(cfg Config) *Plex {
	p := &Plex{
		cfg:   cfg,
		tv:    &http.Client{Timeout: 10 * time.Second, CheckRedirect: noRedirect},
		pms:   &http.Client{Timeout: 8 * time.Second, CheckRedirect: noRedirect},
		calls: NewBucket(5, 30),
		cache: map[string]cached{},
	}
	// Fail closed: until Plex has actually been asked, assume it might wave this container
	// through, so shared users' server tokens aren't trusted before that's ruled out.
	p.bypass.Store(true)
	if cfg.ServerID != "" {
		p.setServer(cfg.ServerID)
	}
	return p
}

func (p *Plex) setServer(id string) {
	p.serverID.Store(id)
	// Stable per server, so plex.tv's "authorized devices" list doesn't fill up.
	// The seed keeps its X-Ray era name on purpose: changing it would give the server a new
	// client identifier, and plex.tv would list it as a new device.
	p.clientID = "liquiflux-xray-" + hashHex("liquiflux-xray|" + id)[:24]
}

func (p *Plex) ServerID() string { s, _ := p.serverID.Load().(string); return s }

// Start learns the server's id (if not configured) and keeps checking that Plex doesn't let
// unauthenticated requests from this container in, which would make the token check useless.
func (p *Plex) Start(ctx context.Context) error {
	if p.ServerID() == "" {
		var err error
		for i := 0; i < 30; i++ {
			var id string
			if id, err = p.identity(ctx); err == nil {
				if p.cfg.ServerID != "" && id != p.cfg.ServerID {
					return fmt.Errorf("PLEX_URL is server %s, not PLEX_SERVER_ID", id)
				}
				p.setServer(id)
				break
			}
			slog.Warn("waiting for Plex", "err", err.Error())
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(10 * time.Second):
			}
		}
		if p.ServerID() == "" {
			return fmt.Errorf("couldn't get the Plex server's id from PLEX_URL: %w", err)
		}
		p.idOK.Store(true)
		// Whoever answered at PLEX_URL just now decides which server's owner counts as the owner.
		slog.Warn("PLEX_SERVER_ID is not set, so this server id was taken from whatever answered at PLEX_URL; set PLEX_SERVER_ID to it to pin it (shared users' server tokens stay off until then, unless RIPTIDE_PMS_FALLBACK=1)", "PLEX_SERVER_ID", p.ServerID(), "serverTokens", p.cfg.PMSFallback)
	} else if p.cfg.PMSFallback && p.cfg.PlexURL != "" {
		_ = p.checkIdentity(ctx) // if Plex is down now, verifyOnServer asks before the first server token
	}
	slog.Info("plex server", "machineIdentifier", p.ServerID(), "serverTokens", p.cfg.PMSFallback && p.cfg.PlexURL != "")
	if p.cfg.PMSFallback && p.cfg.PlexURL != "" {
		p.checkBypass(ctx)
		go func() {
			t := time.NewTicker(10 * time.Minute)
			defer t.Stop()
			for {
				select {
				case <-ctx.Done():
					return
				case <-t.C:
					p.checkBypass(ctx)
				}
			}
		}()
	}
	return nil
}

func (p *Plex) identity(ctx context.Context) (string, error) {
	var j struct {
		MediaContainer struct {
			MachineIdentifier string `json:"machineIdentifier"`
		} `json:"MediaContainer"`
	}
	st, err := p.getJSON(ctx, p.pms, p.cfg.PlexURL+"/identity", "", &j)
	if err != nil {
		return "", err
	}
	if st != 200 || !validServerID(j.MediaContainer.MachineIdentifier) {
		return "", fmt.Errorf("Plex /identity answered %d", st)
	}
	return j.MediaContainer.MachineIdentifier, nil
}

// checkIdentity asks PLEX_URL which server it is, once it has answered. /identity needs no
// token, so this only catches PLEX_URL pointing at the wrong server, not someone spoofing it.
// It answers errPlexDown when PLEX_URL couldn't be asked, errBadToken when it's another server.
func (p *Plex) checkIdentity(ctx context.Context) error {
	if p.idOK.Load() {
		return nil
	}
	id, err := p.identity(ctx)
	if err != nil {
		return errPlexDown
	}
	if id != p.ServerID() {
		slog.Error("PLEX_URL answers as a different Plex server than PLEX_SERVER_ID; shared users' server tokens are refused", "plexUrlServer", id)
		return errBadToken
	}
	p.idOK.Store(true)
	return nil
}

// If Plex answers a made-up token with 200, it's treating this container as a trusted
// network ("List of IP addresses and networks that are allowed without auth"), and a PMS
// check would wave anyone through. Then only plex.tv sign-ins are accepted.
// It answers false (Plex couldn't be asked) when it leaves the last answer in place.
func (p *Plex) checkBypass(ctx context.Context) bool {
	p.probeMu.Lock()
	defer p.probeMu.Unlock()
	return p.probeLocked(ctx)
}

func (p *Plex) probeLocked(ctx context.Context) bool {
	st, err := p.getJSON(ctx, p.pms, p.cfg.PlexURL+"/library/sections", "riptide-not-a-token-"+hashHex(p.ServerID() + "|" + randHex(6))[:16], nil)
	if err != nil || st >= 500 {
		return false // Plex down: leave the last answer (which starts as "bypassed")
	}
	was := p.bypass.Swap(st != 401 && st != 403)
	if p.bypass.Load() && !was {
		slog.Warn("Plex accepts requests from this container without a valid token; shared users' server tokens are NOT accepted until that's fixed (Plex > Settings > Network > allowed without auth)", "status", st)
	} else if !p.bypass.Load() && was {
		slog.Info("Plex requires tokens; shared users' server tokens accepted")
	}
	return true
}

// freshBypass asks Plex, right now, whether it lets requests from this container in without
// a token, so a server token is only trusted just after Plex refused a made-up one. When Plex
// can't be asked it says so (errPlexDown) and nothing is trusted (fail closed).
func (p *Plex) freshBypass(ctx context.Context) (bool, error) {
	p.probeMu.Lock()
	defer p.probeMu.Unlock()
	if !p.calls.Allow() || !p.probeLocked(ctx) {
		return true, errPlexDown
	}
	return p.bypass.Load(), nil
}

// Verify says who a Plex token belongs to and whether they may use Riptide.
func (p *Plex) Verify(ctx context.Context, token string) (User, error) {
	if !validPlexToken(token) {
		return User{}, errBadToken
	}
	k := hashHex(token)
	p.mu.Lock()
	if c, ok := p.cache[k]; ok && time.Now().Before(c.exp) {
		p.mu.Unlock()
		return c.u, c.err
	}
	p.mu.Unlock()

	u, err := p.verify(ctx, token)
	if errors.Is(err, errPlexDown) {
		return u, err // not cached: try again soon
	}
	ttl := 10 * time.Minute
	if err != nil {
		ttl = 2 * time.Minute
	}
	p.mu.Lock()
	if len(p.cache) > 5000 {
		now := time.Now()
		for key, c := range p.cache {
			if now.After(c.exp) {
				delete(p.cache, key)
			}
		}
		if len(p.cache) > 5000 {
			p.cache = map[string]cached{}
		}
	}
	p.cache[k] = cached{u: u, err: err, exp: time.Now().Add(ttl)}
	p.mu.Unlock()
	return u, err
}

func (p *Plex) verify(ctx context.Context, token string) (User, error) {
	server := p.ServerID()
	if server == "" {
		return User{}, errPlexDown
	}
	if !p.calls.Allow() {
		return User{}, errPlexDown
	}
	var me struct {
		ID       int64  `json:"id"`
		UUID     string `json:"uuid"`
		Username string `json:"username"`
		Title    string `json:"title"`
	}
	st, err := p.getJSON(ctx, p.tv, plexTV+"/api/v2/user", token, &me)
	if err != nil {
		return User{}, errPlexDown
	}
	switch {
	case st == 200 && me.ID > 0:
		var res []struct {
			ClientIdentifier string `json:"clientIdentifier"`
			Provides         string `json:"provides"`
			Owned            bool   `json:"owned"`
		}
		if !p.calls.Allow() {
			return User{}, errPlexDown
		}
		st, err = p.getJSON(ctx, p.tv, plexTV+"/api/v2/resources?includeHttps=0&includeRelay=0", token, &res)
		if err != nil || st >= 500 {
			return User{}, errPlexDown
		}
		if st != 200 {
			return User{}, errBadToken
		}
		name := me.Username
		if name == "" {
			name = me.Title // Plex Home members may have no username
		}
		u := User{ID: strconv.FormatInt(me.ID, 10), Username: clean(name)}
		found := false
		for _, r := range res {
			if r.ClientIdentifier == server && strings.Contains(r.Provides, "server") {
				found, u.Owner = true, r.Owned
				break
			}
		}
		if !found {
			return User{}, errNoAccess
		}
		return u, p.allowed(u, me.Username, me.Title)
	case st == 401 || st == 403 || st == 422 || st == 200:
		// Not a plex.tv account token. Liquiflux stores the token Plex gave it for this
		// server, which for a shared user is a server token that only the server knows.
		return p.verifyOnServer(ctx, token)
	case st >= 500 || st == 429:
		return User{}, errPlexDown
	default:
		return User{}, errBadToken
	}
}

func (p *Plex) verifyOnServer(ctx context.Context, token string) (User, error) {
	if !p.cfg.PMSFallback || p.cfg.PlexURL == "" {
		return User{}, errBadToken
	}
	if !p.idOK.Load() {
		if !p.calls.Allow() {
			return User{}, errPlexDown
		}
		if err := p.checkIdentity(ctx); err != nil {
			return User{}, err
		}
	}
	if p.bypass.Load() {
		// Plex waved this container through last time, or hasn't been asked yet: ask again
		// now (it may have been fixed) rather than trust anything.
		if bypassed, err := p.freshBypass(ctx); err != nil {
			return User{}, err
		} else if bypassed {
			return User{}, errBadToken
		}
	}
	if !p.calls.Allow() {
		return User{}, errPlexDown
	}
	st, err := p.getJSON(ctx, p.pms, p.cfg.PlexURL+"/library/sections", token, nil)
	if err != nil || st >= 500 {
		return User{}, errPlexDown
	}
	if st != 200 {
		return User{}, errBadToken
	}
	// Plex accepted it. Make sure, right now, that Plex isn't accepting anything at all from
	// this container (a network added to "allowed without auth" since the last check).
	if bypassed, err := p.freshBypass(ctx); err != nil {
		return User{}, err
	} else if bypassed {
		return User{}, errBadToken
	}
	u := User{ID: "pms:" + hashHex("pms|" + token)[:16], Username: "Plex user"}
	// Without an account there's no name to check against an allow list.
	if len(p.cfg.AllowedUsers) > 0 || p.cfg.OwnerOnly {
		return User{}, errNotAllowd
	}
	return u, nil
}

func (p *Plex) allowed(u User, username, title string) error {
	if u.Owner {
		return nil
	}
	if p.cfg.OwnerOnly {
		return errNotAllowd
	}
	if len(p.cfg.AllowedUsers) == 0 {
		return nil
	}
	// The account id and the username are fixed by Plex. The display name ("title") is
	// whatever the person types, so it only counts for Plex Home members, who have no
	// username and whose names the owner sets.
	keys := []string{u.ID, strings.ToLower(username)}
	if username == "" {
		keys = append(keys, strings.ToLower(title))
	}
	for _, k := range keys {
		if k != "" && p.cfg.AllowedUsers[k] {
			return nil
		}
	}
	return errNotAllowd
}

func (p *Plex) headers(r *http.Request, token string) {
	r.Header.Set("Accept", "application/json")
	r.Header.Set("X-Plex-Client-Identifier", p.clientID)
	r.Header.Set("X-Plex-Product", product)
	r.Header.Set("X-Plex-Version", Version)
	if token != "" {
		r.Header.Set("X-Plex-Token", token)
	}
}

// getJSON GETs u and decodes up to 1 MiB of JSON into v (when the answer is 200 and v isn't nil).
func (p *Plex) getJSON(ctx context.Context, c *http.Client, u, token string, v any) (int, error) {
	return p.do(ctx, c, http.MethodGet, u, token, v)
}

func (p *Plex) do(ctx context.Context, c *http.Client, method, u, token string, v any) (int, error) {
	req, err := http.NewRequestWithContext(ctx, method, u, nil)
	if err != nil {
		return 0, err
	}
	p.headers(req, token)
	resp, err := c.Do(req)
	if err != nil {
		// url.Error would carry the URL; ours never hold a token, but be strict anyway.
		var ue *url.Error
		if errors.As(err, &ue) {
			return 0, ue.Err
		}
		return 0, err
	}
	defer resp.Body.Close()
	body := io.LimitReader(resp.Body, 1<<20)
	if (resp.StatusCode == 200 || resp.StatusCode == 201) && v != nil {
		if err := json.NewDecoder(body).Decode(v); err != nil {
			return resp.StatusCode, fmt.Errorf("bad JSON from Plex: %w", err)
		}
	}
	_, _ = io.Copy(io.Discard, body)
	return resp.StatusCode, nil
}

// Pins, for the sign-in page (the same flow Seerr uses): we ask plex.tv for a PIN, the browser
// opens Plex's sign-in page with its code, and we poll the PIN for the token.
type Pin struct {
	ID   int64  `json:"id"`
	Code string `json:"code"`
}

func (p *Plex) NewPin(ctx context.Context) (Pin, error) {
	var pin Pin
	if p.ServerID() == "" || !p.calls.Allow() {
		return pin, errPlexDown
	}
	st, err := p.do(ctx, p.tv, http.MethodPost, plexTV+"/api/v2/pins?strong=true", "", &pin)
	if err != nil || (st != 200 && st != 201) || pin.ID <= 0 || pin.Code == "" || len(pin.Code) > 64 {
		return Pin{}, errPlexDown
	}
	return pin, nil
}

// PinToken is "" until the person has approved the sign-in on Plex's page.
func (p *Plex) PinToken(ctx context.Context, id int64) (string, error) {
	if !p.calls.Allow() {
		return "", errPlexDown
	}
	var j struct {
		AuthToken *string `json:"authToken"`
	}
	st, err := p.getJSON(ctx, p.tv, plexTV+"/api/v2/pins/"+strconv.FormatInt(id, 10), "", &j)
	if err != nil || st >= 500 {
		return "", errPlexDown
	}
	if st != 200 {
		return "", errBadToken // expired
	}
	if j.AuthToken == nil {
		return "", nil
	}
	return *j.AuthToken, nil
}

func (p *Plex) AuthURL(pin Pin) string {
	q := url.Values{}
	q.Set("clientID", p.clientID)
	q.Set("code", pin.Code)
	q.Set("context[device][product]", product)
	return "https://app.plex.tv/auth#?" + q.Encode()
}

// clean keeps a display name printable and short.
func clean(s string) string {
	var b strings.Builder
	for _, r := range s {
		if r >= 0x20 && r != 0x7f && b.Len() < 64 {
			b.WriteRune(r)
		}
	}
	return b.String()
}
