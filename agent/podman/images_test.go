package podman

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCleanupUnusedImages(t *testing.T) {
	const repo = "registry.example:5000/tf2"
	digest := func(ch string) string { return "sha256:" + strings.Repeat(ch, 64) }
	old := localImage{ID: strings.Repeat("a", 64), Digest: digest("1"), Dangling: true, History: []string{repo + ":nightly"}}
	protected := old
	protected.Digest = digest("2")
	pinned := old
	pinned.Digest = digest("3")
	tagged := old
	tagged.RepoTags = []string{repo + ":backup"}
	used := old
	used.Containers = 1
	unknown := old
	unknown.History = nil
	mixed := old
	mixed.History = []string{repo + ":nightly", repo + "-other:v1"}
	attached := old
	attached.Dangling = false
	dir := t.TempDir()
	images := []localImage{protected, pinned, tagged, used, unknown, mixed, attached, old}
	for i := range images[:len(images)-1] {
		images[i].ID = fmt.Sprintf("%064x", i+1)
	}
	rows, err := json.Marshal(images)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(dir, "images"), rows, 0600); err != nil {
		t.Fatal(err)
	}
	script := `#!/bin/sh
set -eu
case "$*" in
 "images --filter dangling=true --no-trunc --format json") cat "$STORE/images" ;;
 *) echo "$*" >>"$STORE/commands" ;;
esac
`
	if err = os.WriteFile(filepath.Join(dir, "podman"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("STORE", dir)
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	client := &Client{}
	if err = client.CleanupUnusedImages(context.Background(), repo+"@"+pinned.Digest, repo+"@"+protected.Digest); err != nil {
		t.Fatal(err)
	}
	if err = client.CleanupUnusedImages(context.Background(), repo+":nightly", "invalid"); err == nil {
		t.Fatal("accepted invalid ready digest")
	}
	calls, err := os.ReadFile(filepath.Join(dir, "commands"))
	if err != nil {
		t.Fatal(err)
	}
	if string(calls) != "image rm --no-prune "+old.ID+"\n" {
		t.Fatalf("unexpected removals: %s", calls)
	}
}
