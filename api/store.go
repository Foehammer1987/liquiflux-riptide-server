package main

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

var errNotFound = errors.New("not found")

const maxTimeline = 8 << 20

// Timelines reads the scanner's files. Only what Liquiflux needs leaves the server: no title,
// guid, probe numbers or scan stats, so a ratingKey reveals no more than who's in it.
type Timelines struct {
	dir string

	mu      sync.Mutex
	counted time.Time
	count   int
}

type tlPerson struct {
	Tag   string `json:"tag"`
	ID    *int64 `json:"id,omitempty"`
	Role  string `json:"role,omitempty"`
	Alike []int  `json:"alike,omitempty"`
}

type tlChapter struct {
	Start      float64  `json:"start"`
	End        float64  `json:"end"`
	Confidence *float64 `json:"confidence"`
}

type tlFile struct {
	V         int             `json:"v"`
	RatingKey json.RawMessage `json:"ratingKey"`
	Scanner   string          `json:"scanner,omitempty"`
	Scanned   string          `json:"scanned,omitempty"`
	Animated  bool            `json:"animated"`
	Skipped   string          `json:"skipped,omitempty"`
	CastIDs   []int64         `json:"castIds,omitempty"`
	Quality   *float64        `json:"quality,omitempty"`
	People    []tlPerson      `json:"people"`
	Spans     [][]float64     `json:"spans"`
	Chapters  []tlChapter     `json:"chapters,omitempty"`
}

func readSmall(path string, max int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(b)) > max {
		return nil, fmt.Errorf("%s is over %d bytes", filepath.Base(path), max)
	}
	return b, nil
}

func (t *Timelines) Get(key string) ([]byte, error) {
	if !validRatingKey(key) {
		return nil, errNotFound
	}
	root, err := os.OpenRoot(t.dir) // no way out of the folder, symlinks included
	if err != nil {
		return nil, err
	}
	defer root.Close()
	f, err := root.Open(key + ".json")
	if errors.Is(err, fs.ErrNotExist) {
		return nil, errNotFound
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	if st, err := f.Stat(); err != nil || !st.Mode().IsRegular() {
		return nil, errNotFound
	}
	raw, err := io.ReadAll(io.LimitReader(f, maxTimeline+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > maxTimeline {
		return nil, errors.New("timeline too big")
	}
	return sanitizeTimeline(key, raw)
}

func sanitizeTimeline(key string, raw []byte) ([]byte, error) {
	var in tlFile
	if err := json.Unmarshal(raw, &in); err != nil {
		return nil, fmt.Errorf("bad timeline: %w", err)
	}
	var rk string
	if json.Unmarshal(in.RatingKey, &rk) != nil {
		var n json.Number
		if json.Unmarshal(in.RatingKey, &n) == nil {
			rk = n.String()
		}
	}
	if rk != key {
		return nil, errors.New("timeline's ratingKey doesn't match its name")
	}
	out := in
	out.RatingKey, _ = json.Marshal(key)
	out.People = make([]tlPerson, 0, len(in.People))
	for _, p := range in.People {
		p.Tag, p.Role = clip(p.Tag, 200), clip(p.Role, 400)
		var al []int
		for _, a := range p.Alike {
			if a >= 0 && a < len(in.People) {
				al = append(al, a)
			}
		}
		p.Alike = al
		out.People = append(out.People, p)
	}
	out.Spans = make([][]float64, 0, len(in.Spans))
	for _, s := range in.Spans {
		if len(s) < 4 || s[2] < 0 || int(s[2]) >= len(in.People) || s[1] < s[0] {
			continue
		}
		out.Spans = append(out.Spans, s[:4])
	}
	out.Scanner, out.Scanned, out.Skipped = clip(in.Scanner, 64), clip(in.Scanned, 32), clip(in.Skipped, 32)
	if out.People == nil {
		out.People = []tlPerson{}
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	if err := enc.Encode(out); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func clip(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return strings.ToValidUTF8(s[:n], "")
}

// Count of timeline files, refreshed at most once a minute.
func (t *Timelines) Count() int {
	t.mu.Lock()
	defer t.mu.Unlock()
	if time.Since(t.counted) < time.Minute {
		return t.count
	}
	n := 0
	if es, err := os.ReadDir(t.dir); err == nil {
		for _, e := range es {
			if strings.HasSuffix(e.Name(), ".json") {
				n++
			}
		}
	}
	t.count, t.counted = n, time.Now()
	return n
}

// ---- pack uploads ----
// The API only drops packs into the import folder. The scanner container checks and imports
// them (it alone can write timelines), and writes done/<name>.result.json or failed/...

const maxPack = 1 << 30

var (
	errBusy   = errors.New("three packs are already waiting to be imported; try again when they're done")
	errNotZip = errors.New("that isn't a ZIP file (.xrpack)")
)

type Imports struct {
	dir string
	mu  sync.Mutex
}

func validImportID(id string) bool {
	if len(id) != 32 {
		return false
	}
	_, err := hex.DecodeString(id)
	return err == nil && strings.ToLower(id) == id
}

func (im *Imports) Save(body io.Reader, size int64) (string, error) {
	im.mu.Lock()
	defer im.mu.Unlock()
	root, err := os.OpenRoot(im.dir)
	if err != nil {
		return "", err
	}
	defer root.Close()
	waiting := 0
	if es, err := os.ReadDir(im.dir); err == nil {
		for _, e := range es {
			if strings.HasSuffix(e.Name(), ".xrpack") || strings.HasSuffix(e.Name(), ".part") {
				waiting++
			}
		}
	}
	if waiting >= 3 {
		return "", errBusy
	}
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	id := hex.EncodeToString(b)
	part := ".upload-" + id + ".part"
	f, err := root.OpenFile(part, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o640)
	if err != nil {
		return "", err
	}
	ok := false
	defer func() {
		if !ok {
			f.Close()
			_ = root.Remove(part)
		}
	}()
	head := make([]byte, 4)
	if _, err := io.ReadFull(body, head); err != nil {
		return "", errNotZip
	}
	if !bytes.Equal(head, []byte("PK\x03\x04")) {
		return "", errNotZip
	}
	if _, err := f.Write(head); err != nil {
		return "", err
	}
	n, err := io.Copy(f, body)
	if err != nil {
		return "", err
	}
	if n+4 != size {
		return "", io.ErrUnexpectedEOF
	}
	if err := f.Sync(); err != nil {
		return "", err
	}
	if err := f.Close(); err != nil {
		return "", err
	}
	if err := root.Rename(part, "upload-"+id+".xrpack"); err != nil {
		return "", err
	}
	ok = true
	return id, nil
}

type ImportState struct {
	State  string          `json:"state"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  string          `json:"error,omitempty"`
}

func (im *Imports) State(id string) (ImportState, error) {
	name := "upload-" + id
	for _, d := range []string{"done", "failed"} {
		if b, err := readSmall(filepath.Join(im.dir, d, name+".result.json"), 256<<10); err == nil && json.Valid(b) {
			st := ImportState{State: d, Result: b}
			if d == "failed" {
				var e struct {
					Error string `json:"error"`
				}
				_ = json.Unmarshal(b, &e)
				st.Error = clip(e.Error, 500)
			}
			return st, nil
		}
	}
	if _, err := os.Stat(filepath.Join(im.dir, "work", name+".xrpack")); err == nil {
		return ImportState{State: "validating"}, nil
	}
	if _, err := os.Stat(filepath.Join(im.dir, name+".xrpack")); err == nil {
		return ImportState{State: "queued"}, nil
	}
	return ImportState{}, errNotFound
}
