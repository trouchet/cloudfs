package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"testing"
	"time"
)

// list calls handleList and follows next_cursor until the listing is complete.
func list(t *testing.T, path string, recursive bool) (paths []string, sawRecursive bool) {
	t.Helper()
	cursor := ""
	for {
		q := url.Values{"path": {path}}
		if recursive {
			q.Set("recursive", "true")
		}
		if cursor != "" {
			q.Set("cursor", cursor)
		}
		rec := httptest.NewRecorder()
		handleList(rec, httptest.NewRequest(http.MethodGet, "/v1/list?"+q.Encode(), nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("list %q: status %d: %s", path, rec.Code, rec.Body.String())
		}
		var resp ListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatalf("list %q: %v", path, err)
		}
		sawRecursive = resp.Recursive
		for _, it := range resp.Items {
			paths = append(paths, it.Path)
		}
		if resp.NextCursor == "" {
			return paths, sawRecursive
		}
		cursor = resp.NextCursor
	}
}

func writeFile(t *testing.T, root, rel string) {
	t.Helper()
	abs := filepath.Join(root, rel)
	if err := os.MkdirAll(filepath.Dir(abs), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(abs, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestListRecursive(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	writeFile(t, root, "data/x.csv")
	writeFile(t, root, "data/sub/y.csv")
	writeFile(t, root, "data/sub/deep/z.csv")
	if err := os.MkdirAll(filepath.Join(root, "data/empty"), 0o755); err != nil {
		t.Fatal(err)
	}

	flat, flatFlag := list(t, "/data", false)
	sort.Strings(flat)
	wantFlat := []string{"/data/empty", "/data/sub", "/data/x.csv"}
	if fmt.Sprint(flat) != fmt.Sprint(wantFlat) {
		t.Errorf("flat listing = %v, want %v", flat, wantFlat)
	}
	if flatFlag {
		t.Errorf("flat listing reported recursive=true")
	}

	all, recFlag := list(t, "/data", true)
	sort.Strings(all)
	wantAll := []string{
		"/data/empty", "/data/sub", "/data/sub/deep", "/data/sub/deep/z.csv",
		"/data/sub/y.csv", "/data/x.csv",
	}
	if fmt.Sprint(all) != fmt.Sprint(wantAll) {
		t.Errorf("recursive listing = %v, want %v", all, wantAll)
	}
	if !recFlag {
		t.Errorf("recursive listing did not report recursive=true")
	}
}

// A recursive listing larger than one page must come back complete and
// without duplicates when the client follows next_cursor.
func TestListRecursivePagination(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	const n = 2300
	for i := 0; i < n; i++ {
		writeFile(t, root, fmt.Sprintf("d%02d/f%04d.csv", i%7, i))
	}

	all, _ := list(t, "/", true)
	seen := map[string]bool{}
	files := 0
	for _, p := range all {
		if seen[p] {
			t.Fatalf("duplicate entry %q", p)
		}
		seen[p] = true
		if filepath.Ext(p) == ".csv" {
			files++
		}
	}
	if files != n {
		t.Errorf("got %d files, want %d", files, n)
	}
}

func TestListMissingFolder(t *testing.T) {
	*flagRoot = t.TempDir()
	for _, recursive := range []string{"", "&recursive=true"} {
		rec := httptest.NewRecorder()
		handleList(rec, httptest.NewRequest(http.MethodGet, "/v1/list?path=/nope"+recursive, nil))
		if rec.Code != http.StatusNotFound {
			t.Errorf("missing folder (%q): status %d, want 404", recursive, rec.Code)
		}
	}
}

// An aborted upload removes the partial file and forgets the session.
func TestUploadAbort(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root

	rec := httptest.NewRecorder()
	handleUploadStart(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/start",
		strings.NewReader(`{"path":"/out/partial.bin","size":-1}`)))
	if rec.Code != http.StatusOK {
		t.Fatalf("start: status %d: %s", rec.Code, rec.Body.String())
	}
	var started struct {
		SessionID string `json:"session_id"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &started); err != nil || started.SessionID == "" {
		t.Fatalf("start: bad response %q", rec.Body.String())
	}
	q := "?session=" + started.SessionID

	rec = httptest.NewRecorder()
	handleUploadChunk(rec, httptest.NewRequest(http.MethodPut, "/v1/upload/chunk"+q+"&offset=0",
		strings.NewReader("hello")))
	if rec.Code != http.StatusAccepted {
		t.Fatalf("chunk: status %d", rec.Code)
	}
	partial := filepath.Join(root, "out/partial.bin")
	if _, err := os.Stat(partial); err != nil {
		t.Fatalf("partial file missing before abort: %v", err)
	}

	rec = httptest.NewRecorder()
	handleUploadAbort(rec, httptest.NewRequest(http.MethodDelete, "/v1/upload/abort"+q, nil))
	if rec.Code != http.StatusNoContent {
		t.Fatalf("abort: status %d", rec.Code)
	}
	if _, err := os.Stat(partial); !os.IsNotExist(err) {
		t.Errorf("partial file still present after abort (err=%v)", err)
	}

	rec = httptest.NewRecorder()
	handleUploadAbort(rec, httptest.NewRequest(http.MethodDelete, "/v1/upload/abort"+q, nil))
	if rec.Code != http.StatusNotFound {
		t.Errorf("second abort: status %d, want 404", rec.Code)
	}
}

func TestMove(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	writeFile(t, root, "data/src.csv")
	writeFile(t, root, "data/existing.csv")

	move := func(from, to string) int {
		rec := httptest.NewRecorder()
		body := fmt.Sprintf(`{"from":%q,"to":%q}`, from, to)
		handleMove(rec, httptest.NewRequest(http.MethodPost, "/v1/move", strings.NewReader(body)))
		return rec.Code
	}

	// Moving over an existing file replaces it.
	if code := move("/data/src.csv", "/data/existing.csv"); code != http.StatusOK {
		t.Fatalf("move over existing file: status %d", code)
	}
	if _, err := os.Stat(filepath.Join(root, "data/src.csv")); !os.IsNotExist(err) {
		t.Errorf("source still exists after move")
	}
	if _, err := os.Stat(filepath.Join(root, "data/existing.csv")); err != nil {
		t.Errorf("destination missing after move: %v", err)
	}

	if code := move("/data/nope.csv", "/data/x.csv"); code != http.StatusNotFound {
		t.Errorf("missing source: status %d, want 404", code)
	}
	if code := move("/data/existing.csv", "/no/such/dir/x.csv"); code != http.StatusNotFound {
		t.Errorf("missing destination folder: status %d, want 404", code)
	}
	if code := move("/data/existing.csv", "/"); code != http.StatusBadRequest {
		t.Errorf("move onto root: status %d, want 400", code)
	}
	// Paths are confined to the root.
	if code := move("/data/existing.csv", "/../escaped.csv"); code != http.StatusOK {
		t.Errorf("confined move: status %d", code)
	}
	if _, err := os.Stat(filepath.Join(root, "escaped.csv")); err != nil {
		t.Errorf("'/../escaped.csv' should resolve inside the root: %v", err)
	}
}

// A missing, empty or root path must never reach os.RemoveAll: it would wipe
// everything the agent exports (#96).
func TestDeleteRejectsRoot(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	writeFile(t, root, "canary.txt")

	for _, q := range []string{"", "?path=", "?path=/", "?path=//", "?path=/./", "?path=/data/.."} {
		rec := httptest.NewRecorder()
		handleDelete(rec, httptest.NewRequest(http.MethodDelete, "/v1/delete"+q, nil))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("delete %q: status %d, want 400", q, rec.Code)
		}
		if _, err := os.Stat(filepath.Join(root, "canary.txt")); err != nil {
			t.Fatalf("delete %q removed the root's contents: %v", q, err)
		}
	}

	// Deleting something inside the root still works.
	writeFile(t, root, "data/x.csv")
	rec := httptest.NewRecorder()
	handleDelete(rec, httptest.NewRequest(http.MethodDelete, "/v1/delete?path=/data", nil))
	if rec.Code != http.StatusNoContent {
		t.Fatalf("delete /data: status %d", rec.Code)
	}
	if _, err := os.Stat(filepath.Join(root, "data")); !os.IsNotExist(err) {
		t.Errorf("/data still present after delete")
	}
}

// Malformed or path-less bodies are rejected instead of being treated as
// requests for the root (#96).
func TestMalformedBodiesRejected(t *testing.T) {
	*flagRoot = t.TempDir()
	cases := []struct {
		name    string
		handler http.HandlerFunc
		url     string
		body    string
	}{
		{"mkdir invalid json", handleMkdir, "/v1/mkdir", `{nao-json`},
		{"mkdir missing path", handleMkdir, "/v1/mkdir", `{}`},
		{"mkdir root", handleMkdir, "/v1/mkdir", `{"path":"/"}`},
		{"upload invalid json", handleUploadStart, "/v1/upload/start", `{nao-json`},
		{"upload missing path", handleUploadStart, "/v1/upload/start", `{"size":1}`},
		{"upload root", handleUploadStart, "/v1/upload/start", `{"path":"/","size":1}`},
		{"move invalid json", handleMove, "/v1/move", `{nao-json`},
	}
	for _, c := range cases {
		rec := httptest.NewRecorder()
		c.handler(rec, httptest.NewRequest(http.MethodPost, c.url, strings.NewReader(c.body)))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", c.name, rec.Code)
		}
	}
}

// symlinkTree builds a root with links that stay inside it and links that
// lead out of it, next to an "outside" directory holding a secret (#97).
func symlinkTree(t *testing.T) (root, outside string) {
	t.Helper()
	base := t.TempDir()
	root = filepath.Join(base, "root")
	outside = filepath.Join(base, "outside")
	writeFile(t, outside, "secret.txt")
	if err := os.WriteFile(filepath.Join(outside, "secret.txt"), []byte("top secret"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(root, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "real.txt"), []byte("hello world"), 0o644); err != nil {
		t.Fatal(err)
	}
	writeFile(t, root, "sub/inner.csv")
	links := map[string]string{
		"link_in":     filepath.Join(root, "real.txt"),
		"link_rel":    "real.txt",
		"link_out":    filepath.Join(outside, "secret.txt"),
		"dirlink_in":  filepath.Join(root, "sub"),
		"dirlink_out": outside,
		"dangling":    filepath.Join(outside, "missing.txt"),
		"sub/up":      "../../outside/secret.txt",
	}
	for name, target := range links {
		if err := os.Symlink(target, filepath.Join(root, name)); err != nil {
			t.Fatal(err)
		}
	}
	*flagRoot = root
	return root, outside
}

func get(handler http.HandlerFunc, url string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	handler(rec, httptest.NewRequest(http.MethodGet, url, nil))
	return rec
}

// Reads and stats follow a link only to a target inside the root, and then
// both describe the target, so the advertised size is the readable size.
func TestSymlinkReadAndStat(t *testing.T) {
	symlinkTree(t)

	for _, p := range []string{"/link_out", "/dirlink_out/secret.txt", "/sub/up"} {
		if rec := get(handleRead, "/v1/read?path="+p); rec.Code != http.StatusForbidden {
			t.Errorf("read %s: status %d, want 403", p, rec.Code)
		} else if strings.Contains(rec.Body.String(), "top secret") {
			t.Errorf("read %s leaked the target's content", p)
		}
		if rec := get(handleStat, "/v1/stat?path="+p); rec.Code != http.StatusForbidden {
			t.Errorf("stat %s: status %d, want 403", p, rec.Code)
		}
	}
	if rec := get(handleRead, "/v1/read?path=/dangling"); rec.Code != http.StatusNotFound {
		t.Errorf("read of a dangling link: status %d, want 404", rec.Code)
	}

	for _, p := range []string{"/link_in", "/link_rel", "/dirlink_in/inner.csv"} {
		rec := get(handleRead, "/v1/read?path="+p)
		if rec.Code != http.StatusOK {
			t.Fatalf("read %s: status %d: %s", p, rec.Code, rec.Body.String())
		}
		body := rec.Body.String()
		rec = get(handleStat, "/v1/stat?path="+p)
		var it Item
		if err := json.Unmarshal(rec.Body.Bytes(), &it); err != nil {
			t.Fatalf("stat %s: %v (%s)", p, err, rec.Body.String())
		}
		if it.Size != int64(len(body)) || it.IsDir {
			t.Errorf("stat %s: size %d, is_dir %v; read returned %d bytes", p, it.Size, it.IsDir, len(body))
		}
		if it.Path != p || it.Name != filepath.Base(p) {
			t.Errorf("stat %s: path %q name %q, want the link's own name", p, it.Path, it.Name)
		}
	}
	rec := get(handleStat, "/v1/stat?path=/dirlink_in")
	var it Item
	json.Unmarshal(rec.Body.Bytes(), &it)
	if rec.Code != http.StatusOK || !it.IsDir {
		t.Errorf("stat of a link to a folder inside the root: status %d, is_dir %v", rec.Code, it.IsDir)
	}
}

// Listings describe links by their targets and leave out links that lead
// outside the root or nowhere.
func TestSymlinkListing(t *testing.T) {
	symlinkTree(t)
	for _, recursive := range []bool{false, true} {
		q := "/v1/list?path=/"
		if recursive {
			q += "&recursive=true"
		}
		rec := get(handleList, q)
		var resp ListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatalf("list (recursive=%v): %v", recursive, err)
		}
		got := map[string]Item{}
		for _, it := range resp.Items {
			got[it.Path] = it
		}
		for _, hidden := range []string{"/link_out", "/dirlink_out", "/dangling", "/sub/up"} {
			if _, ok := got[hidden]; ok {
				t.Errorf("list (recursive=%v) shows %s, which leads outside the root", recursive, hidden)
			}
		}
		if it, ok := got["/link_in"]; !ok || it.Size != int64(len("hello world")) {
			t.Errorf("list (recursive=%v): /link_in = %+v, want the target's size", recursive, it)
		}
		if it, ok := got["/dirlink_in"]; !ok || !it.IsDir {
			t.Errorf("list (recursive=%v): /dirlink_in = %+v, want a folder", recursive, it)
		}
	}

	// Listing a folder reached through a link inside the root works and
	// reports paths under the requested name; one outside is refused.
	paths, _ := list(t, "/dirlink_in", true)
	if fmt.Sprint(paths) != "[/dirlink_in/inner.csv]" {
		t.Errorf("list /dirlink_in = %v", paths)
	}
	if rec := get(handleList, "/v1/list?path=/dirlink_out"); rec.Code != http.StatusForbidden {
		t.Errorf("list /dirlink_out: status %d, want 403", rec.Code)
	}
}

// Writes never land outside the root through a link.
func TestSymlinkWrites(t *testing.T) {
	root, outside := symlinkTree(t)
	secret := filepath.Join(outside, "secret.txt")

	post := func(handler http.HandlerFunc, url, body string) int {
		rec := httptest.NewRecorder()
		handler(rec, httptest.NewRequest(http.MethodPost, url, strings.NewReader(body)))
		return rec.Code
	}
	del := func(p string) int {
		rec := httptest.NewRecorder()
		handleDelete(rec, httptest.NewRequest(http.MethodDelete, "/v1/delete?path="+p, nil))
		return rec.Code
	}

	for _, p := range []string{"/link_out", "/dirlink_out/new.txt", "/dangling", "/dirlink_out/a/b/c.txt"} {
		if code := post(handleUploadStart, "/v1/upload/start", fmt.Sprintf(`{"path":%q,"size":"-1"}`, p)); code != http.StatusForbidden {
			t.Errorf("upload %s: status %d, want 403", p, code)
		}
	}
	if code := post(handleMkdir, "/v1/mkdir", `{"path":"/dirlink_out/newdir"}`); code != http.StatusForbidden {
		t.Errorf("mkdir through a link to outside: status %d, want 403", code)
	}
	if code := del("/dirlink_out/secret.txt"); code != http.StatusForbidden {
		t.Errorf("delete through a link to outside: status %d, want 403", code)
	}
	for _, body := range []string{
		`{"from":"/dirlink_out/secret.txt","to":"/stolen.txt"}`,
		`{"from":"/real.txt","to":"/dirlink_out/planted.txt"}`,
	} {
		if code := post(handleMove, "/v1/move", body); code != http.StatusForbidden {
			t.Errorf("move %s: status %d, want 403", body, code)
		}
	}

	if b, err := os.ReadFile(secret); err != nil || string(b) != "top secret" {
		t.Fatalf("the file outside the root changed: %q, %v", b, err)
	}
	entries, _ := os.ReadDir(outside)
	if len(entries) != 1 {
		t.Errorf("files were created outside the root: %v", entries)
	}

	// Deleting a link removes the link, not its target.
	if code := del("/link_out"); code != http.StatusNoContent {
		t.Errorf("delete /link_out: status %d, want 204", code)
	}
	if _, err := os.Lstat(filepath.Join(root, "link_out")); !os.IsNotExist(err) {
		t.Errorf("/link_out still present")
	}
	if _, err := os.Stat(secret); err != nil {
		t.Errorf("deleting the link removed its target: %v", err)
	}

	// Uploading over a link that stays inside the root writes its target.
	rec := httptest.NewRecorder()
	handleUploadStart(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/start",
		strings.NewReader(`{"path":"/link_in","size":"-1"}`)))
	var started struct {
		SessionID string `json:"session_id"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &started); err != nil || started.SessionID == "" {
		t.Fatalf("upload over /link_in: %d %s", rec.Code, rec.Body.String())
	}
	rec = httptest.NewRecorder()
	handleUploadFinish(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/finish?session="+started.SessionID,
		strings.NewReader("new")))
	var done Item
	json.Unmarshal(rec.Body.Bytes(), &done)
	if rec.Code != http.StatusCreated || done.Path != "/link_in" {
		t.Fatalf("finish: status %d, item %+v", rec.Code, done)
	}
	if b, _ := os.ReadFile(filepath.Join(root, "real.txt")); string(b) != "new" {
		t.Errorf("target of /link_in = %q, want %q", b, "new")
	}
	if fi, err := os.Lstat(filepath.Join(root, "link_in")); err != nil || fi.Mode()&os.ModeSymlink == 0 {
		t.Errorf("/link_in is no longer a link")
	}
}

// A root that is itself reached through a link is not mistaken for outside.
func TestRootBehindSymlink(t *testing.T) {
	base := t.TempDir()
	realDir := filepath.Join(base, "real")
	writeFile(t, realDir, "a.txt")
	link := filepath.Join(base, "data")
	if err := os.Symlink(realDir, link); err != nil {
		t.Fatal(err)
	}
	*flagRoot = link
	if rec := get(handleRead, "/v1/read?path=/a.txt"); rec.Code != http.StatusOK {
		t.Errorf("read under a linked root: status %d: %s", rec.Code, rec.Body.String())
	}
	if paths, _ := list(t, "/", true); fmt.Sprint(paths) != "[/a.txt]" {
		t.Errorf("list under a linked root = %v", paths)
	}
}

// The extension sends every JSON value as a string ({"size":"-1"}); other
// clients may send a number.  Both must start an upload, and the size limit
// applies to either form.
func TestUploadStartSizeEncodings(t *testing.T) {
	*flagRoot = t.TempDir()
	for _, body := range []string{
		`{"path":"/a.bin","size":"-1"}`,
		`{"path":"/b.bin","size":-1}`,
		`{"path":"/c.bin","size":"1024"}`,
		`{"path":"/d.bin"}`,
	} {
		rec := httptest.NewRecorder()
		handleUploadStart(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/start", strings.NewReader(body)))
		if rec.Code != http.StatusOK {
			t.Errorf("start %s: status %d: %s", body, rec.Code, rec.Body.String())
		}
	}
	tooBig := fmt.Sprintf("%d", (*flagMaxSize+1)*1024*1024)
	for _, body := range []string{
		`{"path":"/big1.bin","size":"` + tooBig + `"}`,
		`{"path":"/big2.bin","size":` + tooBig + `}`,
	} {
		rec := httptest.NewRecorder()
		handleUploadStart(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/start", strings.NewReader(body)))
		if rec.Code != http.StatusRequestEntityTooLarge {
			t.Errorf("start %s: status %d, want 413", body, rec.Code)
		}
	}
	rec := httptest.NewRecorder()
	handleUploadStart(rec, httptest.NewRequest(http.MethodPost, "/v1/upload/start",
		strings.NewReader(`{"path":"/e.bin","size":"abc"}`)))
	if rec.Code != http.StatusBadRequest {
		t.Errorf("non-numeric size: status %d, want 400", rec.Code)
	}
}

// Paths are confined to the root whatever their spelling (#109).
func TestTraversalIsConfined(t *testing.T) {
	base := t.TempDir()
	root := filepath.Join(base, "root")
	writeFile(t, root, "data/a.csv")
	if err := os.WriteFile(filepath.Join(base, "secret.txt"), []byte("do not serve"), 0o644); err != nil {
		t.Fatal(err)
	}
	*flagRoot = root
	for _, p := range []string{"../secret.txt", "/../secret.txt", "data/../../secret.txt", "//secret.txt", "/./../secret.txt"} {
		for name, handler := range map[string]http.HandlerFunc{"read": handleRead, "stat": handleStat} {
			rec := httptest.NewRecorder()
			handler(rec, httptest.NewRequest(http.MethodGet, "/v1/"+name+"?"+url.Values{"path": {p}}.Encode(), nil))
			if rec.Code != http.StatusNotFound {
				t.Errorf("%s %q: status %d, want 404", name, p, rec.Code)
			}
			if strings.Contains(rec.Body.String(), "do not serve") {
				t.Errorf("%s %q served a file outside the root", name, p)
			}
		}
	}
}

func TestListRejectsInvalidCursor(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	writeFile(t, root, "data/a.csv")
	for _, c := range []string{"-1", "abc", "1.5"} {
		rec := httptest.NewRecorder()
		handleList(rec, httptest.NewRequest(http.MethodGet, "/v1/list?path=/data&cursor="+url.QueryEscape(c), nil))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("cursor %q: status %d, want 400", c, rec.Code)
		}
	}
	// A cursor past the end is an empty last page, not an error.
	rec := httptest.NewRecorder()
	handleList(rec, httptest.NewRequest(http.MethodGet, "/v1/list?path=/data&cursor=99", nil))
	if rec.Code != http.StatusOK {
		t.Errorf("cursor past the end: status %d, want 200", rec.Code)
	}
}

// A folder the agent cannot read makes the listing fail with a 403 that names
// it, instead of being skipped: a recursive glob must never return a partial
// result as if it were complete (#106).
func TestListUnreadableFolder(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads folders regardless of their permissions")
	}
	root := t.TempDir()
	*flagRoot = root
	writeFile(t, root, "partial/ok/a.csv")
	writeFile(t, root, "partial/secret/b.csv")
	secret := filepath.Join(root, "partial/secret")
	if err := os.Chmod(secret, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.Chmod(secret, 0o755) })

	for _, c := range []struct {
		query string
		code  int
	}{
		{"path=/partial&recursive=true", http.StatusForbidden},
		{"path=/&recursive=true", http.StatusForbidden},
		{"path=/partial/secret", http.StatusForbidden},
		{"path=/partial/secret&recursive=true", http.StatusForbidden},
		// The unreadable folder is only an entry here, which can be listed.
		{"path=/partial", http.StatusOK},
	} {
		rec := get(handleList, "/v1/list?"+c.query)
		if rec.Code != c.code {
			t.Errorf("list %s: status %d, want %d (%s)", c.query, rec.Code, c.code, rec.Body.String())
			continue
		}
		if c.code != http.StatusOK {
			body := rec.Body.String()
			if !strings.Contains(body, "/partial/secret") {
				t.Errorf("list %s: error %q does not name the unreadable folder", c.query, body)
			}
			if strings.Contains(body, root) {
				t.Errorf("list %s: error %q reveals the export root", c.query, body)
			}
		}
	}
}

// ─── Startup defaults and validation (#98) ───────────────────────────────────

func TestSafeDefaults(t *testing.T) {
	for name, want := range map[string]string{
		"bind":            "127.0.0.1",
		"root":            "",
		"tls":             "false",
		"allow-plaintext": "false",
	} {
		f := flag.Lookup(name)
		if f == nil {
			t.Errorf("--%s is not defined", name)
			continue
		}
		if f.DefValue != want {
			t.Errorf("--%s defaults to %q, want %q", name, f.DefValue, want)
		}
	}
}

func TestCheckStartup(t *testing.T) {
	ok := startup{token: "t", bind: "127.0.0.1", root: "/srv/data"}
	cases := []struct {
		name string
		edit func(*startup)
		want string // "" when the configuration must be accepted
	}{
		{"loopback over plain HTTP", func(*startup) {}, ""},
		{"localhost over plain HTTP", func(s *startup) { s.bind = "localhost" }, ""},
		{"IPv6 loopback over plain HTTP", func(s *startup) { s.bind = "::1" }, ""},
		{"no token", func(s *startup) { s.token = "" }, "--token is required"},
		{"no root", func(s *startup) { s.root = "" }, "--root is required"},
		{"root /", func(s *startup) { s.root = "/" }, "--allow-root-export"},
		{"root / allowed", func(s *startup) { s.root = "/"; s.allowRootExport = true }, ""},
		{"every interface over plain HTTP", func(s *startup) { s.bind = "0.0.0.0" }, "--allow-plaintext"},
		{"empty bind over plain HTTP", func(s *startup) { s.bind = "" }, "--allow-plaintext"},
		{"IPv6 any over plain HTTP", func(s *startup) { s.bind = "::" }, "--allow-plaintext"},
		{"LAN address over plain HTTP", func(s *startup) { s.bind = "192.168.1.10" }, "--allow-plaintext"},
		{"host name over plain HTTP", func(s *startup) { s.bind = "files.example" }, "--allow-plaintext"},
		{"every interface, plain HTTP allowed", func(s *startup) {
			s.bind = "0.0.0.0"
			s.allowPlaintext = true
		}, ""},
		{"every interface over TLS", func(s *startup) {
			s.bind = "0.0.0.0"
			s.tls, s.cert, s.key = true, "c.pem", "k.pem"
		}, ""},
		{"TLS without a key", func(s *startup) { s.tls, s.cert = true, "c.pem" }, "--tls requires --cert and --key"},
	}
	for _, c := range cases {
		s := ok
		c.edit(&s)
		err := checkStartup(s)
		switch {
		case c.want == "" && err != nil:
			t.Errorf("%s: refused: %v", c.name, err)
		case c.want != "" && err == nil:
			t.Errorf("%s: accepted, want an error with %q", c.name, c.want)
		case c.want != "" && !strings.Contains(err.Error(), c.want):
			t.Errorf("%s: error %q does not mention %q", c.name, err, c.want)
		}
	}
}

func TestListenBindsOnlyTheGivenAddress(t *testing.T) {
	ln, err := listen("127.0.0.1", 0)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	addr := ln.Addr().(*net.TCPAddr)
	if !addr.IP.IsLoopback() || addr.IP.IsUnspecified() {
		t.Fatalf("listening on %s, want 127.0.0.1 only", addr)
	}
	// Another local address of this host must not reach it.
	ifaces, _ := net.InterfaceAddrs()
	for _, a := range ifaces {
		ip, _, err := net.ParseCIDR(a.String())
		if err != nil || ip.IsLoopback() || ip.To4() == nil {
			continue
		}
		c, err := net.DialTimeout("tcp", net.JoinHostPort(ip.String(), strconv.Itoa(addr.Port)), time.Second)
		if err == nil {
			c.Close()
			t.Errorf("reachable through %s, want loopback only", ip)
		}
	}
}

func TestPingDoesNotRevealTheRoot(t *testing.T) {
	root := t.TempDir()
	*flagRoot = root
	rec := httptest.NewRecorder()
	handlePing(rec, httptest.NewRequest(http.MethodGet, "/v1/ping", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("ping: status %d", rec.Code)
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("ping: %v: %s", err, rec.Body.String())
	}
	if body["status"] != "ok" || body["version"] != flagVersion {
		t.Errorf("ping: %s", rec.Body.String())
	}
	if _, ok := body["root"]; ok || strings.Contains(rec.Body.String(), root) {
		t.Errorf("ping reveals the root: %s", rec.Body.String())
	}
}
