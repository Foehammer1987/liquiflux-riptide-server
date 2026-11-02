package main

import (
	"errors"
	"fmt"
	"net/netip"
	"os"
	"strconv"
	"strings"
	"time"
)

// Version is the X-Ray server's version (it ships with the Liquiflux app of the same number).
const Version = "0.9.43"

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
		LANAddr:     envOr(get, "XRAY_LAN_ADDR", ":8089"),
		PublicAddr:  envOr(get, "XRAY_PUBLIC_ADDR", ":8090"),
		Timelines:   envOr(get, "XRAY_TIMELINES", "/data/timelines"),
		ImportDir:   envOr(get, "XRAY_IMPORT", "/data/import"),
		StatusFile:  envOr(get, "XRAY_STATUS", "/data/status/status.json"),
		PlexURL:     strings.TrimRight(strings.TrimSpace(get("PLEX_URL")), "/"),
		ServerID:    strings.TrimSpace(get("PLEX_SERVER_ID")),
		OwnerOnly:   get("XRAY_OWNER_ONLY") == "1" || strings.EqualFold(get("XRAY_OWNER_ONLY"), "true"),
		PMSFallback: !(get("XRAY_PMS_FALLBACK") == "0" || strings.EqualFold(get("XRAY_PMS_FALLBACK"), "false")),
	}
	if strings.EqualFold(c.ImportDir, "off") {
		c.ImportDir = ""
	}
	if strings.EqualFold(c.PublicAddr, "off") {
		c.PublicAddr = ""
	}
	hours := 2
	if v := get("XRAY_SESSION_HOURS"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 || n > 168 {
			return c, errors.New("XRAY_SESSION_HOURS must be 1-168")
		}
		hours = n
	}
	c.SessionTTL = time.Duration(hours) * time.Hour
	var err error
	if c.LANNets, err = prefixes(envOr(get, "XRAY_LAN_CIDRS", defaultPrivate+",100.64.0.0/10")); err != nil {
		return c, fmt.Errorf("XRAY_LAN_CIDRS: %w", err)
	}
	if c.TrustedProxy, err = prefixes(envOr(get, "XRAY_TRUSTED_PROXIES", defaultPrivate)); err != nil {
		return c, fmt.Errorf("XRAY_TRUSTED_PROXIES: %w", err)
	}
	c.AllowedUsers = map[string]bool{}
	for _, u := range strings.Split(get("XRAY_ALLOWED_USERS"), ",") {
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

func envOr(get func(string) string, k, def string) string {
	if v := strings.TrimSpace(get(k)); v != "" {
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
