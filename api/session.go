package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"time"
)

// User is who a session belongs to. Nothing here is secret; the Plex token that proved it is
// never kept.
type User struct {
	ID       string `json:"id"`       // plex.tv account id, or "pms:<hash>" for a token only Plex vouched for
	Username string `json:"username"` // for the log and the sign-in page
	Owner    bool   `json:"owner"`    // owns the Plex server: may see status and import packs
}

type claims struct {
	User
	Exp int64  `json:"exp"`
	SID string `json:"sid"`
}

// Sessions are stateless signed tokens (HMAC-SHA256). The key is made fresh at every start
// and never written anywhere, so a restart signs everyone out; Liquiflux signs in again by
// itself, the web page asks again.
type Sessions struct {
	key     []byte
	ttl     time.Duration
	now     func() time.Time
	mu      sync.Mutex
	revoked map[string]int64 // sid -> exp, for sign-outs
}

func NewSessions(ttl time.Duration) *Sessions {
	k := make([]byte, 32)
	if _, err := rand.Read(k); err != nil {
		panic(err)
	}
	return &Sessions{key: k, ttl: ttl, now: time.Now, revoked: map[string]int64{}}
}

// "xr1." is from the X-Ray era. Liquiflux checks for it, so it stays.
const tokenPrefix = "xr1."

var b64 = base64.RawURLEncoding

func (s *Sessions) Issue(u User) (string, time.Time) {
	exp := s.now().Add(s.ttl)
	sid := make([]byte, 16)
	if _, err := rand.Read(sid); err != nil {
		panic(err)
	}
	body, _ := json.Marshal(claims{User: u, Exp: exp.Unix(), SID: hex.EncodeToString(sid)})
	p := b64.EncodeToString(body)
	return tokenPrefix + p + "." + b64.EncodeToString(s.mac(p)), exp
}

func (s *Sessions) mac(payload string) []byte {
	m := hmac.New(sha256.New, s.key)
	m.Write([]byte(tokenPrefix + payload))
	return m.Sum(nil)
}

var errBadSession = errors.New("not signed in")

func (s *Sessions) Check(tok string) (claims, error) {
	var c claims
	if len(tok) > 2048 || !strings.HasPrefix(tok, tokenPrefix) {
		return c, errBadSession
	}
	p, sig, ok := strings.Cut(tok[len(tokenPrefix):], ".")
	if !ok {
		return c, errBadSession
	}
	got, err := b64.DecodeString(sig)
	if err != nil || !hmac.Equal(got, s.mac(p)) {
		return c, errBadSession
	}
	body, err := b64.DecodeString(p)
	if err != nil || json.Unmarshal(body, &c) != nil || c.ID == "" || c.SID == "" {
		return c, errBadSession
	}
	if s.now().Unix() >= c.Exp {
		return c, errBadSession
	}
	s.mu.Lock()
	_, gone := s.revoked[c.SID]
	s.mu.Unlock()
	if gone {
		return c, errBadSession
	}
	return c, nil
}

// Revoke ends one session before it would expire (sign out).
func (s *Sessions) Revoke(c claims) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.now().Unix()
	for sid, exp := range s.revoked {
		if exp <= now {
			delete(s.revoked, sid)
		}
	}
	if len(s.revoked) < 100000 {
		s.revoked[c.SID] = c.Exp
	}
}

// Signed short-lived values for the sign-in page's cookie (which Plex PIN is this browser's).
func (s *Sessions) SignValue(kind, v string, ttl time.Duration) string {
	p := b64.EncodeToString([]byte(kind + "|" + v + "|" + itoa(s.now().Add(ttl).Unix())))
	m := hmac.New(sha256.New, s.key)
	m.Write([]byte("v|" + p))
	return p + "." + b64.EncodeToString(m.Sum(nil))
}

func (s *Sessions) CheckValue(kind, signed string) (string, bool) {
	p, sig, ok := strings.Cut(signed, ".")
	if !ok || len(signed) > 512 {
		return "", false
	}
	m := hmac.New(sha256.New, s.key)
	m.Write([]byte("v|" + p))
	got, err := b64.DecodeString(sig)
	if err != nil || !hmac.Equal(got, m.Sum(nil)) {
		return "", false
	}
	raw, err := b64.DecodeString(p)
	if err != nil {
		return "", false
	}
	parts := strings.Split(string(raw), "|")
	if len(parts) != 3 || parts[0] != kind {
		return "", false
	}
	exp, err := atoi64(parts[2])
	if err != nil || s.now().Unix() >= exp {
		return "", false
	}
	return parts[1], true
}

// Pins remembers the sign-in PINs this server handed out, so each one signs in at most once: a
// copied PIN cookie is worthless once its PIN has been used or has expired.
type Pins struct {
	mu  sync.Mutex
	now func() time.Time
	m   map[int64]time.Time // PIN id -> expiry
}

func NewPins() *Pins { return &Pins{now: time.Now, m: map[int64]time.Time{}} }

// Add records a new PIN. It answers false when too many are open (a flood), and then no PIN
// is handed out.
func (p *Pins) Add(id int64, ttl time.Duration) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.now()
	if len(p.m) >= 20000 {
		for k, exp := range p.m {
			if !now.Before(exp) {
				delete(p.m, k)
			}
		}
		if len(p.m) >= 20000 {
			return false
		}
	}
	p.m[id] = now.Add(ttl)
	return true
}

// Open says whether the PIN was handed out here and is neither used nor expired.
func (p *Pins) Open(id int64) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	exp, ok := p.m[id]
	return ok && p.now().Before(exp)
}

// Take uses the PIN up. Only the first caller for an open PIN gets true.
func (p *Pins) Take(id int64) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	exp, ok := p.m[id]
	delete(p.m, id)
	return ok && p.now().Before(exp)
}
