package main

import (
	"sync"
	"time"
)

// Bucket is a token bucket: rate per second, up to burst at once.
type Bucket struct {
	mu     sync.Mutex
	rate   float64
	burst  float64
	tokens float64
	last   time.Time
	now    func() time.Time
}

func NewBucket(rate, burst float64) *Bucket {
	return &Bucket{rate: rate, burst: burst, tokens: burst, last: time.Now(), now: time.Now}
}

func (b *Bucket) Allow() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.take(b.now())
}

func (b *Bucket) take(now time.Time) bool {
	b.tokens += now.Sub(b.last).Seconds() * b.rate
	if b.tokens > b.burst {
		b.tokens = b.burst
	}
	b.last = now
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// Limiter keeps a bucket per key (a visitor's address). Its memory is capped: past max keys
// it forgets idle ones, and if that isn't enough everyone shares one strict bucket until it
// drains, so a flood of addresses can't grow it without bound.
type Limiter struct {
	mu       sync.Mutex
	rate     float64
	burst    float64
	max      int
	buckets  map[string]*Bucket
	overflow *Bucket
	now      func() time.Time
}

func NewLimiter(rate, burst float64, max int) *Limiter {
	return &Limiter{rate: rate, burst: burst, max: max, buckets: map[string]*Bucket{}, overflow: NewBucket(rate*4, burst*4), now: time.Now}
}

func (l *Limiter) Allow(key string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	b, ok := l.buckets[key]
	if !ok {
		if len(l.buckets) >= l.max {
			full := time.Duration(l.burst/l.rate*float64(time.Second)) + time.Second
			for k, old := range l.buckets {
				if now.Sub(old.last) > full {
					delete(l.buckets, k)
				}
			}
			if len(l.buckets) >= l.max {
				l.overflow.now = l.now
				return l.overflow.take(now)
			}
		}
		b = &Bucket{rate: l.rate, burst: l.burst, tokens: l.burst, last: now}
		l.buckets[key] = b
	}
	return b.take(now)
}

// Strikes counts failed sign-ins per visitor; too many in a window locks them out for a while.
type Strikes struct {
	mu     sync.Mutex
	max    int
	window time.Duration
	m      map[string][]time.Time
	now    func() time.Time
}

func NewStrikes(max int, window time.Duration) *Strikes {
	return &Strikes{max: max, window: window, m: map[string][]time.Time{}, now: time.Now}
}

func (s *Strikes) prune(key string, now time.Time) []time.Time {
	ts := s.m[key]
	i := 0
	for i < len(ts) && now.Sub(ts[i]) > s.window {
		i++
	}
	ts = ts[i:]
	if len(ts) == 0 {
		delete(s.m, key)
	} else {
		s.m[key] = ts
	}
	return ts
}

func (s *Strikes) Locked(key string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.prune(key, s.now())) >= s.max
}

func (s *Strikes) Add(key string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := s.now()
	ts := s.prune(key, now)
	if len(s.m) > 50000 { // a flood of addresses: start over rather than grow
		s.m = map[string][]time.Time{}
	}
	if len(ts) < s.max*2 {
		s.m[key] = append(ts, now)
	}
}
