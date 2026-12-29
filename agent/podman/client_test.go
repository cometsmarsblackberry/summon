package podman

import (
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestRunPodmanCommandKeepsWarningsOutOfMachineOutput(t *testing.T) {
	cmd := exec.Command(
		"sh", "-c",
		`printf '[{"Id":"container-id"}]'; printf 'time="now" level=warning msg="fallback"\n' >&2`,
	)
	output, err := runPodmanCommand(cmd)
	if err != nil {
		t.Fatalf("successful command returned an error: %v", err)
	}
	if got, want := string(output), `[{"Id":"container-id"}]`; got != want {
		t.Fatalf("stdout was contaminated by stderr: got %q, want %q", got, want)
	}
}

func TestRunPodmanCommandPreservesDiagnosticsOnFailure(t *testing.T) {
	cmd := exec.Command(
		"sh", "-c",
		`printf 'partial stdout'; printf 'podman stderr' >&2; exit 7`,
	)
	output, err := runPodmanCommand(cmd)
	if err == nil {
		t.Fatal("failed command unexpectedly succeeded")
	}
	text := string(output)
	if !strings.Contains(text, "partial stdout") || !strings.Contains(text, "podman stderr") {
		t.Fatalf("failure diagnostics were lost: %q", text)
	}
}

func TestCleanupStaleImageStagingUsesStrictNameOwnerAndAgeChecks(t *testing.T) {
	root := t.TempDir()
	now := time.Now()
	old := now.Add(-2 * time.Hour)

	stale := filepath.Join(root, "container_images_storage123")
	recent := filepath.Join(root, "container_images_storage456")
	malformed := filepath.Join(root, "container_images_storageABC")
	target := filepath.Join(root, "unrelated-target")
	for _, directory := range []string{stale, recent, malformed, target} {
		if err := os.Mkdir(directory, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(directory, "layer"), []byte("data"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Chtimes(stale, old, old); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(malformed, old, old); err != nil {
		t.Fatal(err)
	}
	symlink := filepath.Join(root, "container_images_storage789")
	if err := os.Symlink(target, symlink); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(symlink, old, old); err != nil {
		t.Fatal(err)
	}

	removed, err := cleanupStaleImageStaging(root, now.Add(-time.Hour), os.Getuid())
	if err != nil {
		t.Fatal(err)
	}
	if removed != 1 {
		t.Fatalf("removed %d staging directories, want 1", removed)
	}
	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatalf("stale staging directory remains: %v", err)
	}
	for _, path := range []string{recent, malformed, symlink, target} {
		if _, err := os.Lstat(path); err != nil {
			t.Fatalf("cleanup removed protected path %s: %v", path, err)
		}
	}
}

func TestBuildRunArgsUsesSlotPortsAndKeepsRCONPrivate(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{
		Name: "summon-h4-s2", Image: "example.invalid/tf2@sha256:abc",
		GamePort: 27035, TVPort: 27040,
		Labels: map[string]string{
			"summon.slot_id": "12", "summon.runtime": "instant",
		},
	})
	joined := strings.Join(args, " ")
	for _, mapping := range []string{"27035:27015/udp", "27040:27020/udp"} {
		if !slices.Contains(args, mapping) {
			t.Fatalf("missing port mapping %q in %s", mapping, joined)
		}
	}
	if strings.Contains(joined, "27035:27015/tcp") || strings.Contains(joined, "RCON_PORT") {
		t.Fatalf("RCON must not be exposed publicly: %s", joined)
	}
	if !strings.Contains(joined, "summon.runtime=instant") ||
		!strings.Contains(joined, "summon.slot_id=12") {
		t.Fatalf("assignment labels missing: %s", joined)
	}
}

func TestBuildRunArgsPreservesCloudDefaults(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{Name: "cloud", Image: "tf2:test"})
	for _, mapping := range []string{"27015:27015/tcp", "27015:27015/udp", "27020:27020/udp"} {
		if !slices.Contains(args, mapping) {
			t.Fatalf("cloud default mapping %q missing", mapping)
		}
	}
	imageIndex := slices.Index(args, "tf2:test")
	healthcheckIndex := slices.Index(args, "--no-healthcheck")
	if healthcheckIndex == -1 || healthcheckIndex > imageIndex {
		t.Fatalf("cloud containers must disable the image healthcheck before the image argument: %v", args)
	}
	if slices.Contains(args, "--sysctl") {
		t.Fatalf("cloud containers must keep the default network sysctls: %v", args)
	}
}

// The RCON gateway takes the game port's TCP side on the host. Remote clients
// must reach it, never the game server's own RCON.
func TestBuildRunArgsLeavesTCPToTheRCONGateway(t *testing.T) {
	joined := strings.Join(BuildRunArgs(ContainerConfig{Image: "tf2", RCONGateway: true}), " ")
	if strings.Contains(joined, "/tcp") {
		t.Fatalf("container publishes TCP although the RCON gateway runs: %s", joined)
	}
	for _, mapping := range []string{"27015:27015/udp", "27020:27020/udp"} {
		if !strings.Contains(joined, mapping) {
			t.Fatalf("missing %s in %s", mapping, joined)
		}
	}
}

func TestBuildRunArgsLeavesUDPFragmentationToHostOnInstantHosts(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{
		Name: "summon-h4-s2", Image: "tf2:test", GamePort: 27035, TVPort: 27040,
	})
	sysctlIndex := slices.Index(args, "--sysctl")
	if sysctlIndex == -1 || sysctlIndex+1 >= len(args) ||
		args[sysctlIndex+1] != "net.ipv4.ip_no_pmtu_disc=3" {
		t.Fatalf("instant containers must ignore UDP path MTU updates: %v", args)
	}
	if sysctlIndex > slices.Index(args, "tf2:test") {
		t.Fatalf("--sysctl must precede the image argument: %v", args)
	}
}

func TestBuildRunArgsAppliesResourceLimitsAndOmitsEmptyCredentials(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{
		Name:           "mvm-test",
		Image:          "tf2:test",
		MGELogsEnabled: false,
	})
	imageIndex := slices.Index(args, "tf2:test")
	for _, flagPair := range [][2]string{
		{"--memory", "2g"},
		{"--cpus", "2"},
		{"--pids-limit", "512"},
		{"--log-opt", "max-size=50m"},
	} {
		idx := slices.Index(args, flagPair[0])
		if idx == -1 || idx >= imageIndex || idx+1 >= len(args) || args[idx+1] != flagPair[1] {
			t.Fatalf("missing or misplaced %s %s in %v", flagPair[0], flagPair[1], args)
		}
	}
	joined := strings.Join(args, " ")
	for _, forbidden := range []string{
		"DEMOS_TF_APIKEY=",
		"LOGS_TF_APIKEY=",
		"MGE_LOGS_APIKEY=",
		"MGE_LOGS_UPLOAD_URL=",
	} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("empty/disabled credential env %s must be omitted: %s", forbidden, joined)
		}
	}
}

func TestBuildRunArgsPassesEnabledCredentials(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{
		Name:             "mvm-creds",
		Image:            "tf2:test",
		DemosTFAPIKey:    "demo-key",
		LogsTFAPIKey:     "logs-key",
		MGELogsEnabled:   true,
		MGELogsUploadURL: "https://mge.example/upload",
		MGELogsAPIKey:    "mge-key",
	})
	joined := strings.Join(args, " ")
	for _, want := range []string{
		"DEMOS_TF_APIKEY=demo-key",
		"LOGS_TF_APIKEY=logs-key",
		"MGE_LOGS_UPLOAD_URL=https://mge.example/upload",
		"MGE_LOGS_APIKEY=mge-key",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing enabled env %s in %s", want, joined)
		}
	}
}

func TestBuildRunArgsProvidesValidatedStartupMapWithBadlandsCommandFallback(t *testing.T) {
	tests := []struct {
		name     string
		firstMap string
		want     string
	}{
		{name: "requested map", firstMap: "cp_process_f12", want: "cp_process_f12"},
		{name: "hyphenated map", firstMap: "koth_proot_b6c-alt2", want: "koth_proot_b6c-alt2"},
		{name: "surrounding whitespace", firstMap: "  koth_product_rcx  ", want: "koth_product_rcx"},
		{name: "empty map", firstMap: "", want: "cp_badlands"},
		{name: "unsafe map", firstMap: "cp_process;quit", want: "cp_badlands"},
		{name: "path traversal", firstMap: "../cp_process", want: "cp_badlands"},
		{name: "hyphenated injection", firstMap: "koth_proot_b6c-alt2;quit", want: "cp_badlands"},
		{name: "hyphenated newline", firstMap: "koth_proot_b6c-alt2\nquit", want: "cp_badlands"},
		{name: "hyphenated traversal", firstMap: "../koth_proot_b6c-alt2", want: "cp_badlands"},
		{name: "quoted map", firstMap: `koth_proot_b6c-alt2"`, want: "cp_badlands"},
		{name: "map extension", firstMap: "koth_proot_b6c-alt2.bsp", want: "cp_badlands"},
		{name: "too long", firstMap: strings.Repeat("a", 65), want: "cp_badlands"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			args := BuildRunArgs(ContainerConfig{
				Name: "startup-map", Image: "tf2:test", FirstMap: test.firstMap,
			})
			if env := "SUMMON_START_MAP=" + test.want; !slices.Contains(args, env) {
				t.Fatalf("startup map environment %q missing from %q", env, args)
			}
			want := []string{"+sv_pure", "2", "+maxplayers", "32", "+map", "cp_badlands"}
			if len(args) < len(want) || !slices.Equal(args[len(args)-len(want):], want) {
				t.Fatalf("sv_pure, maxplayers, and badlands command fallback missing from %q", args)
			}
		})
	}
}

func TestBuildRunArgsNormalizesFastDLMapDirectory(t *testing.T) {
	tests := []struct {
		name   string
		fastDL string
		want   string
	}{
		{name: "site root", fastDL: "https://fastdl.example.test", want: "https://fastdl.example.test/maps/"},
		{name: "site root slash", fastDL: "https://fastdl.example.test/", want: "https://fastdl.example.test/maps/"},
		{name: "maps directory", fastDL: "https://fastdl.example.test/maps", want: "https://fastdl.example.test/maps/"},
		{name: "maps directory slash", fastDL: "https://fastdl.example.test/maps/", want: "https://fastdl.example.test/maps/"},
		{name: "nested root", fastDL: "https://fastdl.example.test/tf/", want: "https://fastdl.example.test/tf/maps/"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			args := BuildRunArgs(ContainerConfig{
				Name: "fastdl", Image: "tf2:test", FastDLURL: test.fastDL,
			})
			if env := "SM_MAP_DOWNLOAD_BASE=" + test.want; !slices.Contains(args, env) {
				t.Fatalf("map download environment %q missing from %q", env, args)
			}
		})
	}
}

func TestBuildRunArgsPassesMGELogsSettings(t *testing.T) {
	args := BuildRunArgs(ContainerConfig{
		Image:            "tf2",
		MGELogsEnabled:   true,
		MGELogsUploadURL: "https://logs.example.test/api/v1/logs/upload",
		MGELogsAPIKey:    "mge-key",
	})
	for _, env := range []string{
		"MGE_LOGS_ENABLED=1",
		"MGE_LOGS_UPLOAD_URL=https://logs.example.test/api/v1/logs/upload",
		"MGE_LOGS_APIKEY=mge-key",
	} {
		if !slices.Contains(args, env) {
			t.Fatalf("missing %q in %v", env, args)
		}
	}

	// The image records duels unless told otherwise, so off must be explicit.
	if !slices.Contains(BuildRunArgs(ContainerConfig{Image: "tf2"}), "MGE_LOGS_ENABLED=0") {
		t.Fatal("disabled MGE logs must pass MGE_LOGS_ENABLED=0")
	}
}
