package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"strconv"
)

func itoa(n int64) string            { return strconv.FormatInt(n, 10) }
func atoi64(s string) (int64, error) { return strconv.ParseInt(s, 10, 64) }

func hashHex(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

// A Plex token: letters, digits, '-' and '_' (they're 20 characters today).
func validPlexToken(t string) bool {
	if len(t) < 8 || len(t) > 128 {
		return false
	}
	for _, r := range t {
		if !(r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r == '-' || r == '_') {
			return false
		}
	}
	return true
}

func validRatingKey(k string) bool {
	if len(k) == 0 || len(k) > 12 {
		return false
	}
	for _, r := range k {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func randHex(n int) string {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return hex.EncodeToString(b)
}
