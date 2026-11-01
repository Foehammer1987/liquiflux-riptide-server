package main

import (
	"net"
	"net/http"
	"strings"
	"time"
)

// healthcheck is what Docker's HEALTHCHECK runs (the image has no shell or curl).
func healthcheck() int {
	addr := envOr(osGetenv, "XRAY_LAN_ADDR", ":8089")
	if strings.EqualFold(addr, "off") || addr == "" {
		addr = envOr(osGetenv, "XRAY_PUBLIC_ADDR", ":8090")
	}
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return 1
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	c := &http.Client{Timeout: 3 * time.Second}
	resp, err := c.Get("http://" + net.JoinHostPort(host, port) + "/healthz")
	if err != nil {
		return 1
	}
	resp.Body.Close()
	if resp.StatusCode != 200 {
		return 1
	}
	return 0
}
