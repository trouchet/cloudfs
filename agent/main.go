// cloudfs-agent — lightweight filesystem HTTP bridge for DuckDB cloudfs.
//
// On the client's host, or behind an SSH tunnel or a TLS-terminating proxy on
// the agent's host (listens on 127.0.0.1 by default):
//   ./cloudfs-agent --token my-secret-token --port 8765 --root /data
//
// Reachable off-host, with TLS:
//   ./cloudfs-agent --token my-secret-token --bind 0.0.0.0 --port 8766 --tls \
//     --cert /etc/cloudfs/cert.pem --key /etc/cloudfs/key.pem --root /data
//
// --root is required. Exporting / needs --allow-root-export, and plain HTTP on
// any address but loopback needs --allow-plaintext.
//
// Systemd unit (runs as non-root, reads /data): see cloudfs-agent.service.

package main

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ─── Config ───────────────────────────────────────────────────────────────────
var (
	flagToken = flag.String("token", "", "Bearer token for authentication (required)")
	flagBind  = flag.String("bind", "127.0.0.1",
		"Address to listen on; 0.0.0.0 for every interface (needs --tls or --allow-plaintext)")
	flagPort     = flag.Int("port", 8765, "Port to listen on")
	flagRoot     = flag.String("root", "", "Directory to export (required)")
	flagTLS      = flag.Bool("tls", false, "Enable TLS")
	flagCert     = flag.String("cert", "", "TLS certificate file")
	flagKey      = flag.String("key", "", "TLS private key file")
	flagReadOnly = flag.Bool("read-only", false, "Disable write operations")
	flagMaxSize  = flag.Int64("max-upload-mb", 10240, "Max upload size in MB")
	flagVersion  = "0.2.0"

	// Exporting the whole filesystem is almost never intended: it needs an
	// explicit opt-in.
	flagAllowRootExport = flag.Bool("allow-root-export", false,
		"Permit --root / (exports the entire filesystem)")
	// Plain HTTP off-host sends the token and every file in the clear.
	flagAllowPlaintext = flag.Bool("allow-plaintext", false,
		"Permit plain HTTP on an address other than loopback")
)

// ─── Item represents a file or directory ─────────────────────────────────────
type Item struct {
	Path    string `json:"path"`
	Name    string `json:"name"`
	Size    int64  `json:"size"`
	IsDir   bool   `json:"is_dir"`
	MtimeMs int64  `json:"mtime_ms"`
	Etag    string `json:"etag"`
}

type ListResponse struct {
	// Recursive is true when the listing covers all descendants. Clients use it
	// to detect agents that predate ?recursive=true and ignore the parameter.
	// It is the first field so it is also the first key in the JSON output.
	Recursive  bool   `json:"recursive"`
	Items      []Item `json:"items"`
	NextCursor string `json:"next_cursor"`
}

// ─── Upload sessions ──────────────────────────────────────────────────────────
type UploadSession struct {
	ID           string
	Path         string // file being written (a link's target, if p is a link)
	Requested    string // path the client asked for
	CreatedAt    time.Time
	File         *os.File
	BytesWritten int64
}

var uploadSessions = map[string]*UploadSession{}
var uploadMu sync.RWMutex // Protects uploadSessions map

// ─── Auth middleware ──────────────────────────────────────────────────────────
func authMiddleware(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		auth := r.Header.Get("Authorization")
		if !strings.HasPrefix(auth, "Bearer ") {
			http.Error(w, "Unauthorized", http.StatusUnauthorized)
			return
		}
		provided := strings.TrimPrefix(auth, "Bearer ")
		if subtle.ConstantTimeCompare([]byte(provided), []byte(*flagToken)) != 1 {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		next(w, r)
	}
}

// ─── Startup validation ───────────────────────────────────────────────────────

// checkRootExport refuses to serve the whole filesystem unless asked to.
// root is already absolute and cleaned by the time this runs.
func checkRootExport(root string, allow bool) error {
	if root == string(filepath.Separator) && !allow {
		return fmt.Errorf("--root %s exports the entire filesystem. "+
			"Pass a narrower --root, or --allow-root-export if that is intended", root)
	}
	return nil
}

// startup is what checkStartup validates: the flags, before the root is
// resolved.
type startup struct {
	token, bind, root string
	tls               bool
	cert, key         string
	allowRootExport   bool
	allowPlaintext    bool
}

// isLoopback reports whether bind only accepts connections from this host.
// An empty bind, like 0.0.0.0 and ::, means every interface.
func isLoopback(bind string) bool {
	if bind == "localhost" {
		return true
	}
	ip := net.ParseIP(bind)
	return ip != nil && ip.IsLoopback()
}

// checkStartup refuses the configurations that would expose more than asked
// for: no token, no root, the whole filesystem, or plain HTTP off-host.
func checkStartup(s startup) error {
	if s.token == "" {
		return errors.New("--token is required. Generate one with: openssl rand -hex 32")
	}
	if s.root == "" {
		return errors.New("--root is required: the directory to export, for example --root /srv/data")
	}
	if err := checkRootExport(filepath.Clean(s.root), s.allowRootExport); err != nil {
		return err
	}
	if s.tls && (s.cert == "" || s.key == "") {
		return errors.New("--tls requires --cert and --key")
	}
	if !s.tls && !isLoopback(s.bind) && !s.allowPlaintext {
		return fmt.Errorf("--bind %q without --tls would send the token and every file in the "+
			"clear. Pass --tls --cert --key, keep the default --bind 127.0.0.1 behind an SSH "+
			"tunnel or a TLS proxy, or pass --allow-plaintext if the network is trusted", s.bind)
	}
	return nil
}

// listenAddr is the address the HTTP server binds to.
func listenAddr(bind string, port int) string {
	return net.JoinHostPort(bind, strconv.Itoa(port))
}

// listen opens the server's socket on bind:port only.
func listen(bind string, port int) (net.Listener, error) {
	return net.Listen("tcp", listenAddr(bind, port))
}

// ─── Path validation ──────────────────────────────────────────────────────────
func safePath(p string) (string, error) {
	// Resolve to absolute path within root
	abs := filepath.Join(*flagRoot, filepath.Clean("/"+p))
	if !strings.HasPrefix(abs, filepath.Clean(*flagRoot)) {
		return "", fmt.Errorf("path escapes root")
	}
	return abs, nil
}

// jsonInt64 accepts a JSON number or a string holding one.  The extension
// sends every JSON value as a string ({"size":"-1"}), while other clients may
// send a number; both must decode.
type jsonInt64 int64

func (v *jsonInt64) UnmarshalJSON(b []byte) error {
	s := strings.Trim(strings.TrimSpace(string(b)), `"`)
	if s == "" || s == "null" {
		*v = 0
		return nil
	}
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return fmt.Errorf("invalid integer %q", s)
	}
	*v = jsonInt64(n)
	return nil
}

// targetPath resolves the path of an operation that changes the filesystem.
// An empty path, or one that resolves to the root itself, is rejected: safePath
// maps both to the root, and deleting, creating or overwriting the root is
// never what a client means.
func targetPath(p string) (string, error) {
	if strings.TrimSpace(p) == "" {
		return "", fmt.Errorf("path is required")
	}
	abs, err := safePath(p)
	if err != nil {
		return "", err
	}
	if abs == filepath.Clean(*flagRoot) {
		return "", fmt.Errorf("operation not allowed on the root")
	}
	return abs, nil
}

// ─── Symbolic links ───────────────────────────────────────────────────────────
//
// safePath only confines a path lexically; the filesystem may still lead out
// of the root through a symbolic link (#97).  The policy: a link is followed
// only when its target, with every link resolved, is inside the root.  Links
// that lead outside answer 403, are left out of listings, and are never
// written through.  Stat, read and list all report the target, so the size a
// client is told matches the bytes it can read.

var errOutsideRoot = errors.New("symbolic link leads outside the root")

// insideRoot reports whether the fully resolved path p is root or below it.
func insideRoot(root, p string) bool {
	if root == string(filepath.Separator) {
		return true
	}
	return p == root || strings.HasPrefix(p, root+string(filepath.Separator))
}

// realRoot is the root with every symbolic link resolved, so that a root
// that is itself reached through a link (/data -> /mnt/data) still matches.
func realRoot() (string, error) {
	return filepath.EvalSymlinks(filepath.Clean(*flagRoot))
}

// resolveExisting follows every symbolic link in abs, which must exist, and
// returns the real path, or the HTTP status and error to answer with.
func resolveExisting(abs string) (string, int, error) {
	real, err := filepath.EvalSymlinks(abs)
	if os.IsNotExist(err) {
		return "", http.StatusNotFound, errors.New("not found")
	}
	if err != nil {
		return "", http.StatusInternalServerError, err
	}
	root, err := realRoot()
	if err != nil {
		return "", http.StatusInternalServerError, err
	}
	if !insideRoot(root, real) {
		return "", http.StatusForbidden, errOutsideRoot
	}
	return real, http.StatusOK, nil
}

// resolveTarget checks a path that is about to be created, replaced or
// removed: its deepest existing ancestor must resolve inside the root, or
// the operation would land outside it.  With followFinal (the operation
// writes through the path, like os.Create), a link at the path itself must
// resolve inside the root too, and the resolved path is returned.  Without
// it (rename and remove act on the link itself), abs is returned unchanged.
func resolveTarget(abs string, followFinal bool) (string, int, error) {
	dir := filepath.Dir(abs)
	for {
		if _, err := os.Lstat(dir); !os.IsNotExist(err) {
			break
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	if _, status, err := resolveExisting(dir); err != nil {
		return "", status, err
	}
	if !followFinal {
		return abs, http.StatusOK, nil
	}
	fi, err := os.Lstat(abs)
	if err != nil || fi.Mode()&os.ModeSymlink == 0 {
		return abs, http.StatusOK, nil
	}
	real, status, err := resolveExisting(abs)
	if status == http.StatusNotFound {
		// A dangling link: creating the file would create its target,
		// wherever that is.
		return "", http.StatusForbidden, errors.New("cannot write through a dangling symbolic link")
	}
	return real, status, err
}

// followEntry describes a directory entry for a listing.  A symbolic link is
// described by its target; links that lead outside the root, or nowhere, are
// left out (ok = false).
func followEntry(abs string, info os.FileInfo) (os.FileInfo, bool) {
	if info.Mode()&os.ModeSymlink == 0 {
		return info, true
	}
	real, _, err := resolveExisting(abs)
	if err != nil {
		return nil, false
	}
	target, err := os.Stat(real)
	if err != nil {
		return nil, false
	}
	return target, true
}

// ─── Handlers ─────────────────────────────────────────────────────────────────

// GET /v1/ping
//
// The export root is deliberately not reported: it is an absolute path on the
// host, and the client only reads "version" (VFSBackend::Ping).
func handlePing(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"status":"ok","version":"%s"}`, flagVersion)
}

// GET /v1/stat?path=...
func handleStat(w http.ResponseWriter, r *http.Request) {
	p, err := safePath(r.URL.Query().Get("path"))
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}

	real, status, err := resolveExisting(p)
	if err != nil {
		http.Error(w, err.Error(), status)
		return
	}
	info, err := os.Stat(real)
	if os.IsNotExist(err) {
		http.Error(w, "not found", 404)
		return
	}
	if err != nil {
		http.Error(w, err.Error(), 500)
		return
	}

	relPath := strings.TrimPrefix(p, filepath.Clean(*flagRoot))
	if !strings.HasPrefix(relPath, "/") {
		relPath = "/" + relPath
	}
	item := Item{
		Path:    relPath,
		Name:    filepath.Base(p),
		Size:    info.Size(),
		IsDir:   info.IsDir(),
		MtimeMs: info.ModTime().UnixMilli(),
		Etag:    fmt.Sprintf("%d-%d", info.Size(), info.ModTime().UnixNano()),
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(item)
}

// GET /v1/read?path=...  (Range header supported)
func handleRead(w http.ResponseWriter, r *http.Request) {
	p, err := safePath(r.URL.Query().Get("path"))
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}

	real, status, err := resolveExisting(p)
	if err != nil {
		http.Error(w, err.Error(), status)
		return
	}
	f, err := os.Open(real)
	if os.IsNotExist(err) {
		http.Error(w, "not found", 404)
		return
	}
	if err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	defer f.Close()

	info, _ := f.Stat()
	// Detect content type
	ext := filepath.Ext(p)
	ct := mime.TypeByExtension(ext)
	if ct == "" {
		ct = "application/octet-stream"
	}
	w.Header().Set("Content-Type", ct)
	w.Header().Set("ETag", fmt.Sprintf(`"%d-%d"`, info.Size(), info.ModTime().UnixNano()))
	w.Header().Set("Accept-Ranges", "bytes")

	// Let the standard library handle Range, If-None-Match, etc.
	http.ServeContent(w, r, info.Name(), info.ModTime(), f)
}

// listError reports an entry a listing could not read, by the path the client
// knows it under (never the absolute path on the host).
type listError struct {
	path string
	err  error
}

func (e *listError) Error() string {
	rel := strings.TrimPrefix(e.path, filepath.Clean(*flagRoot))
	if !strings.HasPrefix(rel, "/") {
		rel = "/" + rel
	}
	cause := e.err
	var pe *fs.PathError
	if errors.As(cause, &pe) {
		cause = pe.Err // drop the absolute path PathError carries
	}
	return fmt.Sprintf("cannot list %s: %v", filepath.ToSlash(rel), cause)
}

func (e *listError) Unwrap() error { return e.err }

// listEntry is one directory entry found by handleList.
type listEntry struct {
	abs  string
	name string
	info os.FileInfo
}

// GET /v1/list?path=...&cursor=...&recursive=true
//
// Lists the immediate children of path, or every descendant when
// recursive=true. Pagination uses a numeric offset into the (deterministically
// ordered) listing; follow-up requests must repeat path and recursive.
func handleList(w http.ResponseWriter, r *http.Request) {
	p, err := safePath(r.URL.Query().Get("path"))
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	recursive := r.URL.Query().Get("recursive") == "true"

	// The folder itself may be, or sit below, a link: list its target, but
	// report paths under the name the client asked for.
	real, status, err := resolveExisting(p)
	if err != nil {
		http.Error(w, err.Error(), status)
		return
	}

	var entries []listEntry
	if recursive {
		// WalkDir visits in lexical order and does not follow symlinks, so
		// the order is stable across pages and link cycles cannot loop.
		err = filepath.WalkDir(real, func(walked string, d os.DirEntry, walkErr error) error {
			abs := p + strings.TrimPrefix(walked, real)
			if walkErr != nil {
				// Skipping an unreadable folder would return a partial
				// listing as if it were complete (#106): fail instead.
				return &listError{path: abs, err: walkErr}
			}
			if walked == real {
				return nil
			}
			info, infoErr := d.Info()
			if errors.Is(infoErr, fs.ErrNotExist) {
				return nil // removed while the listing ran
			}
			if infoErr != nil {
				return &listError{path: abs, err: infoErr}
			}
			// A link to a directory is reported as a directory but not
			// descended into, so link cycles cannot loop.
			info, ok := followEntry(walked, info)
			if !ok {
				return nil
			}
			entries = append(entries, listEntry{abs: abs, name: d.Name(), info: info})
			return nil
		})
	} else {
		var dirEntries []os.DirEntry
		dirEntries, err = os.ReadDir(real)
		if err != nil {
			err = &listError{path: p, err: err}
		}
		for _, e := range dirEntries {
			abs := filepath.Join(p, e.Name())
			info, infoErr := e.Info()
			if errors.Is(infoErr, fs.ErrNotExist) {
				continue // removed while the listing ran
			}
			if infoErr != nil {
				err = &listError{path: abs, err: infoErr}
				break
			}
			info, ok := followEntry(filepath.Join(real, e.Name()), info)
			if !ok {
				continue
			}
			entries = append(entries, listEntry{abs: abs, name: e.Name(), info: info})
		}
	}
	if errors.Is(err, fs.ErrNotExist) {
		http.Error(w, "not found", 404)
		return
	}
	if err != nil {
		status := http.StatusInternalServerError
		if errors.Is(err, fs.ErrPermission) {
			status = http.StatusForbidden
		}
		http.Error(w, err.Error(), status)
		return
	}

	// Simple cursor: numeric offset into the ordered entries
	offset := 0
	pageSize := 1000
	if cursor := r.URL.Query().Get("cursor"); cursor != "" {
		offset, err = strconv.Atoi(cursor)
		if err != nil || offset < 0 {
			http.Error(w, "invalid cursor", 400)
			return
		}
	}
	if offset > len(entries) {
		offset = len(entries)
	}
	end := offset + pageSize
	if end > len(entries) {
		end = len(entries)
	}

	root := filepath.Clean(*flagRoot)
	items := []Item{}
	for _, e := range entries[offset:end] {
		rel := filepath.ToSlash(strings.TrimPrefix(e.abs, root))
		if !strings.HasPrefix(rel, "/") {
			rel = "/" + rel
		}
		items = append(items, Item{
			Path:    rel,
			Name:    e.name,
			Size:    e.info.Size(),
			IsDir:   e.info.IsDir(),
			MtimeMs: e.info.ModTime().UnixMilli(),
			Etag:    fmt.Sprintf("%d-%d", e.info.Size(), e.info.ModTime().UnixNano()),
		})
	}

	next := ""
	if end < len(entries) {
		next = strconv.Itoa(end)
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(ListResponse{Recursive: recursive, Items: items, NextCursor: next})
}

// POST /v1/mkdir  body: {"path":"..."}
func handleMkdir(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	var req struct {
		Path string `json:"path"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, "invalid JSON body", 400)
		return
	}
	p, err := targetPath(req.Path)
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	p, status, err := resolveTarget(p, true)
	if err != nil {
		http.Error(w, err.Error(), status)
		return
	}
	if err := os.MkdirAll(p, 0755); err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	w.WriteHeader(200)
}

// DELETE /v1/delete?path=...
func handleDelete(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	p, err := targetPath(r.URL.Query().Get("path"))
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	// RemoveAll removes a link at p itself, never its target.
	if _, status, err := resolveTarget(p, false); err != nil {
		http.Error(w, err.Error(), status)
		return
	}
	if err := os.RemoveAll(p); err != nil {
		http.Error(w, err.Error(), 500)
		return
	}
	w.WriteHeader(204)
}

// POST /v1/move  body: {"from":"...","to":"..."}
//
// Renames a file or directory within the root. An existing destination file is
// replaced atomically, which is what DuckDB relies on when COPY overwrites a
// file (it writes a temporary file and moves it over the target).
func handleMove(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	var req struct {
		From string `json:"from"`
		To   string `json:"to"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.From == "" || req.To == "" {
		http.Error(w, "from and to are required", 400)
		return
	}
	from, err := safePath(req.From)
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	to, err := safePath(req.To)
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	root := filepath.Clean(*flagRoot)
	if from == root || to == root {
		http.Error(w, "cannot move the root", 400)
		return
	}
	// Rename acts on links themselves, so only the folders on the way must
	// stay inside the root.
	for _, q := range []string{from, to} {
		if _, status, err := resolveTarget(q, false); err != nil {
			http.Error(w, err.Error(), status)
			return
		}
	}
	if _, err := os.Lstat(from); os.IsNotExist(err) {
		http.Error(w, "not found", 404)
		return
	}
	if err := os.Rename(from, to); err != nil {
		if os.IsNotExist(err) {
			http.Error(w, "destination folder not found", 404)
			return
		}
		http.Error(w, err.Error(), 409)
		return
	}
	w.WriteHeader(200)
}

// POST /v1/upload/start  body: {"path":"...", "size": N}
func handleUploadStart(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	var req struct {
		Path string    `json:"path"`
		Size jsonInt64 `json:"size"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, "invalid JSON body", 400)
		return
	}

	// Enforce upload size limit
	maxBytes := *flagMaxSize * 1024 * 1024
	if int64(req.Size) > maxBytes {
		http.Error(w, fmt.Sprintf("upload too large: %d MB (max %d MB)", int64(req.Size)/(1024*1024), *flagMaxSize), 413)
		return
	}

	p, err := targetPath(req.Path)
	if err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	// os.Create writes through a link at p, so the file actually written is
	// the link's target.  The client still knows it by p.
	dest, status, err := resolveTarget(p, true)
	if err != nil {
		http.Error(w, err.Error(), status)
		return
	}

	os.MkdirAll(filepath.Dir(dest), 0755)
	f, err := os.Create(dest)
	if err != nil {
		http.Error(w, err.Error(), 500)
		return
	}

	id := fmt.Sprintf("%d", time.Now().UnixNano())

	uploadMu.Lock()
	uploadSessions[id] = &UploadSession{ID: id, Path: dest, Requested: p, CreatedAt: time.Now(), File: f, BytesWritten: 0}
	uploadMu.Unlock()

	w.Header().Set("Content-Type", "application/json")
	fmt.Fprintf(w, `{"session_id":"%s"}`, id)
}

// PUT /v1/upload/chunk?session=...&offset=N
func handleUploadChunk(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	id := r.URL.Query().Get("session")
	off, _ := strconv.ParseInt(r.URL.Query().Get("offset"), 10, 64)

	uploadMu.RLock()
	sess, ok := uploadSessions[id]
	uploadMu.RUnlock()

	if !ok {
		http.Error(w, "unknown session", 404)
		return
	}

	sess.File.Seek(off, io.SeekStart)
	n, err := io.Copy(sess.File, r.Body)
	if err != nil {
		http.Error(w, err.Error(), 500)
		return
	}

	uploadMu.Lock()
	sess.BytesWritten += n
	maxBytes := *flagMaxSize * 1024 * 1024
	if sess.BytesWritten > maxBytes {
		// Exceeded limit during upload - cleanup
		sess.File.Close()
		os.Remove(sess.Path)
		delete(uploadSessions, id)
		uploadMu.Unlock()
		http.Error(w, fmt.Sprintf("upload exceeded limit: %d MB", *flagMaxSize), 413)
		return
	}
	uploadMu.Unlock()

	w.WriteHeader(202)
}

// POST /v1/upload/finish?session=...
func handleUploadFinish(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	id := r.URL.Query().Get("session")

	uploadMu.Lock()
	sess, ok := uploadSessions[id]
	if !ok {
		uploadMu.Unlock()
		http.Error(w, "unknown session", 404)
		return
	}
	delete(uploadSessions, id)
	uploadMu.Unlock()

	// Write any remaining bytes from the body
	n, _ := io.Copy(sess.File, r.Body)
	sess.BytesWritten += n
	sess.File.Close()

	// Final size check
	maxBytes := *flagMaxSize * 1024 * 1024
	if sess.BytesWritten > maxBytes {
		os.Remove(sess.Path)
		http.Error(w, fmt.Sprintf("upload exceeded limit: %d MB", *flagMaxSize), 413)
		return
	}

	info, _ := os.Stat(sess.Path)
	rel := strings.TrimPrefix(sess.Requested, filepath.Clean(*flagRoot))
	if !strings.HasPrefix(rel, "/") {
		rel = "/" + rel
	}
	item := Item{Path: rel, Name: filepath.Base(sess.Requested), Size: info.Size()}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(201)
	json.NewEncoder(w).Encode(item)
}

// DELETE /v1/upload/abort?session=...
//
// Discards an unfinished upload: closes the session and removes the partial
// file. Unknown sessions answer 404 (already finished, aborted or expired).
func handleUploadAbort(w http.ResponseWriter, r *http.Request) {
	if *flagReadOnly {
		http.Error(w, "read-only mode", 403)
		return
	}
	id := r.URL.Query().Get("session")
	uploadMu.Lock()
	sess, ok := uploadSessions[id]
	if ok {
		delete(uploadSessions, id)
	}
	uploadMu.Unlock()
	if !ok {
		http.Error(w, "unknown session", 404)
		return
	}
	sess.File.Close()
	os.Remove(sess.Path)
	w.WriteHeader(204)
}

// ─── Main ─────────────────────────────────────────────────────────────────────
func main() {
	flag.Parse()

	if err := checkStartup(startup{
		token: *flagToken, bind: *flagBind, root: *flagRoot,
		tls: *flagTLS, cert: *flagCert, key: *flagKey,
		allowRootExport: *flagAllowRootExport, allowPlaintext: *flagAllowPlaintext,
	}); err != nil {
		log.Fatal(err)
	}

	// Clean and validate root
	root, err := filepath.Abs(*flagRoot)
	if err != nil {
		log.Fatalf("invalid root: %v", err)
	}
	*flagRoot = root
	if _, err := os.Stat(*flagRoot); os.IsNotExist(err) {
		log.Fatalf("root directory does not exist: %s", *flagRoot)
	}
	if err := checkRootExport(*flagRoot, *flagAllowRootExport); err != nil {
		log.Fatal(err)
	}

	// Start background cleanup for stale upload sessions
	go cleanupStaleSessions()

	mux := http.NewServeMux()
	mux.HandleFunc("/v1/ping", authMiddleware(handlePing))
	mux.HandleFunc("/v1/stat", authMiddleware(handleStat))
	mux.HandleFunc("/v1/read", authMiddleware(handleRead))
	mux.HandleFunc("/v1/list", authMiddleware(handleList))
	mux.HandleFunc("/v1/mkdir", authMiddleware(handleMkdir))
	mux.HandleFunc("/v1/delete", authMiddleware(handleDelete))
	mux.HandleFunc("/v1/move", authMiddleware(handleMove))
	mux.HandleFunc("/v1/upload/start", authMiddleware(handleUploadStart))
	mux.HandleFunc("/v1/upload/chunk", authMiddleware(handleUploadChunk))
	mux.HandleFunc("/v1/upload/finish", authMiddleware(handleUploadFinish))
	mux.HandleFunc("/v1/upload/abort", authMiddleware(handleUploadAbort))

	ln, err := listen(*flagBind, *flagPort)
	if err != nil {
		log.Fatal(err)
	}
	mode := "HTTP"
	if *flagTLS {
		mode = "HTTPS"
	}
	log.Printf("cloudfs-agent v%s | %s | root=%s | listening on %s | read-only=%v",
		flagVersion, mode, *flagRoot, ln.Addr(), *flagReadOnly)
	if !*flagTLS && !isLoopback(*flagBind) {
		log.Printf("warning: serving plain HTTP beyond this host (--allow-plaintext). The " +
			"bearer token and all file contents travel unencrypted.")
	}

	srv := &http.Server{Handler: mux}
	if *flagTLS {
		log.Fatal(srv.ServeTLS(ln, *flagCert, *flagKey))
	} else {
		log.Fatal(srv.Serve(ln))
	}
}

// cleanupStaleSessions removes upload sessions older than 1 hour
func cleanupStaleSessions() {
	ticker := time.NewTicker(10 * time.Minute)
	defer ticker.Stop()
	for range ticker.C {
		uploadMu.Lock()
		now := time.Now()
		for id, sess := range uploadSessions {
			if now.Sub(sess.CreatedAt) > time.Hour {
				sess.File.Close()
				os.Remove(sess.Path)
				delete(uploadSessions, id)
				log.Printf("cleaned up stale upload session: %s", id)
			}
		}
		uploadMu.Unlock()
	}
}
