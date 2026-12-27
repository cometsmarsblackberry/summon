package main

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/summon/agent/boot"
	"github.com/summon/agent/podman"
	agentws "github.com/summon/agent/websocket"
)

func TestEndWaitLeavesTimeForTheUpload(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	for name, test := range map[string]struct {
		deadline time.Time
		want     time.Duration
	}{
		"server is kept":     {time.Time{}, 10 * time.Second},
		"plenty of time":     {now.Add(time.Minute), 10 * time.Second},
		"billing hour ends":  {now.Add(12 * time.Second), 4 * time.Second},
		"no time for a wait": {now.Add(5 * time.Second), 0},
	} {
		if got := endWait(now, test.deadline); got != test.want {
			t.Errorf("%s: waited %s, want %s", name, got, test.want)
		}
	}
}

// endReservation runs the handler for a server about to be deleted, against a
// fake podman, S3 storage, and backend. It returns what they saw, in order.
func endReservation(t *testing.T, storageStatus int) []string {
	t.Helper()
	directory := t.TempDir()
	eventLog := filepath.Join(directory, "events")
	record := func(event string) {
		file, err := os.OpenFile(eventLog, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
		if err != nil {
			t.Error(err)
			return
		}
		defer file.Close()
		fmt.Fprintln(file, event)
	}
	script := "#!/bin/sh\necho \"podman $1\" >>" + eventLog +
		"\nif [ \"$1\" = cp ]; then echo log >\"$3/server.log\"; fi\n"
	if err := os.WriteFile(filepath.Join(directory, "podman"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", directory+":"+os.Getenv("PATH"))

	storage := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		record(r.Method + " " + r.URL.Path)
		w.Header().Set("ETag", `"0"`)
		w.WriteHeader(storageStatus)
	}))
	defer storage.Close()

	reported := make(chan struct{})
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer conn.Close()
		var message map[string]any
		if err := conn.ReadJSON(&message); err != nil {
			t.Error(err)
			return
		}
		record(fmt.Sprintf("%v #%v failed=%t", message["type"], message["reservation_number"],
			message["error"] != nil))
		close(reported)
		_, _, _ = conn.ReadMessage()
	}))
	defer backend.Close()

	client := agentws.NewClient("ws"+strings.TrimPrefix(backend.URL, "http"), "token")
	if err := client.Connect(); err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	podmanClient = podman.NewClient("")
	bootSeq = boot.NewAttachedSequence(client, &boot.ReservationConfig{
		ReservationNumber: 42,
		RCONPassword:      "rcon",
		S3Config: boot.S3Config{
			Endpoint: storage.URL, AccessKey: "key", SecretKey: "secret",
			Bucket: "logs", Region: "test",
		},
	}, "container")
	t.Cleanup(func() { bootSeq, podmanClient = nil, nil })

	handleReservationEnd([]byte(
		`{"type":"reservation.end","reservation_number":42,"delete_in_seconds":8}`,
	), client)
	select {
	case <-reported:
	case <-time.After(5 * time.Second):
		t.Fatal("the agent did not report")
	}

	events, err := os.ReadFile(eventLog)
	if err != nil {
		t.Fatal(err)
	}
	return strings.Split(strings.TrimSpace(string(events)), "\n")
}

func TestServerToBeDeletedReportsAfterItsUpload(t *testing.T) {
	events := endReservation(t, http.StatusOK)
	upload := slices.Index(events, "PUT /logs/reservations/42.tar.gz")
	report := slices.Index(events, "reservation.ended #42 failed=false")
	copied := slices.Index(events, "podman cp")
	if copied < 0 || upload < copied || report < upload {
		t.Fatalf("want copy, upload, report in this order, got %q", events)
	}
	// Stopping the container first could use up the time for the upload.
	if stop := slices.Index(events, "podman stop"); stop < upload {
		t.Fatalf("want the container stopped after the upload, got %q", events)
	}
}

func TestFailedUploadIsReported(t *testing.T) {
	events := endReservation(t, http.StatusForbidden)
	if !slices.Contains(events, "reservation.ended #42 failed=true") {
		t.Fatalf("want a report of the failed upload, got %q", events)
	}
}
