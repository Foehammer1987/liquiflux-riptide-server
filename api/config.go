package main

import (
	"errors"
	"fmt"
	"log/slog"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Version is the Riptide server's version.
const Version = "0.10.4"

// Config comes only from the environment, so nothing secret is ever baked into the image.
type Config struct {
	LANAddr      string // full API, admin included; must never be routed through a tunnel
	PublicAddr   string // what Cloudflare Tunnel points at: sign-in and timelines only
	Timelines    string // folder of <ratingKey>.json files (mounted read-only)
	ImportDir    string // where uploaded packs are dropped for the scanner ("" = no uploads)
	StatusFile   string // the scanner's status.json (read-only)
	PlexURL      string // the Plex server on the LAN, for its id and the token check
	ServerID     string // Plex machineIdentifier; looked up from PlexURL when empty
	AllowedUsers map[string]bool
	OwnerOnly    bool
	SessionTTL   time.Duration
	LANNets      []netip.Prefix // who may use the LAN listener at all
	TrustedProxy []netip.Prefix // who may tell us the visitor's address (cloudflared)
	PMSFallback  bool           // accept tokens Plex itself vouches for (shared users' server tokens)
}

var defaultPrivate = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,fe80::/10"

func loadConfig(get func(string) string) (Config, error) {
	c := Config{
		LANAddr:    envOr(get, "LAN_ADDR", ":8089"),
		PublicAddr: envOr(get, "PUBLIC_ADDR", ":8090"),
		Timelines:  envOr(get, "TIMELINES", "/data/timelines"),
		ImportDir:  envOr(get, "IMPORT", "/data/import"),
		StatusFile: envOr(get, "STATUS", "/data/status/status.json"),
		PlexURL:    strings.TrimRight(strings.TrimSpace(get("PLEX_URL")), "/"),
		ServerID:   strings.TrimSpace(get("PLEX_SERVER_ID")),
		OwnerOnly:  setting(get, "OWNER_ONLY") == "1" || strings.EqualFold(setting(get, "OWNER_ONLY"), "true"),
	}
	// The PMS fallback believes whatever answers at PLEX_URL, so by default it's on only when the
	// server id is pinned (PLEX_SERVER_ID). RIPTIDE_PMS_FALLBACK=1 or 0 overrides that.
	c.PMSFallback = c.ServerID != ""
	if fb := setting(get, "PMS_FALLBACK"); fb != "" {
		c.PMSFallback = !(fb == "0" || strings.EqualFold(fb, "false"))
	}
	if strings.EqualFold(c.ImportDir, "off") {
		c.ImportDir = ""
	}
	if strings.EqualFold(c.PublicAddr, "off") {
		c.PublicAddr = ""
	}
	hours := 2
	if v := setting(get, "SESSION_HOURS"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > 168 {
			return c, errors.New("RIPTIDE_SESSION_HOURS must be 1-168")
		}
		hours = n
	}
	c.SessionTTL = time.Duration(hours) * time.Hour
	var err error
	if c.LANNets, err = prefixes(envOr(get, "LAN_CIDRS", defaultPrivate+",100.64.0.0/10")); err != nil {
		return c, fmt.Errorf("RIPTIDE_LAN_CIDRS: %w", err)
	}
	if c.TrustedProxy, err = prefixes(envOr(get, "TRUSTED_PROXIES", defaultPrivate)); err != nil {
		return c, fmt.Errorf("RIPTIDE_TRUSTED_PROXIES: %w", err)
	}
	c.AllowedUsers = map[string]bool{}
	for _, u := range strings.Split(setting(get, "ALLOWED_USERS"), ",") {
		if u = strings.ToLower(strings.TrimSpace(u)); u != "" {
			c.AllowedUsers[u] = true
		}
	}
	if c.PlexURL != "" && !strings.Contains(c.PlexURL, "://") {
		c.PlexURL = "http://" + c.PlexURL // "192.168.1.10:32400" is what people type
	}
	if c.PlexURL != "" && !strings.HasPrefix(c.PlexURL, "http://") && !strings.HasPrefix(c.PlexURL, "https://") {
		return c, errors.New("PLEX_URL must start with http:// or https://")
	}
	if c.ServerID == "" && c.PlexURL == "" {
		return c, errors.New("set PLEX_URL (your Plex server on the LAN) or PLEX_SERVER_ID")
	}
	if c.ServerID != "" && !validServerID(c.ServerID) {
		return c, errors.New("PLEX_SERVER_ID doesn't look like a Plex machineIdentifier")
	}
	if c.LANAddr == "" && c.PublicAddr == "" {
		return c, errors.New("both listeners are off")
	}
	return c, nil
}

// setting reads RIPTIDE_<name>, or the X-Ray era's XRAY_<name> when that one is unset, so an
// install set up before the rename keeps working. The new name wins when both are set. Using an
// old name logs a one-line notice (once per name).
func setting(get func(string) string, name string) string {
	if v := strings.TrimSpace(get("RIPTIDE_" + name)); v != "" {
		return v
	}
	if v := strings.TrimSpace(get("XRAY_" + name)); v != "" {
		if _, seen := legacyNoticed.LoadOrStore(name, true); !seen {
			slog.Warn("deprecated setting name, rename it", "old", "XRAY_"+name, "new", "RIPTIDE_"+name)
		}
		return v
	}
	return ""
}

var legacyNoticed sync.Map

// envOr is setting with a default for when neither name is set.
func envOr(get func(string) string, name, def string) string {
	if v := setting(get, name); v != "" {
		return v
	}
	return def
}

func prefixes(s string) ([]netip.Prefix, error) {
	var out []netip.Prefix
	for _, p := range strings.Split(s, ",") {
		if p = strings.TrimSpace(p); p == "" {
			continue
		}
		if !strings.Contains(p, "/") {
			a, err := netip.ParseAddr(p)
			if err != nil {
				return nil, err
			}
			out = append(out, netip.PrefixFrom(a, a.BitLen()))
			continue
		}
		pr, err := netip.ParsePrefix(p)
		if err != nil {
			return nil, err
		}
		out = append(out, pr.Masked())
	}
	return out, nil
}

func inAny(a netip.Addr, nets []netip.Prefix) bool {
	a = a.Unmap()
	for _, n := range nets {
		if n.Contains(a) {
			return true
		}
	}
	return false
}

func validServerID(s string) bool {
	if len(s) < 16 || len(s) > 64 {
		return false
	}
	for _, r := range s {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r == '-') {
			return false
		}
	}
	return true
}

var osGetenv = os.Getenv
