package podman

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"regexp"
	"strings"
)

var imageID = regexp.MustCompile("^[0-9a-f]{64}$")

type localImage struct {
	ID         string
	Digest     string
	History    []string
	RepoTags   []string
	Containers int
	Dangling   bool
}

// ImageRepository strips a tag or digest without stripping a registry port.
func ImageRepository(ref string) string {
	repo, _, _ := strings.Cut(strings.TrimSpace(ref), "@")
	if colon := strings.LastIndexByte(repo, ':'); colon > strings.LastIndexByte(repo, '/') {
		repo = repo[:colon]
	}
	return repo
}

func (img localImage) removable(repo, keep string) bool {
	if !img.Dangling || img.Containers != 0 || len(img.RepoTags) != 0 ||
		!imageID.MatchString(img.ID) || img.Digest == "" || img.Digest == keep ||
		"sha256:"+img.ID == keep || len(img.History) == 0 {
		return false
	}
	for _, name := range img.History {
		if ImageRepository(name) != repo {
			return false
		}
	}
	return true
}

// CleanupUnusedImages reclaims superseded pulls in the Instant agent's store.
// A failed pull or state write can leave the last usable digest untagged.
func (c *Client) CleanupUnusedImages(ctx context.Context, desired, ready string) error {
	repo := ImageRepository(desired)
	if repo == "" {
		return errors.New("empty image repository")
	}
	keep := ready
	if _, digest, ok := strings.Cut(ready, "@"); ok {
		keep = digest
	}
	if ready != "" && (!strings.HasPrefix(keep, "sha256:") || !imageID.MatchString(strings.TrimPrefix(keep, "sha256:"))) {
		return errors.New("unrecognized ready image digest")
	}
	output, err := runPodmanCommand(buildPodmanCmd(ctx, "images", "--filter", "dangling=true", "--no-trunc", "--format", "json"))
	if err != nil {
		return fmt.Errorf("list dangling images: %w: %s", err, output)
	}
	var images []localImage
	if err := json.Unmarshal(output, &images); err != nil {
		return fmt.Errorf("parse dangling images: %w", err)
	}
	var failures []error
	for _, img := range images {
		if err := ctx.Err(); err != nil {
			return err
		}
		if !img.removable(repo, keep) || strings.HasSuffix(desired, "@"+img.Digest) {
			continue
		}
		// Never force removal: Podman checks for container references again.
		output, err := runPodmanCommand(buildPodmanCmd(ctx, "image", "rm", "--no-prune", img.ID))
		if err != nil {
			failures = append(failures, fmt.Errorf("remove image %s: %w: %s", img.ID, err, output))
			continue
		}
		log.Printf("Removed unused image %s from %s", img.ID, repo)
	}
	return errors.Join(failures...)
}
