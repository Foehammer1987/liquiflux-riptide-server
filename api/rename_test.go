package main

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

// Installs set up before the rename to Riptide keep their XRAY_* settings and browser sign-ins.

func TestLegacyEnvNames(t *testing.T) {
	get := func(m map[string]string) func(string) string { return func(k string) string { return m[k] } }
	base := map[string]string{"PLEX_SERVER_ID": serverID}
	with := func(extra map[string]string) Config {
		t.Helper()
		m := map[string]string{}
		for k, v := range base {
			m[k] = v
		}
		for k, v := range extra {
			m[k] = v
		}
		c, err := loadConfig(get(m))
		if err != nil {
			t.Fatal(err)
		}
		return c
	}
	if c := with(nil); c.LANAddr != ":8089" || c.Timelines != "/data/timelines" || c.SessionTTL != 2*time.Hour {
		t.Errorf("defaults: %+v", c)
	}
	old := with(map[string]string{"XRAY_LAN_ADDR": ":9001", "XRAY_TIMELINES": "/old", "XRAY_SESSION_HOURS": "5", "XRAY_OWNER_ONLY": "1", "XRAY_ALLOWED_USERS": "Friend", "XRAY_PMS_FALLBACK": "0", "XRAY_TRUSTED_PROXIES": "172.18.0.5"})
	if old.LANAddr != ":9001" || old.Timelines != "/old" || old.SessionTTL != 5*time.Hour || !old.OwnerOnly || !old.AllowedUsers["friend"] || old.PMSFallback || len(old.TrustedProxy) != 1 {
		t.Errorf("XRAY_* names not read: %+v", old)
	}
	both := with(map[string]string{"XRAY_LAN_ADDR": ":9001", "RIPTIDE_LAN_ADDR": ":9002", "XRAY_SESSION_HOURS": "5", "RIPTIDE_SESSION_HOURS": "7", "XRAY_OWNER_ONLY": "1", "RIPTIDE_OWNER_ONLY": "0"})
	if both.LANAddr != ":9002" || both.SessionTTL != 7*time.Hour || both.OwnerOnly {
		t.Errorf("RIPTIDE_* should win: %+v", both)
	}
	if _, err := loadConfig(get(map[string]string{"PLEX_SERVER_ID": serverID, "XRAY_SESSION_HOURS": "999"})); err == nil || !strings.Contains(err.Error(), "RIPTIDE_SESSION_HOURS") {
		t.Errorf("bad old-name value: %v", err)
	}
}

func TestLegacyCookies(t *testing.T) {
	e := newEnv(t, nil)
	same := map[string]string{"Sec-Fetch-Site": "same-origin"}
	w := e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin", body: "{}", headers: same})
	var pin *http.Cookie
	for _, c := range w.Result().Cookies() {
		if c.Name == "riptide_pin" {
			pin = c
		}
	}
	if pin == nil {
		t.Fatalf("no riptide_pin cookie: %v", w.Result().Cookies())
	}
	// A PIN cookie under the old name still works.
	pin.Name = "xray_pin"
	e.f.pinApproved.Store(true)
	w = e.do(e.pub, req{method: "POST", path: "/api/v1/auth/pin/check", body: "{}", headers: same, cookies: []*http.Cookie{pin}})
	if !strings.Contains(w.Body.String(), `"done":true`) {
		t.Fatalf("check with xray_pin: %s", w.Body)
	}
	var sess *http.Cookie
	for _, c := range w.Result().Cookies() {
		if c.Name == "riptide_session" {
			sess = c
		}
		if c.Name == "xray_session" {
			t.Error("new sign-ins should not set xray_session")
		}
	}
	if sess == nil {
		t.Fatal("no riptide_session cookie")
	}
	// A session cookie under the old name still signs in.
	old := &http.Cookie{Name: "xray_session", Value: sess.Value}
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", cookies: []*http.Cookie{old}}); w.Code != 200 {
		t.Errorf("me with xray_session: %d", w.Code)
	}
	// Signing out clears both names.
	w = e.do(e.pub, req{method: "POST", path: "/api/v1/auth/logout", body: "{}", headers: same, cookies: []*http.Cookie{old}})
	cleared := map[string]bool{}
	for _, c := range w.Result().Cookies() {
		if c.MaxAge < 0 {
			cleared[c.Name] = true
		}
	}
	if !cleared["riptide_session"] || !cleared["xray_session"] {
		t.Errorf("logout cleared %v", cleared)
	}
	if w := e.do(e.pub, req{method: "GET", path: "/api/v1/me", cookies: []*http.Cookie{old}}); w.Code == 200 {
		t.Error("session still works after sign-out")
	}
}
